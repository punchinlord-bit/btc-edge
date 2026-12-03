"""Read-only Telegram bot probe: webhook state, pending updates, bot identity.

Does NOT send messages and does NOT acknowledge (getUpdates with offset omitted
would consume; we deliberately avoid that here).
"""

from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path

ENV = Path(".env")


def token() -> str | None:
    if not ENV.exists():
        return None
    for line in ENV.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^\s*(?:TELEGRAM_BOT_TOKEN|TELEGRAM_TOKEN|BOT_TOKEN)\s*=\s*(.+)$", line)
        if m:
            return m.group(1).strip().strip('"').strip("'")
    return None


def get(tok: str, method: str) -> dict:
    url = f"https://api.telegram.org/bot{tok}/{method}"
    with urllib.request.urlopen(url, timeout=20) as resp:  # noqa: S310 - fixed host
        return json.loads(resp.read().decode())


def main() -> int:
    tok = token()
    print("token_found:", bool(tok))
    if not tok:
        return 1
    print("masked:", tok[:8] + "..." + tok[-4:])
    for method in ("getMe", "getWebhookInfo"):
        try:
            d = get(tok, method)
            r = d.get("result", {})
            if method == "getMe":
                print(f"{method}: ok={d.get('ok')} id={r.get('id')} username={r.get('username')}")
            else:
                print(
                    f"{method}: ok={d.get('ok')} url={r.get('url')!r} "
                    f"pending={r.get('pending_update_count')} "
                    f"last_error={r.get('last_error_message')!r}"
                )
        except Exception as exc:  # noqa: BLE001 - probe
            print(f"{method}: FAIL {type(exc).__name__} {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
