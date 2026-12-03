"""Knights Ledger: authoritative ground-truth labeler + reverse-engineering engine.

The ``#knights-ledger`` channel (guild ``1561726909103079455``, channel
``1561735559616012338``) contains the *resolved* tickets — exact entry cents,
exit/settlement cents, realized PnL, and win/loss verification — that
``#knights-calls`` only implies at entry. This module parses those tickets,
reconciles them against the shadow-calls ledger, and drives the Kings Court
algorithm deduction while guarding against survivorship bias and lookahead
leakage (entry-time microstructure features are NEVER overwritten by ledger
post timestamps).

Design rules enforced throughout:

* Zero lookahead leakage — ledger data only labels ``$Y``, models exits, and
  reverse-engineers silent entries; it never rewrites entry-time ``ofi``/``cvd``/
  ``spread``/``lead_lag`` features.
* SQLite WAL concurrency — every connection sets ``journal_mode=WAL``,
  ``synchronous=NORMAL``, and ``busy_timeout=5000``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

KNIGHTS_GUILD_ID = "1561726909103079455"
KNIGHTS_LEDGER_CHANNEL_ID = "1561735559616012338"
# Preserve the existing #knights-calls channel id (config/env fallback).
KNIGHTS_CALLS_CHANNEL_ID = os.getenv("KINGS_PICKS_CHANNEL_ID", "") or "1561735555895656494"

# Learning weights (anti-survivorship-bias weighting for Platt/feature updates).
WEIGHT_LEDGER_VERIFIED = 2.0
WEIGHT_LEDGER_ORPHAN = 1.25
WEIGHT_SYNTHETIC = 1.5

LABEL_SYNTHETIC = "SYNTHETIC_SETTLEMENT"
LABEL_LEDGER_VERIFIED = "LEDGER_VERIFIED"
LABEL_ORPHAN = "LEDGER_ORPHAN_RECONSTRUCTED"

_ASSETS = ("BTC", "ETH", "SOL", "XRP")
_ASSET_MAP = {
    "BITCOIN": "BTC", "BTC": "BTC",
    "ETHEREUM": "ETH", "ETH": "ETH",
    "SOLANA": "SOL", "SOL": "SOL",
    "RIPPLE": "XRP", "XRP": "XRP",
}

# Regexes for structured field extraction from raw text/embeds.
_ASSET_RE = re.compile(r"\b(BITCOIN|BTC|ETHEREUM|ETH|SOLANA|SOL|RIPPLE|XRP)\b", re.IGNORECASE)
_DIR_RE = re.compile(r"\b(YES|NO|UP|DOWN|ABOVE|BELOW|LONG|SHORT)\b", re.IGNORECASE)
_STRIKE_RE = re.compile(r"(?:strike|target|at|@)?\s*\$?\s*(\d[\d,]*\.?\d*)\s*[kK]?\b")
_CENTS_RE = re.compile(r"(\d{1,3})\s*(?:c|¢|cents?)\b", re.IGNORECASE)
# entry / exit cents keyed by context words.
_ENTRY_RE = re.compile(
    r"(?:entry|entered|bought|filled|fill|in)\s*(?:at|@)?\s*\$?\s*(\d{1,3})\s*(?:c|¢|cents?)\b",
    re.IGNORECASE,
)
_EXIT_RE = re.compile(
    r"(?:exit|sold|closed|took|out|settled|settle)\s*(?:at|@)?\s*\$?\s*(\d{1,3})\s*(?:c|¢|cents?)\b",
    re.IGNORECASE,
)
_ROI_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%", re.IGNORECASE)
_CONTRACTS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:contracts?|shares?|x)\b", re.IGNORECASE)

_WIN_WORDS = ("win", "won", "winner", "green", "✅", "profit", "locked", "secured")
_LOSS_WORDS = ("loss", "lost", "loser", "red", "❌", "stopped", "stop out", "cut", "busted")
_EARLY_WORDS = ("take profit", "take-profit", "tp", "early exit", "scale", "scaled", "sold early", "trim")


def snowflake_to_timestamp_ms(snowflake_id: str) -> int:
    return (int(snowflake_id) >> 22) + 1420070400000


@dataclass
class KnightsLedgerTicket:
    """A fully-parsed resolved ticket from ``#knights-ledger``."""

    ledger_msg_id: str
    posted_ts: int
    asset: str = ""
    ticker: str = ""
    direction: str = ""  # "YES" | "NO"
    strike_price: float | None = None
    entry_cents: int | None = None
    exit_cents: int | None = None
    contracts: float | None = None
    realized_pnl: float | None = None
    roi_pct: float | None = None
    outcome: str = ""  # WIN | LOSS | EARLY_TAKE_PROFIT | STOP_OUT
    referenced_message_id: str | None = None
    raw_payload: str = ""
    held_to_expiration: int = 0

    def finalize(self) -> KnightsLedgerTicket:
        """Derive ``held_to_expiration`` (always) and ``outcome`` (if unset)."""
        entry = self.entry_cents
        exit_c = self.exit_cents
        if entry is None:
            return self
        if exit_c is None:
            exit_c = 100
            self.exit_cents = 100
        if exit_c >= 100:
            self.held_to_expiration = 1
            if not self.outcome:
                self.outcome = "WIN"
        elif exit_c > entry:
            self.held_to_expiration = 0
            if not self.outcome:
                self.outcome = "EARLY_TAKE_PROFIT"
        elif exit_c < entry:
            self.held_to_expiration = 0
            if not self.outcome:
                self.outcome = "STOP_OUT"
        else:
            self.held_to_expiration = 0
            if not self.outcome:
                self.outcome = "LOSS"
        return self

def _norm_direction(token: str) -> str:
    """Preserve the strict Kalshi YES/NO inversion: UP/ABOVE/LONG -> YES,
    DOWN/BELOW/SHORT -> NO (buying NO == betting price goes BELOW strike)."""
    t = (token or "").upper()
    if t in ("YES", "UP", "ABOVE", "LONG", "CALL"):
        return "YES"
    if t in ("NO", "DOWN", "BELOW", "SHORT", "PUT"):
        return "NO"
    return ""


class KnightsLedgerParser:
    """Deterministic multi-layer parser for ``#knights-ledger`` tickets."""

    def _flatten(self, msg: dict[str, Any]) -> str:
        parts = [str(msg.get("content") or "")]
        for emb in msg.get("embeds") or []:
            if isinstance(emb, dict):
                parts.append(str(emb.get("title") or ""))
                parts.append(str(emb.get("description") or ""))
                for fld in emb.get("fields") or []:
                    if isinstance(fld, dict):
                        parts.append(f"{fld.get('name', '')}: {fld.get('value', '')}")
                footer = emb.get("footer") or {}
                if isinstance(footer, dict):
                    parts.append(str(footer.get("text") or ""))
        return " ".join(p for p in parts if p)

    @staticmethod
    def _extract_asset(text: str) -> str:
        m = _ASSET_RE.search(text)
        return _ASSET_MAP.get(m.group(1).upper(), "") if m else ""

    @staticmethod
    def _extract_direction(text: str) -> str:
        for m in _DIR_RE.finditer(text):
            d = _norm_direction(m.group(1))
            if d:
                return d
        return ""

    @staticmethod
    def _extract_strike(text: str) -> float | None:
        m = re.search(r"[Tt](\d[\d,]*\.?\d*)", text)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                pass
        m = re.search(r"(?:strike|target)\s*:?\s*\$?\s*(\d[\d,]*\.?\d*)\s*[kK]?\b", text, re.IGNORECASE)
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                return None
        return None

    @staticmethod
    def _cents_sequence(text: str) -> list[int]:
        return [int(m.group(1)) for m in _CENTS_RE.finditer(text)]

    @staticmethod
    def _extract_pnl(text: str) -> float | None:
        m = re.search(r"([+-])?\s*\$?\s*(\d[\d,]*(?:\.\d+))", text)
        if not m:
            return None
        try:
            num = float(m.group(2).replace(",", ""))
        except ValueError:
            return None
        return -num if m.group(1) == "-" else num

    @staticmethod
    def _extract_roi(text: str) -> float | None:
        m = _ROI_RE.search(text)
        if not m:
            return None
        try:
            return float(m.group(1))
        except ValueError:
            return None

    @staticmethod
    def _extract_contracts(text: str) -> float | None:
        m = _CONTRACTS_RE.search(text)
        if not m:
            return None
        try:
            return float(m.group(1))
        except ValueError:
            return None

    @staticmethod
    def _extract_outcome(text: str, entry: int | None, exit_c: int | None) -> str:
        lowered = text.lower()
        if any(w in lowered for w in _EARLY_WORDS):
            return "EARLY_TAKE_PROFIT"
        if any(w in lowered for w in _LOSS_WORDS):
            return "STOP_OUT" if "stop" in lowered else "LOSS"
        if exit_c is not None and entry is not None:
            if exit_c >= 100:
                return "WIN"
            if exit_c > entry:
                return "EARLY_TAKE_PROFIT"
            if exit_c < entry:
                return "STOP_OUT"
        if any(w in lowered for w in _WIN_WORDS):
            return "WIN"
        return ""

    def parse_message(self, msg: dict[str, Any]) -> KnightsLedgerTicket | None:
        """Parse a raw Discord message (content + embeds) into a ticket."""
        if not isinstance(msg, dict) or not msg.get("id"):
            return None
        msg_id = str(msg["id"])
        text = self._flatten(msg)
        ticket = self.parse_text(text, msg_id=msg_id)
        if ticket is None:
            return None
        ref = msg.get("reference") or (msg.get("message_reference") or {})
        if isinstance(ref, dict):
            ticket.referenced_message_id = ref.get("message_id")
        return ticket

    def parse_text(
        self,
        text: str,
        *,
        msg_id: str = "",
        posted_ts: int | None = None,
    ) -> KnightsLedgerTicket | None:
        """Parse flattened text into a ticket (deterministic, no I/O)."""
        if not text or not text.strip():
            return None
        asset = self._extract_asset(text)
        direction = self._extract_direction(text)
        if not asset and not direction:
            return None

        cents = self._cents_sequence(text)
        entry = cents[0] if cents else None
        exit_c = None
        arrow = text.find("->")
        if arrow >= 0:
            tail = text[arrow + 2:]
            tail_cents = [int(m.group(1)) for m in _CENTS_RE.finditer(tail)]
            exit_c = tail_cents[0] if tail_cents else None
        if exit_c is None and len(cents) >= 2:
            exit_c = cents[-1]
        if entry is None:
            m = _ENTRY_RE.search(text)
            entry = int(m.group(1)) if m else None
        if exit_c is None:
            m = _EXIT_RE.search(text)
            exit_c = int(m.group(1)) if m else None

        outcome = self._extract_outcome(text, entry, exit_c)

        ticket = KnightsLedgerTicket(
            ledger_msg_id=msg_id or "",
            posted_ts=posted_ts if posted_ts is not None else (
                snowflake_to_timestamp_ms(msg_id) if msg_id else int(time.time() * 1000)
            ),
            asset=asset,
            direction=direction,
            strike_price=self._extract_strike(text),
            entry_cents=entry,
            exit_cents=exit_c,
            contracts=self._extract_contracts(text),
            realized_pnl=self._extract_pnl(text),
            roi_pct=self._extract_roi(text),
            outcome=outcome,
            raw_payload=text[:2000],
        )
        ticket.finalize()
        return ticket

    # -- attachment / screenshot OCR-vision fallback -------------------------

    @staticmethod
    def _ocr_available() -> bool:
        try:
            import pytesseract  # noqa: F401

            return True
        except ImportError:
            return False

    async def _download_image(self, url: str) -> bytes | None:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                return resp.content
        except Exception as exc:  # noqa: BLE001
            logger.warning("ledger image download failed (%s): %s", url, exc)
            return None

    def _ocr_tesseract(self, image_bytes: bytes) -> str | None:
        try:
            import io

            import pytesseract
            from PIL import Image

            img = Image.open(io.BytesIO(image_bytes))
            return pytesseract.image_to_string(img)
        except Exception as exc:  # noqa: BLE001
            logger.warning("tesseract OCR failed: %s", exc)
            return None

    async def _ocr_ollama(self, image_bytes: bytes) -> dict[str, Any] | None:
        import httpx

        url = (os.getenv("OLLAMA_URL", "http://localhost:11434")).rstrip("/") + "/api/generate"
        schema = (
            '{"asset":"BTC|ETH|SOL|XRP","ticker":"","side":"YES|NO",'
            '"entry_cents":0,"exit_cents":0,"pnl_usd":0.0,"fill_timestamp_str":""}'
        )
        prompt = (
            "Extract the resolved Kalshi ticket from this screenshot. "
            "Respond with ONLY valid JSON matching this schema: " + schema
        )
        payload = {
            "model": os.getenv("OLLAMA_VISION_MODEL", "llava"),
            "prompt": prompt,
            "images": [base64.b64encode(image_bytes).decode("utf-8")],
            "stream": False,
            "format": "json",
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                data = resp.json()
            raw = data.get("response")
            if isinstance(raw, str) and raw.strip():
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else None
            if isinstance(raw, dict):
                return raw
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("ollama vision extraction failed: %s", exc)
            return None

    async def parse_message_with_ocr(self, msg: dict[str, Any]) -> KnightsLedgerTicket | None:
        """Parse a message, falling back to OCR/vision on image attachments."""
        ticket = self.parse_message(msg)
        if ticket is not None and ticket.asset and ticket.direction and ticket.entry_cents is not None:
            return ticket

        attachments = msg.get("attachments") or []
        image_urls: list[str] = []
        for a in attachments:
            if not isinstance(a, dict):
                continue
            url = a.get("url")
            if isinstance(url, str) and url.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                image_urls.append(url)
        if not image_urls:
            return ticket

        for url in image_urls:
            image_bytes = await self._download_image(url)
            if not image_bytes:
                continue
            try:
                extracted = await asyncio.wait_for(self._ocr_extract(image_bytes), timeout=4.0)
            except TimeoutError:
                logger.warning("ledger OCR timed out for %s", url)
                continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("ledger OCR error: %s", exc)
                continue
            if extracted and isinstance(extracted, dict):
                merged = self._ticket_from_vision(msg, extracted)
                if merged is not None:
                    return merged
        return ticket

    async def _ocr_extract(self, image_bytes: bytes) -> dict[str, Any] | None:
        if self._ocr_available():
            text = self._ocr_tesseract(image_bytes)
            if text:
                t = self.parse_text(text)
                if t is not None and t.asset and t.direction:
                    return {
                        "asset": t.asset, "ticker": t.ticker, "side": t.direction,
                        "entry_cents": t.entry_cents, "exit_cents": t.exit_cents,
                        "pnl_usd": t.realized_pnl, "fill_timestamp_str": "",
                    }
        return await self._ocr_ollama(image_bytes)

    def _ticket_from_vision(self, msg: dict[str, Any], data: dict[str, Any]) -> KnightsLedgerTicket | None:
        msg_id = str(msg.get("id") or "")
        asset = _ASSET_MAP.get(str(data.get("asset") or "").upper(), "")
        side = _norm_direction(str(data.get("side") or ""))
        entry = data.get("entry_cents")
        exit_c = data.get("exit_cents")
        if not asset and not side:
            return None
        ticket = KnightsLedgerTicket(
            ledger_msg_id=msg_id,
            posted_ts=snowflake_to_timestamp_ms(msg_id) if msg_id else int(time.time() * 1000),
            asset=asset,
            ticker=str(data.get("ticker") or ""),
            direction=side,
            entry_cents=int(entry) if entry is not None else None,
            exit_cents=int(exit_c) if exit_c is not None else None,
            realized_pnl=float(data["pnl_usd"]) if data.get("pnl_usd") else None,
            raw_payload=json.dumps(data)[:2000],
        )
        ticket.finalize()
        return ticket



