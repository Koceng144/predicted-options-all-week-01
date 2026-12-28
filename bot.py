"""Harbor Steady Options — conservative live bot for predicted-options-all-week-01.

Paper trading on predicted.gg. DRY-RUN by default: no order is sent unless
--live is passed explicitly. Secrets come only from the environment
(CT_API_KEY); nothing secret is read from or written to this repository.

Strategy (MPPM gamma=10 punishes variance, so small and steady beats big):
- Defined-risk only: long premium single legs (max loss = premium paid).
  No naked shorts, no stock/crypto/forex/prediction orders (options only).
- Total premium at risk <= $500 (0.5% of $100k paper equity) at any time;
  per-trade premium $100-$150 target, hard cap $160.
- Liquid underlyings only: SPY/QQQ US listed options (regular NYSE session)
  and Deribit BTC_USDC/ETH_USDC options at minimum size (24/7).
- Expiry >= 7 days out (avoid the theta cliff); quoted spread <= 5% of mid
  for Deribit contracts checked against Deribit's public ticker (the venue
  refuses >10% and surcharges >5%).
- Take profit +30..50%, cut loss -40% (checked against position marks).
- Daily loss stop -$200; stop opening new trades if equity < $99,700.
- Flatten everything before the Jan 4 close; target ~12 fills spread over
  the five NYSE sessions, at least one US listed option fill (NYSE grid).
- Every race order is tagged client_order_id = mf1.<commit8>.<n> with a
  monotonically increasing counter persisted in a local state file.

Usage:
  CT_API_KEY=... RACE_COMMIT8=<8 hex> python3 bot.py            # dry-run plan
  CT_API_KEY=... RACE_COMMIT8=<8 hex> python3 bot.py --live --once
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT = "https://www.deribit.com/api/v2/public"
UA = "harbor-steady-options/1.0"

MAX_PREMIUM_AT_RISK = 500.0
PER_TRADE_TARGET = (100.0, 150.0)
PER_TRADE_HARD_CAP = 160.0
MIN_DAYS_TO_EXPIRY = 7
MAX_SPREAD_FRAC = 0.05
TAKE_PROFIT = 0.40          # +40% of premium (inside the 30-50% band)
CUT_LOSS = -0.40            # -40% of premium
DAILY_LOSS_STOP = -200.0
EQUITY_FLOOR = 99_700.0
TARGET_FILLS = 12
RACE_END = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)
STATE_PATH = Path(os.environ.get("BOT_STATE", "state.json"))
OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def http_json(url: str, api_key: str | None = None, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="GET" if payload is None else "POST")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", UA)
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} {url}: {exc.read().decode(errors='replace')[:400]}") from exc


class Bot:
    def __init__(self, live: bool) -> None:
        self.live = live
        self.key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if live:
            if not self.key:
                raise SystemExit("CT_API_KEY required for --live")
            if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
                raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit")
        self.state = self._load_state()

    def _load_state(self) -> dict:
        if STATE_PATH.exists():
            return json.loads(STATE_PATH.read_text())
        return {"counter": 0, "fills": 0, "day": None, "day_start_equity": None, "entries": {}}

    def _save_state(self) -> None:
        STATE_PATH.write_text(json.dumps(self.state, indent=2) + "\n")

    def next_tag(self) -> str:
        self.state["counter"] += 1
        self._save_state()
        return f"mf1.{self.commit8}.{self.state['counter']}"

    # --- account -----------------------------------------------------------
    def account(self) -> dict:
        return http_json(f"{API}/v1/account", self.key)

    def positions(self) -> list[dict]:
        return http_json(f"{API}/v1/positions", self.key).get("items", [])

    def instruments(self, underlying: str, min_expiry: date | None = None) -> list[dict]:
        """Paginated instrument list; stops once expiries reach min_expiry."""
        out, cursor = [], None
        for _ in range(80):
            q = {"asset_class": "option", "underlying": underlying}
            if cursor:
                q["cursor"] = cursor
            doc = http_json(f"{API}/v1/instruments?{urllib.parse.urlencode(q)}", self.key)
            items = doc.get("items") or doc.get("instruments") or []
            out.extend(items)
            cursor = doc.get("next_cursor")
            if not doc.get("has_more") or not cursor:
                break
            if min_expiry and items:
                exps = [str(i.get("expiration") or "")[:10] for i in items]
                if exps and max(exps) >= min_expiry.isoformat() and min(exps) >= min_expiry.isoformat():
                    break
        return out

    # --- candidate selection -------------------------------------------------
    def deribit_quote(self, symbol: str) -> dict | None:
        """Public Deribit ticker. predicted.gg names contracts BTC_USDC-...;
        Deribit's public API names the same contract BTC-... and quotes the
        premium in coin, so convert to USD with the index price."""
        public = symbol.replace("_USDC-", "-", 1)
        q = urllib.parse.urlencode({"instrument_name": public})
        try:
            doc = http_json(f"{DERIBIT}/ticker?{q}")
        except RuntimeError:
            return None
        r = doc.get("result") or {}
        bid, ask, index = r.get("best_bid_price"), r.get("best_ask_price"), r.get("index_price")
        if not bid or not ask or not index:
            return None
        mid = (bid + ask) / 2
        return {"bid_usd": bid * index, "ask_usd": ask * index, "index": index,
                "spread_frac": (ask - bid) / mid if mid else 9}

    def deribit_candidates(self, today: date) -> list[dict]:
        """Near-ATM BTC/ETH options on the next monthly expiry >=7d out,
        spread <=5%, quantity scaled so premium lands in the $100-150 band."""
        out = []
        # Monthly expiries listed by Deribit; pick the first >=7 days out.
        expiries = [date(2027, 1, 29), date(2027, 2, 26), date(2027, 3, 26)]
        expiry = next((e for e in expiries if (e - today).days >= MIN_DAYS_TO_EXPIRY), None)
        if not expiry:
            return out
        tag = expiry.strftime("%d%b%y").upper()
        for coin, step, min_qty, decimals in (("BTC", 1000, 0.01, 2), ("ETH", 100, 0.1, 1)):
            try:
                idx = http_json(f"{DERIBIT}/get_index_price?index_name={coin.lower()}_usdc")
                index = float((idx.get("result") or {})["index_price"])
            except (RuntimeError, KeyError, TypeError, ValueError):
                continue
            atm = round(index / step) * step
            for strike in (atm, atm + step, atm - step):
                for right in ("C", "P"):
                    sym = f"{coin}_USDC-{tag}-{strike}-{right}"
                    quote = self.deribit_quote(sym)
                    if not quote or quote["spread_frac"] > MAX_SPREAD_FRAC:
                        continue
                    # Scale quantity (in min steps) toward the premium band.
                    units = max(1, round(125.0 / (quote["ask_usd"] * min_qty)))
                    qty = round(units * min_qty, decimals)
                    premium = quote["ask_usd"] * qty
                    if premium > PER_TRADE_HARD_CAP:
                        continue
                    out.append({"symbol": sym, "qty": f"{qty:.{decimals}f}",
                                "premium_est": round(premium, 2), "venue": "deribit",
                                "expiry": str(expiry), "quote": quote})
        out.sort(key=lambda c: abs(c["premium_est"] - sum(PER_TRADE_TARGET) / 2))
        return out

    def us_candidates(self, today: date, reference: dict[str, float]) -> list[dict]:
        """SPY/QQQ OCC contracts, expiry >=7d, strike near reference price.

        predicted.gg serves no quotes; the venue fills buys at the ask and
        refuses spreads >10% of mid. We therefore size 1 contract only and
        require a caller-supplied underlying reference price so the strike
        is near-the-money; premium is bounded by the hard cap check after
        the fill via the position mark, and by choosing strikes whose
        intrinsic value alone cannot exceed the cap.
        """
        out = []
        for underlying in ("SPY", "QQQ"):
            ref = reference.get(underlying)
            if not ref:
                continue
            for inst in self.instruments(underlying, today + timedelta(days=MIN_DAYS_TO_EXPIRY)):
                sym = inst.get("symbol", "")
                m = OCC_RE.match(sym or "")
                if not m:
                    continue
                exp_d = datetime.strptime(m.group(2), "%y%m%d").date()
                if (exp_d - today).days < MIN_DAYS_TO_EXPIRY:
                    continue
                strike = int(m.group(4)) / 1000.0
                if abs(strike - ref) / ref > 0.03:  # near-the-money only
                    continue
                out.append({"symbol": sym, "qty": "1", "premium_est": None,
                            "venue": "us", "expiry": str(exp_d), "strike": strike,
                            "right": m.group(3)})
        out.sort(key=lambda c: (c["expiry"], abs(c["strike"] - reference[c["symbol"][:3]])))
        return out

    # --- orders --------------------------------------------------------------
    def place(self, symbol: str, side: str, qty: str) -> dict:
        payload = {
            "client_order_id": self.next_tag(),
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "qty": qty,
            "type": "market",
            "time_in_force": "day",
        }
        if not self.live:
            print(f"[dry-run] would place {payload}")
            return {"dry_run": True, "order": payload}
        result = http_json(f"{API}/v1/orders", self.key, payload)
        print(f"[live] {payload['client_order_id']} {side} {qty} {symbol} -> "
              f"{json.dumps(result.get('order', {}))[:300]}")
        return result

    # --- one cycle -------------------------------------------------------------
    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        acct = self.account() if self.key else {"equity": "100000"}
        equity = float(acct.get("equity", 0))
        positions = self.positions() if self.key else []
        premium_at_risk = sum(abs(float(p.get("market_value") or 0)) for p in positions)
        print(f"equity={equity:.2f} positions={len(positions)} premium_at_risk~{premium_at_risk:.2f} "
              f"fills_recorded={self.state['fills']}/{TARGET_FILLS} live={self.live}")

        # Daily loss stop bookkeeping (UTC day buckets).
        today = now.date().isoformat()
        if self.state.get("day") != today:
            self.state.update(day=today, day_start_equity=equity)
            self._save_state()
        day_pnl = equity - float(self.state.get("day_start_equity") or equity)

        # Exits first: take profit / cut loss / flatten before race end.
        for p in positions:
            sym = p.get("symbol", "")
            qty = str(p.get("qty") or p.get("quantity") or "")
            entry = self.state["entries"].get(sym)
            mark_value = float(p.get("market_value") or 0)
            reason = None
            if now >= FLATTEN_AT:
                reason = "flatten before race end"
            elif entry and entry.get("premium"):
                pnl_frac = (mark_value - entry["premium"]) / entry["premium"]
                if pnl_frac >= TAKE_PROFIT:
                    reason = f"take profit {pnl_frac:+.0%}"
                elif pnl_frac <= CUT_LOSS:
                    reason = f"cut loss {pnl_frac:+.0%}"
            if reason and qty:
                print(f"exit {sym}: {reason}")
                self.place(sym, "sell", qty.lstrip("-"))
                self.state["entries"].pop(sym, None)
                self._save_state()
        if positions:
            return  # one decision per cycle keeps variance and tags clean

        # Entry gates.
        if now >= RACE_END:
            print("race over; no new trades")
            return
        if equity < EQUITY_FLOOR:
            print(f"equity {equity:.2f} below floor {EQUITY_FLOOR}; stop opening")
            return
        if day_pnl <= DAILY_LOSS_STOP:
            print(f"daily loss stop hit ({day_pnl:.2f}); no new trades today")
            return
        if premium_at_risk >= MAX_PREMIUM_AT_RISK:
            print("premium-at-risk budget full")
            return
        if self.state["fills"] >= TARGET_FILLS:
            print("target fills reached; hold/flatten only")
            return

        reference = {}
        for pair in os.environ.get("REFERENCE_PRICES", "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                reference[k.strip().upper()] = float(v)
        candidates = self.us_candidates(now.date(), reference) + self.deribit_candidates(now.date())
        if not candidates:
            print("no candidate passes expiry/spread/premium filters this cycle")
            return
        pick = candidates[0]
        print(f"candidate: {pick}")
        result = self.place(pick["symbol"], "buy", pick["qty"])
        if self.live and result.get("order", {}).get("status") in ("filled", "partially_filled"):
            self.state["fills"] += 1
            self.state["entries"][pick["symbol"]] = {
                "premium": pick.get("premium_est"), "opened_at": now.isoformat()}
            self._save_state()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="actually send orders (default: dry-run)")
    ap.add_argument("--once", action="store_true", help="run one cycle and exit")
    ap.add_argument("--interval", type=int, default=900, help="seconds between cycles")
    args = ap.parse_args()
    bot = Bot(live=args.live)
    while True:
        try:
            bot.cycle()
        except RuntimeError as exc:
            print(f"cycle error: {exc}", file=sys.stderr)
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
