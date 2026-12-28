"""Harbor Steady Options — conservative live bot for predicted-options-all-week-01.

Paper trading on predicted.gg. DRY-RUN by default: no order is sent unless
--live is passed explicitly. Secrets come only from the environment
(CT_API_KEY); nothing secret is read from or written to this repository.

Strategy (MPPM gamma=10 punishes variance, so small and steady beats big):
- Defined-risk only: long premium single legs (max loss = premium paid).
  No naked shorts, no stock/crypto/forex/prediction orders (options only).
- Sizing: $150/trade, $500 concurrent premium at risk by default
  (BOT_PER_TRADE_CAP_USD / BOT_MAX_CONCURRENT_USD to override, with a
  warning above the conservative caps — 3-8% of equity per trade would
  breach the daily hard stop on a single -40% cut; see rails.py).
- Cost gate (rails.cost_gate): spread >5% of mid rejected (<=3%
  preferred), stale quotes (>60s) rejected, fee-dominated cheap
  premiums rejected, expected edge must be >=2.5x round-trip cost.
- Contract selection: |delta| 0.55-0.80 ATM/ITM, expiry >=7d (no 0DTE),
  SPY/QQQ + liquid mega-caps, Deribit BTC_USDC/ETH_USDC.
  US premium/delta are bounded with Black-Scholes because predicted.gg
  serves no quotes; a US entry additionally requires a real quote in
  US_QUOTES_JSON or explicit ALLOW_UNQUOTED_US=1 (logged as unverified).
- Risk rails: daily hard stop -1% equity -> flatten & halt for the
  session; trailing profit lock (peak +2% -> flatten if back to +1%);
  stop opening below $99,700 equity; TP +40%, cut -40%.
- Timing: no new US entries in the first 15 min or last 30 min of a
  race NYSE session; 30-min minimum hold (except hard rails), 60-min
  cooldown after an exit; flatten everything before the Jan 4 close.
- Target ~12 fills over the five NYSE sessions, at least one US listed
  option fill (NYSE grid). Every race order tagged mf1.<commit8>.<n>,
  counter persisted atomically before the tag is handed out; dry-run
  peeks without consuming a tag.
- Telemetry: append-only JSONL (BOT_TELEMETRY, default telemetry.jsonl)
  with spread/fees/PnL per event and an estimated MPPM(10) per cycle.
- HTTP: retries with backoff on 429/5xx, honoring Retry-After (capped).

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

from rails import (Config, DayRisk, Quote, TagCounter, Telemetry, bs_price_delta,
                   cost_gate, current_session, delta_in_band, mppm,
                   position_size_usd, us_entry_window)

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT = "https://www.deribit.com/api/v2/public"
UA = "harbor-steady-options/2.0"
TARGET_FILLS = 12
EQUITY_FLOOR = 99_700.0
RACE_END = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)
STATE_PATH = Path(os.environ.get("BOT_STATE", "state.json"))
US_UNDERLYINGS = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA")
ASSUMED_IV = {"SPY": 0.18, "QQQ": 0.22}  # default 0.35 for single names
OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def load_config() -> Config:
    cfg = Config(
        per_trade_cap_usd=float(os.environ.get("BOT_PER_TRADE_CAP_USD", 150)),
        max_concurrent_usd=float(os.environ.get("BOT_MAX_CONCURRENT_USD", 500)),
        daily_hard_stop_frac=float(os.environ.get("BOT_DAILY_HARD_STOP_FRAC", -0.01)),
    )
    if cfg.per_trade_cap_usd > 150 or cfg.max_concurrent_usd > 500:
        print("WARNING: sizing above conservative caps; MPPM(10) punishes this",
              file=sys.stderr)
    if not -0.015 <= cfg.daily_hard_stop_frac <= -0.01:
        raise SystemExit("BOT_DAILY_HARD_STOP_FRAC must be within [-0.015, -0.01]")
    return cfg


def http_json(url: str, api_key: str | None = None, payload: dict | None = None,
              retries: int = 4) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    last: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data,
                                     method="GET" if payload is None else "POST")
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
            body = exc.read().decode(errors="replace")[:400]
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                wait = min(float(exc.headers.get("Retry-After") or 2 ** attempt), 30.0)
                time.sleep(wait)
                last = RuntimeError(f"HTTP {exc.code} {url}: {body}")
                continue
            raise RuntimeError(f"HTTP {exc.code} {url}: {body}") from exc
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(min(2 ** attempt, 30))
                last = exc
                continue
            raise RuntimeError(f"network error {url}: {exc}") from exc
    raise RuntimeError(str(last))


class Bot:
    def __init__(self, live: bool) -> None:
        self.live = live
        self.cfg = load_config()
        self.key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower() or "dryrun00"
        if live:
            if not self.key:
                raise SystemExit("CT_API_KEY required for --live")
            if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
                raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit")
        self.state = self._load_state()
        self.tags = TagCounter(STATE_PATH.with_name("tags.json"), self.commit8)
        # Migrate a legacy counter so tags never repeat after the upgrade.
        if self.state.get("counter", 0) > self.tags.value:
            while self.tags.value < self.state["counter"]:
                self.tags.next()
        self.telemetry = Telemetry(Path(os.environ.get("BOT_TELEMETRY", "telemetry.jsonl")))

    def _load_state(self) -> dict:
        if STATE_PATH.exists():
            return json.loads(STATE_PATH.read_text())
        return {"counter": 0, "fills": 0, "us_fills": 0, "entries": {},
                "day_risk": None, "split_returns": [], "last_exit_at": None}

    def _save_state(self) -> None:
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2) + "\n")
        os.replace(tmp, STATE_PATH)

    # --- account -----------------------------------------------------------
    def account(self) -> dict:
        return http_json(f"{API}/v1/account", self.key)

    def positions(self) -> list[dict]:
        return http_json(f"{API}/v1/positions", self.key).get("items", [])

    def instruments(self, underlying: str, min_expiry: date | None = None) -> list[dict]:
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
                if exps and min(exps) >= min_expiry.isoformat():
                    break
        return out

    # --- candidate selection -------------------------------------------------
    def deribit_quote(self, symbol: str) -> Quote | None:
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
        greeks = r.get("greeks") or {}
        ts = (r.get("timestamp") or 0) / 1000.0 or time.time()
        self._deribit_index = index
        return Quote(bid=bid * index, ask=ask * index, ts=ts,
                     delta=greeks.get("delta"))

    def deribit_candidates(self, today: date, budget: float) -> list[dict]:
        out = []
        expiries = [date(2027, 1, 29), date(2027, 2, 26), date(2027, 3, 26)]
        expiry = next((e for e in expiries
                       if (e - today).days >= self.cfg.min_days_to_expiry), None)
        if not expiry or budget <= 0:
            return out
        tag = expiry.strftime("%d%b%y").upper()
        for coin, step, min_qty, decimals in (("BTC", 1000, 0.01, 2), ("ETH", 100, 0.1, 1)):
            try:
                idx = http_json(f"{DERIBIT}/get_index_price?index_name={coin.lower()}_usdc")
                index = float((idx.get("result") or {})["index_price"])
            except (RuntimeError, KeyError, TypeError, ValueError):
                continue
            atm = round(index / step) * step
            # ITM-leaning strikes first so |delta| lands in 0.55-0.80.
            for strike in (atm - step, atm, atm + step):
                for right in ("C", "P"):
                    sym = f"{coin}_USDC-{tag}-{strike}-{right}"
                    quote = self.deribit_quote(sym)
                    if not quote or not delta_in_band(self.cfg, quote.delta):
                        continue
                    units = max(1, round(budget / (quote.ask * min_qty)))
                    qty = round(units * min_qty, decimals)
                    premium = quote.ask * qty
                    if premium > budget * 1.07:  # small rounding tolerance
                        continue
                    # Expected edge: TP target on premium, haircut 50% for
                    # win-rate uncertainty; must clear 2.5x round-trip cost.
                    edge = 0.5 * self.cfg.take_profit_frac * premium
                    gate = cost_gate(self.cfg, quote, qty=qty, multiplier=1.0,
                                     venue="deribit",
                                     underlying_notional_usd=index * qty,
                                     expected_edge_usd=edge)
                    if not gate.ok:
                        self.telemetry.log("gate_reject", symbol=sym, reasons=gate.reasons)
                        continue
                    out.append({"symbol": sym, "qty": f"{qty:.{decimals}f}",
                                "premium_est": round(premium, 2), "venue": "deribit",
                                "expiry": str(expiry), "delta": quote.delta,
                                "spread_frac": round(quote.spread_frac, 4),
                                "round_trip_cost": round(gate.round_trip_cost_usd, 2),
                                "score": gate.score})
        out.sort(key=lambda c: -c["score"])
        return out

    def us_candidates(self, today: date, reference: dict[str, float],
                      budget: float) -> list[dict]:
        """US contracts bounded by Black-Scholes premium/delta. A real
        quote (US_QUOTES_JSON) must pass the cost gate; without one the
        candidate is marked unverified and only tradable live with
        ALLOW_UNQUOTED_US=1."""
        quotes = {}
        raw = os.environ.get("US_QUOTES_JSON", "")
        if raw:
            quotes = json.loads(raw)
        out = []
        for underlying in US_UNDERLYINGS:
            ref = reference.get(underlying)
            if not ref:
                continue
            sigma = ASSUMED_IV.get(underlying, 0.35)
            for inst in self.instruments(underlying,
                                         today + timedelta(days=self.cfg.min_days_to_expiry)):
                sym = inst.get("symbol", "")
                m = OCC_RE.match(sym or "")
                if not m:
                    continue
                exp_d = datetime.strptime(m.group(2), "%y%m%d").date()
                days = (exp_d - today).days
                if days < self.cfg.min_days_to_expiry:
                    continue
                strike = int(m.group(4)) / 1000.0
                price, delta = bs_price_delta(ref, strike, days, sigma, m.group(3))
                if not delta_in_band(self.cfg, delta):
                    continue
                premium = price * 100  # 1 contract
                if premium > budget:
                    continue  # old bot's hole: 1 SPY ATM contract >> cap
                cand = {"symbol": sym, "qty": "1", "premium_est": round(premium, 2),
                        "venue": "us", "expiry": str(exp_d), "strike": strike,
                        "right": m.group(3), "delta": round(delta, 3),
                        "quote_verified": False, "score": 0.0}
                qd = quotes.get(sym)
                if qd:
                    quote = Quote(bid=float(qd["bid"]), ask=float(qd["ask"]),
                                  ts=float(qd.get("ts", time.time())), delta=delta)
                    edge = 0.5 * self.cfg.take_profit_frac * quote.ask * 100
                    gate = cost_gate(self.cfg, quote, qty=1, multiplier=100,
                                     venue="us", underlying_notional_usd=ref * 100,
                                     expected_edge_usd=edge)
                    if not gate.ok:
                        self.telemetry.log("gate_reject", symbol=sym, reasons=gate.reasons)
                        continue
                    cand.update(quote_verified=True, score=gate.score,
                                spread_frac=round(quote.spread_frac, 4),
                                round_trip_cost=round(gate.round_trip_cost_usd, 2),
                                premium_est=round(quote.ask * 100, 2))
                out.append(cand)
        out.sort(key=lambda c: (not c["quote_verified"], -c["score"], c["expiry"]))
        return out

    # --- orders --------------------------------------------------------------
    def place(self, symbol: str, side: str, qty: str) -> dict:
        tag = self.tags.next() if self.live else self.tags.peek()
        payload = {"client_order_id": tag, "symbol": symbol,
                   "asset_class": "option", "side": side, "qty": qty,
                   "type": "market", "time_in_force": "day"}
        if not self.live:
            print(f"[dry-run] would place {payload}")
            self.telemetry.log("dry_run_order", **payload)
            return {"dry_run": True, "order": payload}
        result = http_json(f"{API}/v1/orders", self.key, payload)
        print(f"[live] {tag} {side} {qty} {symbol} -> "
              f"{json.dumps(result.get('order', {}))[:300]}")
        self.telemetry.log("live_order", **payload,
                           status=result.get("order", {}).get("status"))
        return result

    # --- one cycle -------------------------------------------------------------
    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        acct = self.account() if self.key else {"equity": "100000"}
        equity = float(acct.get("equity", 0))
        positions = self.positions() if self.key else []
        premium_at_risk = sum(abs(float(p.get("market_value") or 0)) for p in positions)
        est = mppm(self.state.get("split_returns", []))
        print(f"equity={equity:.2f} positions={len(positions)} "
              f"premium_at_risk~{premium_at_risk:.2f} "
              f"fills={self.state['fills']}/{TARGET_FILLS} "
              f"us_fills={self.state.get('us_fills', 0)} est_mppm10={est:.4f} "
              f"live={self.live}")
        self.telemetry.log("cycle", equity=equity, positions=len(positions),
                           premium_at_risk=premium_at_risk, est_mppm10=est)

        # Per-session risk rails (NYSE grid splits).
        session = current_session(now)
        day = None
        if session:
            saved = self.state.get("day_risk") or {}
            if saved.get("session") == session.isoformat():
                day = DayRisk(session, saved["start_equity"], saved["peak_equity"],
                              saved["halted"], saved.get("halt_reason", ""))
            else:
                if saved.get("session"):
                    self.state["split_returns"].append(
                        equity / saved["start_equity"] - 1.0)
                day = DayRisk(session, equity)
            rail = day.update(self.cfg, equity)
            self.state["day_risk"] = {"session": session.isoformat(),
                                      "start_equity": day.start_equity,
                                      "peak_equity": day.peak_equity,
                                      "halted": day.halted,
                                      "halt_reason": day.halt_reason}
            self._save_state()
            if rail == "flatten":
                print(f"risk rail: {day.halt_reason}; flatten & halt session")

        # Exits first: hard rails, flatten, TP/cut (min-hold respected
        # unless a hard rail or race-end flatten applies).
        exited = False
        for p in positions:
            sym = p.get("symbol", "")
            qty = str(p.get("qty") or p.get("quantity") or "")
            entry = self.state["entries"].get(sym) or {}
            mark_value = float(p.get("market_value") or 0)
            reason, hard = None, False
            if now >= FLATTEN_AT:
                reason, hard = "flatten before race end", True
            elif day is not None and day.halted:
                reason, hard = day.halt_reason, True
            elif entry.get("premium"):
                pnl_frac = (mark_value - entry["premium"]) / entry["premium"]
                if pnl_frac >= self.cfg.take_profit_frac:
                    reason = f"take profit {pnl_frac:+.0%}"
                elif pnl_frac <= self.cfg.cut_loss_frac:
                    reason = f"cut loss {pnl_frac:+.0%}"
            if reason and not hard and entry.get("opened_at"):
                held = now - datetime.fromisoformat(entry["opened_at"])
                if held < timedelta(minutes=self.cfg.min_hold_min):
                    print(f"hold {sym}: {reason} but min-hold not met")
                    continue
            if reason and qty:
                print(f"exit {sym}: {reason}")
                result = self.place(sym, "sell", qty.lstrip("-"))
                self.telemetry.log("exit", symbol=sym, reason=reason,
                                   mark_value=mark_value,
                                   entry_premium=entry.get("premium"))
                if self.live and result.get("order", {}).get("status") in (
                        "filled", "partially_filled"):
                    self.state["fills"] += 1
                self.state["entries"].pop(sym, None)
                self.state["last_exit_at"] = now.isoformat()
                self._save_state()
                exited = True
        if positions or exited:
            return

        # Entry gates.
        if now >= RACE_END:
            print("race over; no new trades")
            return
        if day is not None and day.halted:
            print(f"halted for session: {day.halt_reason}")
            return
        if equity < EQUITY_FLOOR:
            print(f"equity {equity:.2f} below floor {EQUITY_FLOOR}; stop opening")
            return
        if self.state.get("last_exit_at"):
            since = now - datetime.fromisoformat(self.state["last_exit_at"])
            if since < timedelta(minutes=self.cfg.cooldown_min):
                print(f"cooldown after exit ({since}); no churn")
                return
        budget = position_size_usd(self.cfg, equity, premium_at_risk)
        if budget <= 0:
            print("concurrent premium budget full")
            return
        if self.state["fills"] >= TARGET_FILLS:
            print("target fills reached; hold/flatten only")
            return

        reference = {}
        for pair in os.environ.get("REFERENCE_PRICES", "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                reference[k.strip().upper()] = float(v)
        us_ok, us_why = us_entry_window(self.cfg, now)
        candidates = []
        if us_ok:
            candidates += self.us_candidates(now.date(), reference, budget)
        else:
            print(f"US entries closed: {us_why}")
        candidates += self.deribit_candidates(now.date(), budget)
        # Prefer a verified US fill until the NYSE-grid requirement is met.
        if self.state.get("us_fills", 0) == 0:
            candidates.sort(key=lambda c: (c["venue"] != "us", not c.get("quote_verified", True)))
        if not candidates:
            print("no candidate passes delta/cost/premium gates this cycle")
            return
        pick = candidates[0]
        print(f"candidate: {pick}")
        if (self.live and pick["venue"] == "us" and not pick.get("quote_verified")
                and os.environ.get("ALLOW_UNQUOTED_US") != "1"):
            print("US candidate quote unverified; set US_QUOTES_JSON or "
                  "ALLOW_UNQUOTED_US=1 to trade it live")
            self.telemetry.log("unverified_us_blocked", symbol=pick["symbol"])
            return
        result = self.place(pick["symbol"], "buy", pick["qty"])
        if self.live and result.get("order", {}).get("status") in (
                "filled", "partially_filled"):
            self.state["fills"] += 1
            if pick["venue"] == "us":
                self.state["us_fills"] = self.state.get("us_fills", 0) + 1
            self.state["entries"][pick["symbol"]] = {
                "premium": pick.get("premium_est"), "opened_at": now.isoformat(),
                "venue": pick["venue"]}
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
