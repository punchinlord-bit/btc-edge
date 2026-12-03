# DUNECALLS Rebranding & Partner Execution Workflow Update

## Summary

This update implements 4 core changes to the Telegram alert formatting, signal parsing, and partner execution workflow:

1. **Rebrand to DUNECALLS** - Stripped all "Kings" branding from outgoing alerts
2. **Partner One-Click Kalshi Link** - Added "🔗 Click Here to Match Rate on Kalshi" button
3. **Whale Call Prioritization** - Added tier badges (⭐ STANDARD / 🧪 EXPERIMENTAL)
4. **Verification Script** - Created comprehensive test suite

---

## Changes Made

### 1. `src/btc_edge/kings_picks/links.py`

**Changes:**
- Replaced "KINGSPICKS" with "DUNECALLS" in `signal_summary()`
- Updated `royal_whale_alert()` header from "KINGS PICKS WHALE INTERCEPTED!" to "DUNECALLS WIZARDS AUTO WAGER POSTED!"
- Added tier badge (`⭐ STANDARD` or `🧪 EXPERIMENTAL`) to alert header
- Changed button label from "⚡ Open Kalshi 15m Contract Now" to "🔗 Click Here to Match Rate on Kalshi"
- Renamed `kings_bet_callback()` to `dunecalls_bet_callback()`
- Updated callback action from "kings_bet" to "dunecalls_bet"

### 2. `src/btc_edge/kings_picks/bomb.py`

**Changes:**
- Updated `experimental_bomb_banner()` header from "DROPPED BOMB: EXPERIMENTAL WHALE CALL" to "DUNECALLS: EXPERIMENTAL WHALE CALL"
- Updated `standard_conviction_banner()` header from "KINGSPICKS CONVICTION WHALE CALL" to "DUNECALLS CONVICTION WHALE CALL"
- Changed link format from `[OPEN KALSHI CONTRACT](url)` to `Click Here to Match Rate on Kalshi: url`

### 3. `src/btc_edge/execution/alerts.py`

**Changes:**
- Updated docstring comment from "KingsPicks whale signals" to "DUNECALLS whale signals"

### 4. `src/btc_edge/kings_picks/discord_listener.py`

**Changes:**
- Added branding note to docstring: "All outgoing Telegram alerts use the DUNECALLS brand name."

### 5. `scripts/verify_dunecalls_formatting.py` (NEW)

**Purpose:** Verification script that simulates incoming signals and validates the formatted output.

**Tests:**
- Standard whale call alert formatting
- Experimental whale call (Dropped Bomb) formatting
- Signal summary format
- Kalshi deep-link generation
- Call tier classification (STANDARD vs EXPERIMENTAL)

---

## Alert Format Examples

### STANDARD Whale Call

```
🔥⚡ [⭐ STANDARD] DUNECALLS WIZARDS AUTO WAGER POSTED! ⚡🔥
💣👑 ALL NORMAL BOTS STANDING DOWN — ROYAL WAGER DEPLOYED! 👑💣
━━━━━━━━━━━━━━━━━━━━━━
🏰 Channel: #knigts-calls
🗣️ Raw Whale Call: "BTC 15m YES above $95,000 max 55c"
🎯 Parsed Play: BTC YES @ Strike 95,000 (Max Entry: 55¢)
📜 Kalshi Contract: KXBTCD-26NOV0523-T95000
💰 Royal Wager Sizing: $1250.00 (2500 contracts @ 52¢)
⚙️ Baseline Engine: ⏸️ PREEMPTED (Auto-resumes next 15m candle)
✅ Execution Status: filled (id abc123xyz)
━━━━━━━━━━━━━━━━━━━━━━
🔥⚡ LET'S RIDE THE WHALE! ⚡🔥
```

**Inline Buttons:**
- `🔗 Click Here to Match Rate on Kalshi` → Direct link to contract
- `🎯 Place $2.00 Bet Now` → One-tap bet callback

### EXPERIMENTAL Whale Call

```
💣⚠️ [DUNECALLS: EXPERIMENTAL WHALE CALL] ⚠️💣
━━━━━━━━━━━━━━━━━━━━━━
🧪 TIER: EXPERIMENTAL / HIGH-VOLATILITY
🎯 ASSET / CONTRACT: KXBTCD-26NOV0523-T92000 (NO)
💵 ENTRY PRICE: 32¢ | EXPIRY: 15m
🛡️ RISK GATE: MICRO-ALLOCATION (LIVE, CAPPED) (Size Capped: 30%)
📊 BRAIN SEPARATION: Tracked in Experimental Bucket
🔗 Click Here to Match Rate on Kalshi: https://kalshi.com/markets/kxbtc15m/kxbtcd-26nov0523-t92000
━━━━━━━━━━━━━━━━━━━━━━
📝 Raw Signal: "💣 BTC 15m NO below $92,000 max 35c - experimental degen play"
```

---

## Verification

Run the verification script to validate all changes:

```bash
python scripts/verify_dunecalls_formatting.py
```

Expected output:
```
✅ Passed: 5/5
🎉 ALL TESTS PASSED! DUNECALLS pipeline is ready for deployment.
```

---

## Deployment Notes

1. **Restart Required**: The trading engine must be restarted for changes to take effect
2. **Backward Compatible**: Internal class names (KINGS_PICKS_ACTIVE, KINGS_PREEMPTION) remain unchanged
3. **Partner Workflow**: Partners can now click the "🔗 Click Here to Match Rate on Kalshi" button to instantly open the correct contract page
4. **Priority Indicators**: The tier badges (⭐/🧪) allow partners to instantly identify high-conviction vs experimental calls
