"""Playwright scraper for Kalshi's social leaderboard and KXBTC15M comments.

The scraper handles authenticated Kalshi sessions via either a Playwright
storage-state file (``kalshi_state.json``) or the ``KALSHI_SESSION_COOKIE``
environment variable, and applies exponential backoff on rate-limited (429) or
timed-out navigations.

All HTML parsing is implemented as pure functions (``parse_leaderboard_html``,
``parse_comment_html``, ``extract_profile_fields``) so the extraction logic can
be unit-tested offline without a browser; only the live scraping methods require
Playwright, which is imported lazily so the rest of the package works without it.
"""

from __future__ import annotations

import contextlib
import hashlib
import html as html_lib
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from whale_watch.database import CommentRecord, WhaleRecord, compute_reputation_score
from whale_watch.link_resolver import (
    classify_direction,
    classify_membership_seller,
    resolve_links,
)

logger = logging.getLogger(__name__)

KALSHI_BASE_URL = "https://kalshi.com"
LEADERBOARD_PATH = "/social/leaderboard"
LEADERBOARD_TIMEFRAMES = ("all_time", "weekly", "monthly")

DEFAULT_STORAGE_STATE = "kalshi_state.json"

# Minimum thresholds for leaderboard discovery (per spec).
MIN_NET_PNL_USD = 10_000.0

# ---------------------------------------------------------------------------
# HTML parsing helpers (pure, dependency-free)
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_HANDLE_RE = re.compile(r"@([A-Za-z0-9_]{1,32})")
_HREF_HANDLE_RE = re.compile(r"""href=["'](?:[^"']*/)?@([A-Za-z0-9_]{1,32})["']""")
_PNL_RE = re.compile(
    r"(?P<sign>[+-])?\s*\$?\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<suffix>[kKmM])?\b"
)
_PCT_RE = re.compile(r"(?P<pct>\d{1,3}(?:\.\d+)?)\s*%")
_VOLUME_RE = re.compile(
    r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*[kKmM]?\s*(?:contracts?|trades?)",
    re.IGNORECASE,
)
_ISO_TS_RE = re.compile(r"(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)")


def _strip_tags(text: str) -> str:
    unescaped = html_lib.unescape(_TAG_RE.sub(" ", text or ""))
    return _WS_RE.sub(" ", unescaped).strip()


def _split_table_rows(html_text: str) -> list[str]:
    """Split an HTML table into ``<tr>`` row strings."""
    return re.findall(r"<tr[^>]*>(.*?)</tr>", html_text or "", re.IGNORECASE | re.DOTALL)


def _extract_cells(row_html: str) -> list[str]:
    """Extract the text of each ``<td>`` / ``<th>`` cell in a row."""
    cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row_html, re.IGNORECASE | re.DOTALL)
    return [_strip_tags(c) for c in cells]


def _extract_handle(html_text: str) -> str:
    """Best-effort extraction of a ``@handle`` from a row / block."""
    m = _HREF_HANDLE_RE.search(html_text) or _HANDLE_RE.search(html_text)
    return m.group(1) if m else ""


def _extract_pnl(text: str) -> float | None:
    """Extract a signed USD PnL amount from free text (``+$45,200``, ``$10k``).

    Requires an explicit money marker (``$`` or a ``+``/``-`` sign) so a rank
    index (``1``) or a bare contract count is never misread as PnL.
    """
    for m in _PNL_RE.finditer(text or ""):
        token = m.group(0)
        if m.group("sign") is None and "$" not in token:
            continue
        try:
            num = float(m.group("num").replace(",", ""))
        except ValueError:
            continue
        suffix = (m.group("suffix") or "").lower()
        if suffix == "k":
            num *= 1000.0
        elif suffix == "m":
            num *= 1_000_000.0
        if m.group("sign") == "-":
            num = -num
        return num
    return None


def _extract_win_rate(text: str) -> float | None:
    """Extract a win-rate fraction in [0, 1] from free text (``72%`` or ``0.72``)."""
    m = _PCT_RE.search(text or "")
    if m:
        try:
            return float(m.group("pct")) / 100.0
        except ValueError:
            return None
    # Fallback: a bare decimal in [0, 1].
    m = re.search(r"\b(0\.\d{1,2})\b", text or "")
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def _extract_volume(text: str) -> float | None:
    """Extract a contract/trade volume (``1,234,000 contracts``)."""
    m = _VOLUME_RE.search(text or "")
    if not m:
        return None
    try:
        num = float(m.group("num").replace(",", ""))
    except ValueError:
        return None
    suffix = (m.group(0) or "").lower()
    if "k" in suffix and "m" not in suffix:
        num *= 1000.0
    elif "m" in suffix:
        num *= 1_000_000.0
    return num

# ---------------------------------------------------------------------------
# Pure parsers (unit-testable without a browser)
# ---------------------------------------------------------------------------


def parse_leaderboard_html(html_text: str, min_pnl: float = MIN_NET_PNL_USD) -> list[dict[str, Any]]:
    """Parse leaderboard table HTML into whale profile dicts.

    Extracts the trader handle, display name, net PnL, win rate, and volume from
    each ``<tr>`` row, and returns only rows meeting the ``min_pnl`` threshold.
    """
    records: list[dict[str, Any]] = []
    for row in _split_table_rows(html_text):
        cells = _extract_cells(row)
        if not cells:
            continue
        text = " ".join(cells)
        handle = _extract_handle(row)
        net_pnl = _extract_pnl(text)
        if net_pnl is None or net_pnl < min_pnl:
            continue

        display_name = ""
        for c in cells:
            if (
                c
                and _extract_pnl(c) is None
                and _extract_win_rate(c) is None
                and _extract_volume(c) is None
                and not c.isdigit()
                and "@" not in c
            ):
                display_name = c
                break

        win_rate = _extract_win_rate(text)
        volume = _extract_volume(text)
        records.append(
            {
                "user_id": handle or hashlib.sha1(row.encode("utf-8")).hexdigest()[:16],
                "username": handle,
                "display_name": display_name,
                "net_pnl": net_pnl,
                "win_rate": win_rate or 0.0,
                "volume": volume or 0.0,
                "bio": "",
            }
        )
    return records


def _split_comment_blocks(html_text: str) -> list[str]:
    """Split a comment-thread page into per-comment blocks."""
    blocks = re.findall(
        r"<(?:div|article|li)[^>]*(?:class=\"[^\"]*comment[^\"]*\"|data-comment)[^>]*>(.*?)</(?:div|article|li)>",
        html_text or "",
        re.IGNORECASE | re.DOTALL,
    )
    if blocks:
        return blocks
    return re.findall(
        r"<[^>]*class=\"[^\"]*\bcomment\b[^\"]*\"[^>]*>(.*?)</[^>]+>",
        html_text or "",
        re.IGNORECASE | re.DOTALL,
    )


def parse_comment_html(html_text: str, market_ticker: str = "") -> list[dict[str, Any]]:
    """Parse comment-thread HTML into comment dicts (handle, text, direction, ts)."""
    out: list[dict[str, Any]] = []
    now = time.time()
    for block in _split_comment_blocks(html_text):
        handle = _extract_handle(block)
        body = _strip_tags(block)
        if not body:
            continue
        ts_match = _ISO_TS_RE.search(block)
        ts = _parse_iso_ts(ts_match.group("ts")) if ts_match else now
        out.append(
            {
                "market_ticker": market_ticker,
                "user_id": handle,
                "contract_direction": classify_direction(body),
                "comment_text": body,
                "timestamp": ts,
                "scraped_at": now,
            }
        )
    return out


def _parse_iso_ts(value: str) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def extract_profile_fields(profile_text: str) -> dict[str, Any]:
    """Extract profile metadata (links, seller flag, reputation) from raw bio text.

    Used to enrich a leaderboard row with the outbound-link and membership-seller
    classification required by the ``whales`` schema.
    """
    links = resolve_links(profile_text)
    seller = classify_membership_seller(profile_text, links)
    return {
        "bio": profile_text,
        "external_links": links.external_links_dict(),
        "signal_channels": links.signal_channels_dict(),
        "is_membership_seller": seller,
        "matched_groups": links.matched_groups,
    }


# ---------------------------------------------------------------------------
# Playwright scraper
# ---------------------------------------------------------------------------


class PlaywrightUnavailable(RuntimeError):
    """Raised when Playwright is not installed or a browser cannot be launched."""


def _row_to_whale(row: dict[str, Any]) -> WhaleRecord:
    """Build a ``WhaleRecord`` from a parsed leaderboard row."""
    profile = extract_profile_fields(row.get("bio", "") or "")
    net_pnl = float(row.get("net_pnl") or 0.0)
    win_rate = float(row.get("win_rate") or 0.0)
    volume = float(row.get("volume") or 0.0)
    seller = bool(profile["is_membership_seller"])
    return WhaleRecord(
        user_id=row["user_id"],
        username=row.get("username", ""),
        display_name=row.get("display_name", ""),
        net_pnl=net_pnl,
        win_rate=win_rate,
        volume=volume,
        bio=profile["bio"],
        external_links=profile["external_links"],
        signal_channels=profile["signal_channels"],
        is_membership_seller=seller,
        reputation_score=compute_reputation_score(net_pnl, win_rate, volume, seller),
    )


class KalshiScraper:
    """Authenticated Playwright scraper for Kalshi leaderboard + comment threads."""

    def __init__(
        self,
        headless: bool = True,
        storage_state_path: str | Path = DEFAULT_STORAGE_STATE,
        timeout_ms: int = 30_000,
    ) -> None:
        self.headless = headless
        self.storage_state_path = str(storage_state_path)
        self.timeout_ms = timeout_ms
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None

    # -- session credentials -------------------------------------------------

    @staticmethod
    def _session_cookie() -> str:
        return os.getenv("KALSHI_SESSION_COOKIE", "") or ""

    def _has_credentials(self) -> bool:
        return bool(self._session_cookie()) or Path(self.storage_state_path).exists()

    # -- browser lifecycle ---------------------------------------------------

    def _ensure_playwright(self) -> None:
        if self._pw is not None:
            return
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise PlaywrightUnavailable(
                "Playwright is not installed. Install it with "
                "`pip install playwright && playwright install chromium`."
            ) from exc
        self._pw = sync_playwright()
    # -- navigation with exponential backoff ---------------------------------

    def _goto_with_backoff(
        self,
        url: str,
        max_attempts: int = 5,
        base_delay: float = 1.0,
    ) -> None:
        """Navigate with exponential backoff on rate-limit (429) or timeout."""
        if self._page is None:
            self._launch()
        delay = base_delay
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                resp = self._page.goto(url, wait_until="domcontentloaded")
                if resp is not None and resp.status == 429:
                    raise RuntimeError("HTTP 429 rate limited")
                return
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.warning(
                    "Navigation attempt %d/%d failed for %s: %s", attempt, max_attempts, url, exc
                )
                if attempt < max_attempts:
                    time.sleep(delay)
                    delay *= 2.0
        raise RuntimeError(f"Giving up on {url} after {max_attempts} attempts: {last_exc}")

    # -- public scrape methods ------------------------------------------------

    def scan_leaderboard(self, timeframe: str = "all_time") -> list[WhaleRecord]:
        """Scrape the Kalshi Social Leaderboard and return qualifying whales."""
        if timeframe not in LEADERBOARD_TIMEFRAMES:
            raise ValueError(
                f"Unknown timeframe {timeframe!r}; expected one of {LEADERBOARD_TIMEFRAMES}"
            )
        self._launch()
        url = f"{KALSHI_BASE_URL}{LEADERBOARD_PATH}?timeframe={timeframe}"
        self._goto_with_backoff(url)
        html_text = self._page.content()
        rows = parse_leaderboard_html(html_text, min_pnl=MIN_NET_PNL_USD)
        logger.info("Leaderboard (%s): %d qualifying whales", timeframe, len(rows))
        return [_row_to_whale(r) for r in rows]

    def scan_market_comments(self, ticker: str) -> list[CommentRecord]:
        """Scrape comment threads on a KXBTC15M market and return comment records."""
        self._launch()
        url = f"{KALSHI_BASE_URL}/markets/{ticker.lower()}"
        self._goto_with_backoff(url)
        html_text = self._page.content()
        parsed = parse_comment_html(html_text, market_ticker=ticker)
        records: list[CommentRecord] = []
        for p in parsed:
            records.append(
                CommentRecord(
                    market_ticker=p["market_ticker"],
                    user_id=p["user_id"],
                    contract_direction=p["contract_direction"],
                    comment_text=p["comment_text"],
                    timestamp=float(p["timestamp"]),
                    scraped_at=float(p["scraped_at"]),
                )
            )
        logger.info("Market %s: %d comments scraped", ticker, len(records))
        return records

    def close(self) -> None:
        """Tear down the browser and context (idempotent)."""
        if self._context is not None:
            self._context.close()
            self._context = None
        if self._browser is not None:
            self._browser.close()
            self._browser = None
        if self._pw is not None:
            with contextlib.suppress(Exception):
                self._pw.stop()
            self._pw = None
        self._page = None


    def _launch(self) -> None:
        self._ensure_playwright()
        if self._browser is not None:
            return
        try:
            self._pw.start()
            self._browser = self._pw.chromium.launch(headless=self.headless)
        except Exception as exc:  # noqa: BLE001
            raise PlaywrightUnavailable(f"Failed to launch Chromium: {exc}") from exc

        kwargs: dict[str, Any] = {}
        if Path(self.storage_state_path).exists():
            kwargs["storage_state"] = self.storage_state_path
        self._context = self._browser.new_context(**kwargs)

        cookie = self._session_cookie()
        if cookie:
            self._context.add_cookies(
                [{"name": "session", "value": cookie, "url": KALSHI_BASE_URL}]
            )
        self._context.set_default_timeout(self.timeout_ms)
        self._page = self._context.new_page()
