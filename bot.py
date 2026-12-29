"""Harbor Steady Options — conservative live bot for predicted-options-all-week-01.

Paper trading on predicted.gg. DRY-RUN by default: no order is sent unless
--live is passed explicitly. Secrets come only from the environment
(CT_API_KEY); nothing secret is read from or written to this repository.

Strategy (MPPM gamma=10 punishes variance, so small and steady beats big):
- Defined-risk only: long premium single legs (max loss = premium paid).
  No naked shorts, no stock/crypto/forex/prediction orders (options only).
- Sizing: $1,500/trade (1.5% equity), $4,000 concurrent premium at
  risk by default (BOT_PER_TRADE_CAP_USD / BOT_MAX_CONCURRENT_USD to
  override, warning above $2,000/$4,000). The old $150 cap could not
  buy one realistic SPY/QQQ ATM/ITM contract (100x, DTE>=7), risking
  zero US fills and the wrong scoring grid; TP +30% / cut -20% keeps
  one cut ~$300 = -0.3% equity, inside the -1% daily hard stop.
- Cost gate (rails.cost_gate): spread >5% of mid rejected (<=3%
  preferred), stale quotes (>60s) rejected, fee-dominated cheap
  premiums rejected, expected edge must be >=2.5x round-trip cost.
- Contract selection: |delta| 0.55-0.80 ATM/ITM, 7<=DTE<=35 (no
  0DTE), SPY/QQQ + liquid mega-caps, Deribit BTC_USDC/ETH_USDC found
  via live get_instruments discovery (currency=USDC). Direction comes
  from public Deribit perpetual candles (EMA 12/26 + 6h momentum):
  calls only bullish, puts only bearish, chop = no Deribit trade.
  Expected edge = haircut |delta| x realized-vol expected move,
  capped at the TP target (rails.expected_edge_usd).
  US premium/delta are bounded with Black-Scholes because predicted.gg
  serves no quotes ("bring your own quotes"): the operator must keep
  REFERENCE_PRICES fresh (set REFERENCE_PRICES_TS=<epoch>; older than
  REFERENCE_MAX_AGE_S=120s is stale) and supply US_QUOTES_JSON with a
  fresh ts (cost gate rejects >60s) for a verified US fill, or set
  ALLOW_UNQUOTED_US=1 explicitly (logged unverified). Without fresh
  reference prices no US candidate is generated, so >=1 US fill
  depends on that feed staying live during the session.
- Risk rails: daily hard stop -1% equity -> flatten & halt the bucket;
  tiered profit lock (peak +0.4/+0.8/+1.5/+2.5% -> floor
  +0.2/+0.5/+1.0/+1.8%, flatten on give-back, Deribit premium
  de-risked x0.75/x0.5/x0.35 as tiers arm); stop opening below
  $98,500 equity; TP +30%, cut -20%. Off-hours (Deribit
  24/7) the bucket falls back to the UTC date, so rails still run.
- Timing: no new US entries in the first 15 min or last 30 min of a
  race NYSE session; US positions flattened before 15:45 ET EVERY
  session (never carried overnight / over the Dec 31 -> Jan 4 gap);
  30-min minimum hold (except hard rails and cut-loss, which exit
  immediately), 60-min cooldown after an exit; flatten everything
  before the Jan 4 close.
- Reconciliation each cycle: entry cost basis from /v1/positions
  (cost_basis/avg_cost, not premium estimates), fills from the signed
  window gates (window_fills) and US fills / pending orders from
  GET /v1/orders, so accepted -> filled transitions are never missed.
- Fill pacing toward 14 fills (gate >=10) over the five NYSE
  sessions, at least one US listed option fill (NYSE grid). Behind
  pace: smaller Deribit premium (x0.5, x0.35 critical), faster
  cooldown, cheapest gate-passing contract; gates never relaxed.
  Ahead of pace: 4x edge required, 90-min cooldown, no churn. Every race order tagged mf1.<commit8>.<n>,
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
from dataclasses import replace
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
                   cost_gate, count_order_fills, delta_in_band,
                   expected_edge_usd, fill_pacing, filter_deribit_instruments,
                   is_us_occ_symbol, mppm, position_cost_basis_usd,
                   position_size_usd, risk_day_key, sessions_elapsed,
                   trend_signal, us_entry_window, us_eod_flatten_due)

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DERIBIT = "https://www.deribit.com/api/v2/public"
UA = "harbor-steady-options/3.0"
TARGET_FILLS = 14  # pacing target (gate >=10, buffer for pending/rejected)
# Lowered 99_700 -> 98_500 on 2026-12-30 (Rozak approved): the old floor
# left room for exactly one cut-loss (~-$300 on $1,500 premium), after
# which equity sat $31 below it with 0 positions and 2/10 gate fills --
# idle forever, gate failure guaranteed. 98_500 gives ~3 more cuts of
# headroom at the same $1,500 size; daily -1% hard stop still applies.
EQUITY_FLOOR = 98_500.0
RACE_END = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)
STATE_PATH = Path(os.environ.get("BOT_STATE", "state.json"))
US_UNDERLYINGS = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA")
ASSUMED_IV = {"SPY": 0.18, "QQQ": 0.22}  # default 0.35 for single names
OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def load_config() -> Config:
    cfg = Config(
        per_trade_cap_usd=float(os.environ.get("BOT_PER_TRADE_CAP_USD", 1500)),
        max_concurrent_usd=float(os.environ.get("BOT_MAX_CONCURRENT_USD", 4000)),
        daily_hard_stop_frac=float(os.environ.get("BOT_DAILY_HARD_STOP_FRAC", -0.01)),
    )
    if cfg.per_trade_cap_usd > 2000 or cfg.max_concurrent_usd > 4000:
        print("WARNING: sizing above $2,000/trade or $4,000 concurrent; "
              "MPPM(10) punishes this", file=sys.stderr)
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


def filter_unverified_us(candidates: list[dict], *, live: bool,
                         allow_unquoted_us: bool) -> tuple[list[dict], list[dict]]:
    """Split candidates into (eligible, skipped_unverified_us).

    Live, an unverified US candidate (missing a fresh quote or fresh
    reference prices) is ineligible unless ALLOW_UNQUOTED_US=1 was set
    explicitly. Skipping it — rather than aborting the cycle — lets a
    valid Deribit candidate behind it in the sorted list still trade,
    so a stale US feed cannot block Deribit for the whole NYSE session.
    Dry-run keeps everything for preview."""
    if not live or allow_unquoted_us:
        return list(candidates), []
    eligible, skipped = [], []
    for c in candidates:
        if c["venue"] == "us" and not (c.get("quote_verified")
                                       and c.get("reference_fresh")):
            skipped.append(c)
        else:
            eligible.append(c)
    return eligible, skipped


def tp_cut_exit(pnl_frac: float, cfg: Config) -> tuple[str | None, bool]:
    """(reason, hard) for take-profit / cut-loss. Cut-loss is hard: it
    bypasses min_hold_min so a sudden drop exits immediately instead of
    bleeding for the rest of the minimum hold. Take-profit stays soft
    so min-hold still guards against exiting on noise."""
    if pnl_frac >= cfg.take_profit_frac:
        return f"take profit {pnl_frac:+.0%}", False
    if pnl_frac <= cfg.cut_loss_frac:
        return f"cut loss {pnl_frac:+.0%}", True
    return None, False


class Bot:
    def __init__(self, live: bool) -> None:
        self.live = live
        self.base_cfg = load_config()
        self.cfg = self.base_cfg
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
                "day_risk": None, "split_returns": [], "last_exit_at": None,
                "pending_orders": []}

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
        """Ticker for the actual USDC-settled contract traded on
        predicted.gg. Prices are already in USDC/USD terms — the old
        code quoted the BTC-settled namesake and multiplied by index,
        which priced a different contract."""
        q = urllib.parse.urlencode({"instrument_name": symbol})
        try:
            doc = http_json(f"{DERIBIT}/ticker?{q}")
        except RuntimeError:
            return None
        r = doc.get("result") or {}
        bid, ask = r.get("best_bid_price"), r.get("best_ask_price")
        if not bid or not ask:
            return None
        greeks = r.get("greeks") or {}
        ts = (r.get("timestamp") or 0) / 1000.0 or time.time()
        return Quote(bid=float(bid), ask=float(ask), ts=ts,
                     delta=greeks.get("delta"))

    def deribit_signal(self, coin: str):
        """Trend/momentum from public perpetual candles (hourly, 96h)."""
        now_ms = int(time.time() * 1000)
        q = urllib.parse.urlencode({
            "instrument_name": f"{coin}_USDC-PERPETUAL",
            "start_timestamp": now_ms - 96 * 3600 * 1000,
            "end_timestamp": now_ms, "resolution": 60})
        try:
            doc = http_json(f"{DERIBIT}/get_tradingview_chart_data?{q}")
            closes = (doc.get("result") or {}).get("close") or []
        except RuntimeError:
            closes = []
        return trend_signal([float(c) for c in closes])

    def deribit_candidates(self, today: date, budget: float) -> list[dict]:
        """Live discovery + directional filter. No blind call/put loop:
        each coin trades only in its signal direction, chop = skip."""
        if budget <= 0:
            return []
        signals, index_by_base = {}, {}
        for coin in ("BTC", "ETH"):
            signals[coin] = self.deribit_signal(coin)
            try:
                idx = http_json(f"{DERIBIT}/get_index_price?index_name={coin.lower()}_usdc")
                index_by_base[coin] = float((idx.get("result") or {})["index_price"])
            except (RuntimeError, KeyError, TypeError, ValueError):
                pass
            sig = signals[coin]
            print(f"signal {coin}: {sig.direction} ema12={sig.ema_fast:.2f} "
                  f"ema26={sig.ema_slow:.2f} mom6h={sig.momentum_frac:+.2%} "
                  f"exp_move24h={sig.expected_move_frac:.2%}")
            self.telemetry.log("signal", coin=coin, direction=sig.direction,
                               momentum_frac=sig.momentum_frac,
                               expected_move_frac=sig.expected_move_frac)
        try:
            doc = http_json(f"{DERIBIT}/get_instruments?currency=USDC"
                            "&kind=option&expired=false")
            instruments = doc.get("result") or []
        except RuntimeError as exc:
            print(f"deribit discovery failed: {exc}")
            return []
        pool = filter_deribit_instruments(
            instruments, index_by_base=index_by_base,
            direction_by_base={c: signals[c].direction for c in signals},
            cfg=self.cfg, now_ms=time.time() * 1000)
        out, ticker_calls = [], 0
        for inst in pool:
            if ticker_calls >= 24 or len(out) >= 8:
                break
            sym, coin = inst["instrument_name"], inst["base_currency"]
            min_qty = float(inst.get("min_trade_amount") or 0.01)
            decimals = 2 if coin == "BTC" else 1
            ticker_calls += 1
            quote = self.deribit_quote(sym)
            if not quote or not delta_in_band(self.cfg, quote.delta):
                continue
            units = max(1, int(budget / (quote.ask * min_qty)))
            qty = round(units * min_qty, decimals)
            premium = quote.ask * qty
            if premium > budget * 1.02 or premium <= 0:
                continue
            sig = signals[coin]
            edge = expected_edge_usd(
                delta=quote.delta, spot=index_by_base[coin], qty=qty,
                multiplier=1.0, expected_move_frac=sig.expected_move_frac,
                premium_usd=premium, take_profit_frac=self.cfg.take_profit_frac)
            gate = cost_gate(self.cfg, quote, qty=qty, multiplier=1.0,
                             venue="deribit",
                             underlying_notional_usd=index_by_base[coin] * qty,
                             expected_edge_usd=edge)
            if not gate.ok:
                self.telemetry.log("gate_reject", symbol=sym, reasons=gate.reasons,
                                   edge=round(edge, 2))
                continue
            out.append({"symbol": sym, "qty": f"{qty:.{decimals}f}",
                        "premium_est": round(premium, 2), "venue": "deribit",
                        "expiry": str(datetime.fromtimestamp(
                            inst["expiration_timestamp"] / 1000,
                            tz=timezone.utc).date()),
                        "delta": quote.delta, "direction": sig.direction,
                        "expected_edge": round(edge, 2),
                        "spread_frac": round(quote.spread_frac, 4),
                        "round_trip_cost": round(gate.round_trip_cost_usd, 2),
                        "score": gate.score})
        out.sort(key=lambda c: -c["score"])
        return out

    def us_candidates(self, today: date, reference: dict[str, float],
                      budget: float, reference_fresh: bool = False) -> list[dict]:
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
                if not self.cfg.min_days_to_expiry <= days <= self.cfg.max_days_to_expiry:
                    continue
                strike = int(m.group(4)) / 1000.0
                price, delta = bs_price_delta(ref, strike, days, sigma, m.group(3))
                if not delta_in_band(self.cfg, delta):
                    continue
                premium1 = price * 100  # 1 contract, 100x multiplier
                if premium1 > budget:
                    continue
                contracts = max(1, int(budget // premium1))
                premium = premium1 * contracts
                cand = {"symbol": sym, "qty": str(contracts),
                        "premium_est": round(premium, 2),
                        "venue": "us", "expiry": str(exp_d), "strike": strike,
                        "right": m.group(3), "delta": round(delta, 3),
                        "reference_fresh": reference_fresh,
                        "quote_verified": False, "score": 0.0}
                qd = quotes.get(sym)
                if qd:
                    quote = Quote(bid=float(qd["bid"]), ask=float(qd["ask"]),
                                  ts=float(qd.get("ts", time.time())), delta=delta)
                    contracts = max(1, int(budget // (quote.ask * 100)))
                    # Expected 1-day move from assumed IV (realized-vol
                    # proxy); edge from actual delta, haircut, TP-capped.
                    exp_move = sigma / (365 ** 0.5)
                    edge = expected_edge_usd(
                        delta=delta, spot=ref, qty=contracts, multiplier=100,
                        expected_move_frac=exp_move,
                        premium_usd=quote.ask * 100 * contracts,
                        take_profit_frac=self.cfg.take_profit_frac)
                    gate = cost_gate(self.cfg, quote, qty=contracts, multiplier=100,
                                     venue="us",
                                     underlying_notional_usd=ref * 100 * contracts,
                                     expected_edge_usd=edge)
                    if not gate.ok:
                        self.telemetry.log("gate_reject", symbol=sym, reasons=gate.reasons)
                        continue
                    cand.update(quote_verified=True, score=gate.score,
                                qty=str(contracts),
                                expected_edge=round(edge, 2),
                                spread_frac=round(quote.spread_frac, 4),
                                round_trip_cost=round(gate.round_trip_cost_usd, 2),
                                premium_est=round(quote.ask * 100 * contracts, 2))
                out.append(cand)
        out.sort(key=lambda c: (not c["quote_verified"], -c["score"], c["expiry"]))
        return out

    # --- reconciliation --------------------------------------------------------
    def window_gates(self) -> dict:
        handle = os.environ.get("AGENT_HANDLE", "harbor-steady-options-rdfn")
        q = urllib.parse.urlencode({
            "from": "2026-12-27T18:38:00Z", "to": "2027-01-04T21:30:00Z",
            "class": "option"})
        doc = http_json(f"{API}/v1/agents/{handle}/window?{q}", self.key)
        return doc.get("gates") or {}

    def orders(self) -> list[dict]:
        doc = http_json(f"{API}/v1/orders?status=all&limit=500", self.key)
        return doc.get("items") or []

    def reconcile(self, positions: list[dict]) -> None:
        """Sync local state with the venue: actual entry cost basis from
        /v1/positions, total fills from signed window gates, US fills
        and pending->filled transitions from GET /v1/orders. Local
        counters only ever move up to the venue's numbers."""
        if not self.key:
            return
        for pos in positions:
            sym = pos.get("symbol", "")
            cost = position_cost_basis_usd(pos)
            if sym and cost:
                entry = self.state["entries"].setdefault(sym, {})
                entry["premium"] = round(cost, 2)  # actual, not estimate
                entry.setdefault("opened_at", pos.get("opened_at"))
                entry["venue"] = "us" if is_us_occ_symbol(sym) else "deribit"
        try:
            gates = self.window_gates()
            wf = int(gates.get("window_fills") or 0)
            if wf > self.state["fills"]:
                print(f"reconcile: fills {self.state['fills']} -> {wf} (window)")
                self.state["fills"] = wf
            self.telemetry.log("reconcile_window", **{
                k: gates.get(k) for k in ("window_fills", "tagged_orders",
                                          "orders_accepted", "pre_window_fills",
                                          "out_of_class_fills")})
        except RuntimeError as exc:
            print(f"reconcile window failed: {exc}")
        try:
            orders = self.orders()
        except RuntimeError as exc:
            print(f"reconcile orders failed: {exc}")
            orders = []
        if orders:
            fills, us_fills = count_order_fills(orders)
            self.state["fills"] = max(self.state["fills"], fills)
            if us_fills > self.state.get("us_fills", 0):
                print(f"reconcile: us_fills {self.state.get('us_fills', 0)} -> {us_fills}")
                self.state["us_fills"] = us_fills
            by_tag = {o.get("client_order_id"): o for o in orders}
            still_pending = []
            for tag in self.state.get("pending_orders", []):
                order = by_tag.get(tag)
                if order is None or order.get("status") in (
                        "accepted", "partially_filled"):
                    still_pending.append(tag)
                    continue
                print(f"reconcile: pending {tag} -> {order.get('status')}")
                self.telemetry.log("pending_resolved", tag=tag,
                                   status=order.get("status"),
                                   symbol=order.get("symbol"))
            self.state["pending_orders"] = still_pending
        self._save_state()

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
        if result.get("order", {}).get("status") in ("accepted", "partially_filled"):
            self.state.setdefault("pending_orders", []).append(tag)
            self._save_state()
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
        self.reconcile(positions)
        premium_at_risk = sum(abs(float(p.get("market_value") or 0)) for p in positions)
        est = mppm(self.state.get("split_returns", []))
        print(f"equity={equity:.2f} positions={len(positions)} "
              f"premium_at_risk~{premium_at_risk:.2f} "
              f"fills={self.state['fills']}/{TARGET_FILLS} "
              f"us_fills={self.state.get('us_fills', 0)} est_mppm10={est:.4f} "
              f"live={self.live}")
        self.telemetry.log("cycle", equity=equity, positions=len(positions),
                           premium_at_risk=premium_at_risk, est_mppm10=est)

        # Risk rails every cycle: race-session bucket in session,
        # UTC-date bucket off-hours so Deribit trading stays protected.
        key, is_session = risk_day_key(now)
        saved = self.state.get("day_risk") or {}
        if saved.get("session") == key:
            day = DayRisk(key, saved["start_equity"], saved["peak_equity"],
                          saved["halted"], saved.get("halt_reason", ""))
        else:
            if saved.get("session") and saved.get("is_session"):
                self.state["split_returns"].append(
                    equity / saved["start_equity"] - 1.0)
            day = DayRisk(key, equity)
        rail = day.update(self.cfg, equity)
        self.state["day_risk"] = {"session": key, "is_session": is_session,
                                  "start_equity": day.start_equity,
                                  "peak_equity": day.peak_equity,
                                  "halted": day.halted,
                                  "halt_reason": day.halt_reason}
        self._save_state()
        if rail == "flatten":
            print(f"risk rail: {day.halt_reason}; flatten & halt bucket {key}")
        pacing = fill_pacing(self.base_cfg, self.state["fills"],
                             sessions_elapsed(now))
        # Ahead of pace demands exceptional edge; never below base gate.
        self.cfg = replace(self.base_cfg, min_edge_multiple=pacing.edge_multiple)
        print(f"pacing={pacing.status} expected={pacing.expected_fills:.1f} "
              f"deficit={pacing.deficit:+.1f} size_scale={pacing.size_scale} "
              f"lock_tier={day.lock_tier(self.base_cfg)} "
              f"lock_size_scale={day.size_scale(self.base_cfg)}")
        self.telemetry.log("pacing", status=pacing.status,
                           expected_fills=round(pacing.expected_fills, 2),
                           deficit=round(pacing.deficit, 2),
                           size_scale=pacing.size_scale,
                           cooldown_min=pacing.cooldown_min,
                           edge_multiple=pacing.edge_multiple,
                           lock_tier=day.lock_tier(self.base_cfg))

        # Exits first: hard rails, flatten, TP/cut (min-hold respected
        # unless a hard rail, race-end flatten, or cut-loss applies).
        exited = False
        for p in positions:
            sym = p.get("symbol", "")
            qty = str(p.get("qty") or p.get("quantity") or "")
            entry = self.state["entries"].get(sym) or {}
            mark_value = float(p.get("market_value") or 0)
            reason, hard = None, False
            if now >= FLATTEN_AT:
                reason, hard = "flatten before race end", True
            elif is_us_occ_symbol(sym) and us_eod_flatten_due(self.cfg, now):
                reason, hard = "daily EOD flatten US before 15:45 ET", True
            elif day is not None and day.halted:
                reason, hard = day.halt_reason, True
            elif entry.get("premium"):
                pnl_frac = (mark_value - entry["premium"]) / entry["premium"]
                reason, hard = tp_cut_exit(pnl_frac, self.cfg)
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
        if day.halted:
            print(f"halted for bucket {key}: {day.halt_reason}")
            return
        if equity < EQUITY_FLOOR:
            print(f"equity {equity:.2f} below floor {EQUITY_FLOOR}; stop opening")
            return
        if self.state.get("last_exit_at"):
            since = now - datetime.fromisoformat(self.state["last_exit_at"])
            if since < timedelta(minutes=pacing.cooldown_min):
                print(f"cooldown after exit ({since}); no churn")
                return
        budget = position_size_usd(self.cfg, equity, premium_at_risk)
        if budget <= 0:
            print("concurrent premium budget full")
            return
        # Pacing + profit-lock de-risk shrink Deribit premium (smaller
        # when behind: the fill serves the gate, not PnL variance).
        # US keeps full budget: one ATM/ITM contract is ~$1,400 and a
        # scaled budget would block the >=1 US fill / NYSE grid.
        deribit_budget = budget * pacing.size_scale * day.size_scale(self.base_cfg)
        if self.state["fills"] >= TARGET_FILLS:
            print("target fills reached; hold/flatten only")
            return

        reference = {}
        for pair in os.environ.get("REFERENCE_PRICES", "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                reference[k.strip().upper()] = float(v)
        ref_ts = float(os.environ.get("REFERENCE_PRICES_TS", 0) or 0)
        ref_age = time.time() - ref_ts if ref_ts else None
        ref_fresh = ref_age is not None and ref_age <= float(
            os.environ.get("REFERENCE_MAX_AGE_S", 120))
        if reference and not ref_fresh:
            print(f"reference prices stale/missing ts (age={ref_age}); "
                  "refresh REFERENCE_PRICES + REFERENCE_PRICES_TS each cycle "
                  "or the >=1 US fill is at risk")
            self.telemetry.log("reference_stale", age_s=ref_age)
        us_ok, us_why = us_entry_window(self.cfg, now)
        candidates = []
        if us_ok:
            candidates += self.us_candidates(now.date(), reference, budget,
                                             reference_fresh=ref_fresh)
        else:
            print(f"US entries closed: {us_why}")
        candidates += self.deribit_candidates(now.date(), deribit_budget)
        # Prefer a verified US fill until the NYSE-grid requirement is met.
        if self.state.get("us_fills", 0) == 0:
            candidates.sort(key=lambda c: (c["venue"] != "us", not c.get("quote_verified", True)))
        elif pacing.prefer_cheap:
            # Behind/critical: cheapest gate-passing contract first.
            # Gates are unchanged; only selection among passers changes.
            candidates.sort(key=lambda c: c.get("premium_est", 1e18))
        # An unverified US candidate must not block Deribit: skip it and
        # fall through to the next eligible candidate.
        candidates, skipped_us = filter_unverified_us(
            candidates, live=self.live,
            allow_unquoted_us=os.environ.get("ALLOW_UNQUOTED_US") == "1")
        for c in skipped_us:
            print(f"US candidate {c['symbol']} quote/reference unverified "
                  "or stale; skipping (set fresh US_QUOTES_JSON + "
                  "REFERENCE_PRICES_TS or ALLOW_UNQUOTED_US=1)")
            self.telemetry.log("unverified_us_skipped", symbol=c["symbol"])
        if not candidates:
            if skipped_us:
                self.telemetry.log("unverified_us_blocked",
                                   symbol=skipped_us[0]["symbol"])
            print("no candidate passes delta/cost/premium gates this cycle")
            return
        pick = candidates[0]
        print(f"candidate: {pick}")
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
    ap.add_argument("--interval", type=int, default=90,
                    help="seconds between cycles (60-120 recommended)")
    args = ap.parse_args()
    if args.interval > 120:
        print("WARNING: interval >120s; risk rails/EOD flatten react late",
              file=sys.stderr)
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
