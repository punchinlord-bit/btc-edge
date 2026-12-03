"""Shadow-only Gold trainer: records every call, grades it, and learns.

HARD INVARIANT: this module NEVER places, cancels, or amends an order. It has no
import of the executor, the Kalshi client, or any transport. Every call is a
paper record on disk. That is what makes "train shadow every time" safe to run
against a live engine: the worst case is a corrupt ledger, never a live fill.

The operator arms the lane from Telegram, and the lane keeps producing graded
observations so the Platt calibration keeps improving. The trainer's job is to
make the model's probability honest, not to trade.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_SHADOW_LEDGER = Path("data/gold_shadow_ledger.jsonl")
GOLD_CALLBACK_PREFIX = "gold:"


def _logit(p: float) -> float:
    """Log-odds of ``p``, clamped so 0/1 never produces an inf."""
    q = min(max(float(p), 1e-6), 1.0 - 1e-6)
    return math.log(q / (1.0 - q))


@dataclass(slots=True)
class GoldShadowCall:
    """One paper call. ``outcome`` stays None until the market settles."""

    call_id: str
    series: str
    ticker: str
    side: str
    entry_price: float
    model_prob: float
    market_prob: float
    ts: float = field(default_factory=time.time)
    outcome: float | None = None
    graded_ts: float | None = None
    note: str = ""

    @property
    def edge(self) -> float:
        """Raw model edge over the market price, before fees."""
        return self.model_prob - self.market_prob

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


@dataclass(frozen=True, slots=True)
class GoldShadowScore:
    """Rolling quality of the shadow model."""

    n: int
    graded: int
    hit_rate: float
    brier: float
    mean_edge: float
    platt_a: float
    platt_b: float
    calibrated: bool


def fit_platt(
    probs: list[float],
    outcomes: list[float],
    *,
    iters: int = 200,
    lr: float = 0.5,
    l2: float = 1e-3,
) -> tuple[float, float]:
    """Deterministic Platt scaling ``p_cal = sigmoid(a * logit(p) + b)``.

    Plain gradient descent with a fixed iteration count and no randomness, so the
    same ledger always yields the same (a, b) -- a hard requirement for a
    reproducible shadow score. ``l2`` keeps the fit finite when every observation
    has the same label (otherwise ``a`` diverges).
    """
    if not probs or len(probs) != len(outcomes):
        return 1.0, 0.0
    xs = [_logit(p) for p in probs]
    ys = [min(max(float(o), 0.0), 1.0) for o in outcomes]
    a = 1.0
    b = 0.0
    n = float(len(xs))
    for _ in range(max(1, iters)):
        ga = 0.0
        gb = 0.0
        for x, y in zip(xs, ys, strict=True):
            z = a * x + b
            p = 1.0 / (1.0 + math.exp(-max(-60.0, min(60.0, z))))
            err = p - y
            ga += err * x
            gb += err
        ga = ga / n + l2 * a
        gb = gb / n
        a -= lr * ga
        b -= lr * gb
        if not math.isfinite(a) or not math.isfinite(b):
            return 1.0, 0.0
    return round(a, 6), round(b, 6)


class GoldShadowLedger:
    """Append-only JSONL ledger of paper Gold calls. Places NO orders.

    Append-only by design: grading writes a NEW row for the same ``call_id`` and
    the last row wins on read. That keeps the file crash-safe (a torn tail row is
    discarded, never a rewrite of history) and makes the whole ledger replayable.
    """

    def __init__(self, path: Path | str = DEFAULT_SHADOW_LEDGER) -> None:
        self.path = Path(path)

    def append(self, call: GoldShadowCall) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(call.to_json() + "\n")

    def load(self) -> list[GoldShadowCall]:
        """Read every call, last-write-wins, dropping any corrupt tail row."""
        if not self.path.exists():
            return []
        latest: dict[str, GoldShadowCall] = {}
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    call = GoldShadowCall(**raw)
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
                latest[call.call_id] = call
        return sorted(latest.values(), key=lambda c: c.ts)

    def grade(self, call_id: str, outcome: float, *, ts: float | None = None) -> bool:
        """Record the settled outcome for ``call_id``. False if it is unknown."""
        for call in self.load():
            if call.call_id != call_id:
                continue
            call.outcome = 1.0 if float(outcome) >= 0.5 else 0.0
            call.graded_ts = time.time() if ts is None else float(ts)
            self.append(call)
            return True
        return False

    def score(self, *, iters: int = 200) -> GoldShadowScore:
        """Rolling hit rate, Brier score, mean edge and Platt calibration."""
        calls = self.load()
        # Narrow ``outcome: float | None`` into a concrete (prob, outcome) list
        # FIRST. Filtering inline in a comprehension leaves mypy unable to prove
        # the arithmetic operands are floats, which is exactly the shape that
        # silently produced NaN scores before.
        graded: list[tuple[float, float]] = []
        for call in calls:
            if call.outcome is None:
                continue
            graded.append((call.model_prob, float(call.outcome)))
        if not graded:
            return GoldShadowScore(
                n=len(calls), graded=0, hit_rate=0.0, brier=0.0,
                mean_edge=0.0, platt_a=1.0, platt_b=0.0, calibrated=False,
            )
        hits = 0
        for prob, outcome in graded:
            if (prob >= 0.5) == (outcome >= 0.5):
                hits += 1
        brier = sum((prob - outcome) ** 2 for prob, outcome in graded) / len(graded)
        mean_edge = sum(c.edge for c in calls) / len(calls) if calls else 0.0
        a, b = fit_platt(
            [prob for prob, _ in graded],
            [outcome for _, outcome in graded],
            iters=iters,
        )
        return GoldShadowScore(
            n=len(calls),
            graded=len(graded),
            hit_rate=round(hits / len(graded), 4),
            brier=round(brier, 6),
            mean_edge=round(mean_edge, 6),
            platt_a=a,
            platt_b=b,
            calibrated=len(graded) >= 30,
        )


DEFAULT_SHADOW_STATE = Path("data/gold_shadow_state.json")
MIN_GRADED_FOR_CALIBRATION = 30


@dataclass(frozen=True, slots=True)
class GoldShadowState:
    """Whether the shadow lane is armed, and for which account."""

    enabled: bool = False
    account_key: str = "ADMIN"
    updated_ts: float = 0.0


class GoldShadowTrainer:
    """Arms/disarms the shadow lane and keeps its calibration honest.

    The lane is ALWAYS shadow. ``arm()`` only decides whether new paper calls are
    recorded -- it never enables live routing, and this class holds no reference
    to any executor or transport, so it cannot be used to place an order even if
    a caller wanted to.
    """

    def __init__(
        self,
        *,
        ledger_path: Path | str = DEFAULT_SHADOW_LEDGER,
        state_path: Path | str = DEFAULT_SHADOW_STATE,
        account_key: str = "ADMIN",
    ) -> None:
        self.ledger = GoldShadowLedger(ledger_path)
        self.state_path = Path(state_path)
        self.account_key = account_key

    def state(self) -> GoldShadowState:
        """Current persisted state; defaults to DISARMED on any read failure."""
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            return GoldShadowState(
                enabled=bool(raw.get("enabled", False)),
                account_key=str(raw.get("account_key", self.account_key)),
                updated_ts=float(raw.get("updated_ts", 0.0)),
            )
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return GoldShadowState(enabled=False, account_key=self.account_key)

    def _write(self, state: GoldShadowState) -> GoldShadowState:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(
                {
                    "enabled": state.enabled,
                    "account_key": state.account_key,
                    "updated_ts": state.updated_ts,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        return state

    def arm(self, *, on: bool = True) -> GoldShadowState:
        return self._write(
            GoldShadowState(
                enabled=bool(on), account_key=self.account_key, updated_ts=time.time()
            )
        )

    def disarm(self) -> GoldShadowState:
        return self.arm(on=False)

    @property
    def enabled(self) -> bool:
        return self.state().enabled

    def calibrate(self, raw_prob: float) -> float:
        """Apply the fitted Platt curve to a raw model probability.

        Identity until the ledger has enough graded calls to fit anything
        meaningful -- calibrating off a handful of samples is how a shadow lane
        talks itself into an edge that does not exist.
        """
        p = min(max(float(raw_prob), 0.0), 1.0)
        score = self.ledger.score()
        if not score.calibrated or score.graded < MIN_GRADED_FOR_CALIBRATION:
            return p
        z = score.platt_a * _logit(p) + score.platt_b
        z = max(-60.0, min(60.0, z))
        return 1.0 / (1.0 + math.exp(-z))

    def record(
        self,
        *,
        ticker: str,
        series: str,
        side: str,
        entry_price: float,
        model_prob: float,
        market_prob: float,
        note: str = "",
        call_id: str | None = None,
        ts: float | None = None,
    ) -> GoldShadowCall | None:
        """Record one paper call. Returns ``None`` when the lane is disarmed.

        This is the ONLY write path into the ledger, and it can only ever create a
        ``GoldShadowCall`` row -- there is no branch here that can reach an order.
        """
        if not self.enabled:
            return None
        stamp = time.time() if ts is None else float(ts)
        call = GoldShadowCall(
            call_id=call_id or f"{series}:{ticker}:{int(stamp)}",
            series=series,
            ticker=ticker,
            side=side,
            entry_price=float(entry_price),
            model_prob=self.calibrate(model_prob),
            market_prob=float(market_prob),
            ts=stamp,
            note=note,
        )
        self.ledger.append(call)
        return call

    def grade(self, call_id: str, outcome: float) -> bool:
        return self.ledger.grade(call_id, outcome)

    def score(self) -> GoldShadowScore:
        return self.ledger.score()

    def arm_button(self) -> dict[str, Any]:
        """Inline keyboard that arms/disarms the shadow lane from Telegram.

        Payloads stay tiny (``gold:on`` == 7 bytes) so they can never breach
        Telegram's 64-byte ``callback_data`` cap even if the prefix grows.
        """
        state = self.state()
        return {
            "inline_keyboard": [
                [
                    {
                        "text": "🟢 Arm Gold Shadow" if not state.enabled else "✅ Gold Shadow ARMED",
                        "callback_data": f"{GOLD_CALLBACK_PREFIX}on",
                    },
                    {
                        "text": "🔴 Disarm",
                        "callback_data": f"{GOLD_CALLBACK_PREFIX}off",
                    },
                ],
                [
                    {"text": "📊 Gold Score", "callback_data": f"{GOLD_CALLBACK_PREFIX}score"},
                    {"text": "🧠 Retrain", "callback_data": f"{GOLD_CALLBACK_PREFIX}train"},
                ],
            ]
        }

    def handle_callback(self, data: str) -> tuple[str, bool]:
        """Handle a ``gold:`` callback. Returns ``(action, handled)``.

        Any non-``gold:`` payload is passed straight through (``handled=False``) so
        this lane can never swallow another console's button.
        """
        raw = str(data or "")
        if not raw.startswith(GOLD_CALLBACK_PREFIX):
            return "", False
        action = raw[len(GOLD_CALLBACK_PREFIX) :].strip().lower()
        if action in ("on", "arm"):
            self.arm(on=True)
            return "arm", True
        if action in ("off", "disarm"):
            self.disarm()
            return "disarm", True
        if action == "score":
            return "score", True
        if action == "train":
            return "train", True
        return "", False

    def status_line(self) -> str:
        """One-line operator status for the Telegram console."""
        state = self.state()
        score = self.ledger.score()
        flag = "🟢 ARMED" if state.enabled else "🔴 OFF"
        cal = (
            f"a={score.platt_a:.2f} b={score.platt_b:+.2f}"
            if score.calibrated
            else "uncalibrated"
        )
        return (
            f"🥇 Gold Shadow {flag} · {score.graded}/{score.n} graded · "
            f"hit {score.hit_rate:.1%} · Brier {score.brier:.4f} · {cal}"
        )

