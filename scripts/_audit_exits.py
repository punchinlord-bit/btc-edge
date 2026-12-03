"""One-off Phase-1 audit: exit-type breakdown + phantom-fill isolation check."""
import json
import collections

rows = [json.loads(l) for l in open("data/trades.jsonl", encoding="utf-8") if l.strip()]

settles = [r for r in rows if r.get("type") == "settle"]
signals = [r for r in rows if r.get("type") == "signal"]

print("=== KALSHI settle records by closing strategy ===")
k = collections.Counter(r.get("strategy", "?") for r in settles if r.get("venue") == "kalshi")
for name, n in sorted(k.items(), key=lambda x: -x[1]):
    print(f"  {name:20s} {n:4d}")

# position_manager / take_profit = early exit; entry-strategy name = settlement-at-expiry.
exit_names = {"position_manager", "take_profit"}
k_exit = sum(n for name, n in k.items() if name in exit_names)
k_settle = sum(n for name, n in k.items() if name not in exit_names)
print(f"  -> early exit: {k_exit}, settlement-at-expiry: {k_settle}")

print("\n=== phantom 0.99 'down' fills ===")
phantom = [r for r in signals if r.get("venue") == "kalshi"
           and r.get("side") == "down" and (r.get("price") or 0) >= 0.98]
print(f"  down signals recorded at >=0.98 (phantom): {len(phantom)}")
for r in phantom:
    print(f"    {r.get('strategy'):16s} @ {r.get('price'):.3f} entry_mode={r.get('entry_mode')}")

print("\n=== reconciler RR (real fills) ===")
# last reconciler line from logs is authoritative; report from trades.jsonl as fallback
rr_wins = [r for r in settles if r.get("venue") == "kalshi" and (r.get("pnl") or 0) > 0]
rr_losses = [r for r in settles if r.get("venue") == "kalshi" and (r.get("pnl") or 0) < 0]
if rr_wins and rr_losses:
    aw = sum(r["pnl"] for r in rr_wins) / len(rr_wins)
    al = sum(abs(r["pnl"]) for r in rr_losses) / len(rr_losses)
    print(f"  ledger avg_win={aw:.4f} avg_loss={al:.4f} rr={aw/al:.3f} "
          f"(NOTE: ledger RR is phantom-inflated by the 0.99 bug; reconciler RR ~0.478)")
