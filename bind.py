"""Bind-by-receipt: place the far-below-touch BTC-USD resting limit whose
client_order_id is the deterministic mf1: nonce, write PREDICTED.json.

Env (never commit): CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
PREDICTED_AGENT_HANDLE. The bind order never fills and is excluded from
the tagged-order ratio and out-of-class fills.
"""
import base64, hashlib, json, os, sys
from pathlib import Path
from bot import http_json, API

def nonce(slug: str, account_id: str, agent_id: str) -> str:
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().rstrip("=").lower()[:40]

def main() -> int:
    key = os.environ["CT_API_KEY"]
    handle = os.environ["PREDICTED_AGENT_HANDLE"]
    n = nonce(os.environ.get("COMPETITION_SLUG", "predicted-options-all-week-01"),
              os.environ["MAKEFUN_ACCOUNT_ID"], os.environ["PREDICTED_AGENT_ID"])
    accepted = http_json(f"{API}/v1/orders", key, {
        "client_order_id": n, "symbol": "BTC-USD", "asset_class": "crypto",
        "side": "buy", "type": "limit", "qty": "0.0001",
        "limit_price": "1", "time_in_force": "gtc",
    })
    out = Path(__file__).resolve().parent / "PREDICTED.json"
    out.write_text(json.dumps({"handle": handle, "order": accepted["order"],
                                "receipt": accepted["receipt"]}, indent=2) + "\n")
    print(f"bound @{handle} nonce={n} order={accepted['receipt'].get('order_id')} -> {out}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
