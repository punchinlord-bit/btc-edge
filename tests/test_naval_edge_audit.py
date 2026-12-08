"""Tests for ``scripts/naval_edge_audit.py`` — window dedup + the Wilson/p gate."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

AUDIT = Path(__file__).resolve().parents[1] / "scripts" / "naval_edge_audit.py"


def _load_audit():
    spec = importlib.util.spec_from_file_location("naval_edge_audit", AUDIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample(window_start, ticker, outcome, secs_to_close=30.0, delta_bps=5.0):
    return {
        "t": 1.0, "window_start": window_start, "market_ticker": ticker,
        "strike": 97000.0, "spot": 97050.0, "delta_bps": delta_bps, "cvd": 0.1,
        "cvd_n": 0.02, "imb": 0.0, "score": 0.4, "edge": 1, "secs_to_close": secs_to_close,
        "p_up": 0.62, "outcome": outcome,
    }


def test_wilson_and_binom_gate():
    mod = _load_audit()
    lo, hi = mod.wilson_ci(18, 20)
    assert lo > 0.5 and hi > lo
    assert mod.binom_p_two_sided(18, 20) < 0.05
    # An even split is a coin flip: the interval straddles 0.5 and p is large.
    lo2, hi2 = mod.wilson_ci(10, 20)
    assert lo2 < 0.5 < hi2
    assert mod.binom_p_two_sided(10, 20) > 0.5


def test_dedup_skips_already_recorded_window(tmp_path):
    mod = _load_audit()
    out = tmp_path / "edge.jsonl"
    audit = mod.NavalEdgeAudit("ws://x", str(out))
    assert audit._write(_sample(1000, "KXBTC15M-A", 1)) is True
    # Same window+ticker again -> skipped.
    assert audit._write(_sample(1000, "KXBTC15M-A", 1)) is False
    # A different ticker in the same window is a distinct key -> written.
    assert audit._write(_sample(1000, "KXBTC15M-B", -1)) is True
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 2


def test_dedup_loads_existing_file_on_restart(tmp_path):
    mod = _load_audit()
    out = tmp_path / "edge.jsonl"
    out.write_text(json.dumps(_sample(2000, "KXBTC15M-C", 1)) + "\n", encoding="utf-8")
    # A fresh auditor (a restart) must SEE the on-disk window and not duplicate it.
    audit = mod.NavalEdgeAudit("ws://x", str(out))
    assert audit._write(_sample(2000, "KXBTC15M-C", 1)) is False
    assert len(out.read_text(encoding="utf-8").splitlines()) == 1


def test_no_dedup_allows_duplicates(tmp_path):
    mod = _load_audit()
    out = tmp_path / "edge.jsonl"
    audit = mod.NavalEdgeAudit("ws://x", str(out), dedup=False)
    assert audit._write(_sample(3000, "KXBTC15M-D", 1)) is True
    assert audit._write(_sample(3000, "KXBTC15M-D", 1)) is True
    assert len(out.read_text(encoding="utf-8").splitlines()) == 2


def test_summary_gate_flags_edge_only_when_significant():
    mod = _load_audit()
    # 20/20 PEARL wins at the decision point -> de facto EDGE (wilson_lo>0.5, p<0.05).
    rows = [_sample(1000 + i * 900, f"KXBTC15M-{i}", 1) for i in range(20)]
    summary = mod.summarize(rows, decision_sec=60.0)
    pearl = summary["buckets"]["PEARL"]
    assert pearl["n"] == 20 and pearl["wins"] == 20
    assert pearl["wilson_lo"] > 0.5 and pearl["p_two_sided"] < 0.05
    assert "EDGE" in mod.format_report(summary, 60.0)
