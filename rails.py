"""Pure risk/cost/timing rails for Harbor Steady Options (stdlib only).

Everything here is side-effect free except TagCounter/Telemetry, so the
rails are unit-testable without network or credentials.

Sizing note: the upgrade brief suggested 3-8% of equity per trade
($3,000-$8,000 on $100k). That conflicts with MPPM(gamma=10): one -40%
cut on a $5,000 premium is -$2,000 = -2% equity in a single split,
which alone breaches a -1..-1.5% daily hard stop and is heavily
punished by gamma=10. Defaults therefore stay conservative
($150/trade, $500 concurrent); both are configurable via environment
in bot.py, with a loud warning above the conservative caps.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
# The five NYSE sessions in the race window.
NYSE_SESSIONS = [date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
                 date(2026, 12, 31), date(2027, 1, 4)]


@dataclass(frozen=True)
class Config:
    max_spread_frac: float = 0.05        # hard reject above this
    preferred_spread_frac: float = 0.03  # scoring preference at/below this
    max_quote_age_s: float = 60.0
    min_edge_multiple: float = 2.5       # edge >= 2.5x round-trip cost
    max_fee_frac_of_premium: float = 0.02
    min_abs_delta: float = 0.55
    max_abs_delta: float = 0.80
    min_days_to_expiry: int = 7          # no 0DTE / theta cliff
    per_trade_cap_usd: float = 150.0     # conservative default, see docstring
    max_concurrent_usd: float = 500.0
    daily_hard_stop_frac: float = -0.01  # -1% equity -> flatten & halt
    profit_lock_trigger_frac: float = 0.02   # intraday +2% arms the lock
    profit_lock_floor_frac: float = 0.01     # give back to +1% -> flatten
    open_avoid_min: int = 15             # skip first 15 min of NYSE open
    close_avoid_min: int = 30            # no new US entries in last 30 min
    min_hold_min: int = 30
    cooldown_min: int = 60
    take_profit_frac: float = 0.40
    cut_loss_frac: float = -0.40


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    ts: float  # epoch seconds
    delta: float | None = None

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread_frac(self) -> float:
        return (self.ask - self.bid) / self.mid if self.mid > 0 else math.inf


@dataclass(frozen=True)
class GateResult:
    ok: bool
    reasons: tuple[str, ...] = ()
    round_trip_cost_usd: float = 0.0
    score: float = 0.0  # higher is better (tight spread, in-band delta)


def estimate_fee_usd(venue: str, qty: float, underlying_notional_usd: float,
                     premium_usd: float) -> float:
    """One-way fee estimate. US: $1.00/contract minimum dominates cheap
    premiums. Deribit: 0.03% of underlying notional, capped at 12.5% of
    premium (venue rule of thumb)."""
    if venue == "us":
        return max(1.00, 0.0) * max(qty, 1.0)
    if venue == "deribit":
        return min(0.0003 * underlying_notional_usd, 0.125 * premium_usd)
    return 0.0


def cost_gate(cfg: Config, quote: Quote, *, qty: float, multiplier: float,
              venue: str, underlying_notional_usd: float,
              expected_edge_usd: float, now: float | None = None) -> GateResult:
    """Reject wide/stale quotes, fee-dominated cheap premiums, and any
    trade whose expected edge is < 2.5x round-trip spread + fees."""
    now = time.time() if now is None else now
    reasons: list[str] = []
    if quote.bid <= 0 or quote.ask <= 0 or quote.ask < quote.bid:
        reasons.append("invalid quote")
    if now - quote.ts > cfg.max_quote_age_s:
        reasons.append(f"stale quote {now - quote.ts:.0f}s")
    if quote.spread_frac > cfg.max_spread_frac:
        reasons.append(f"spread {quote.spread_frac:.1%} > {cfg.max_spread_frac:.0%}")
    premium = quote.ask * qty * multiplier
    fee_one_way = estimate_fee_usd(venue, qty, underlying_notional_usd, premium)
    if premium > 0 and fee_one_way / premium > cfg.max_fee_frac_of_premium:
        reasons.append(f"fee {fee_one_way / premium:.1%} of premium dominates")
    spread_cost = (quote.ask - quote.bid) * qty * multiplier  # full round trip
    round_trip = spread_cost + 2 * fee_one_way
    if expected_edge_usd < cfg.min_edge_multiple * round_trip:
        reasons.append(
            f"edge ${expected_edge_usd:.2f} < {cfg.min_edge_multiple}x "
            f"round-trip ${round_trip:.2f}")
    score = 0.0
    if quote.spread_frac <= cfg.preferred_spread_frac:
        score += 2.0
    elif quote.spread_frac <= cfg.max_spread_frac:
        score += 1.0
    if quote.delta is not None and cfg.min_abs_delta <= abs(quote.delta) <= cfg.max_abs_delta:
        score += 2.0
    return GateResult(ok=not reasons, reasons=tuple(reasons),
                      round_trip_cost_usd=round_trip, score=score)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price_delta(spot: float, strike: float, days: float, sigma: float,
                   right: str, rate: float = 0.04) -> tuple[float, float]:
    """Black-Scholes price (per share) and delta; used to bound US
    premium/delta when the venue serves no quotes."""
    t = max(days, 0.5) / 365.0
    d1 = (math.log(spot / strike) + (rate + sigma ** 2 / 2) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    if right.upper() == "C":
        price = spot * _norm_cdf(d1) - strike * math.exp(-rate * t) * _norm_cdf(d2)
        return price, _norm_cdf(d1)
    price = strike * math.exp(-rate * t) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)
    return price, _norm_cdf(d1) - 1.0


def delta_in_band(cfg: Config, delta: float | None) -> bool:
    return delta is not None and cfg.min_abs_delta <= abs(delta) <= cfg.max_abs_delta


def position_size_usd(cfg: Config, equity: float, concurrent_usd: float) -> float:
    """Premium budget for the next trade: per-trade cap, limited by the
    concurrent-exposure cap. Never negative."""
    return max(0.0, min(cfg.per_trade_cap_usd, cfg.max_concurrent_usd - concurrent_usd))


@dataclass
class DayRisk:
    """Per-session risk state. Splits are NYSE sessions (the scoring grid),
    not UTC days."""
    session: date
    start_equity: float
    peak_equity: float = field(default=0.0)
    halted: bool = False
    halt_reason: str = ""

    def __post_init__(self) -> None:
        if not self.peak_equity:
            self.peak_equity = self.start_equity

    def update(self, cfg: Config, equity: float) -> str | None:
        """Return 'flatten' when a hard rail trips, else None."""
        self.peak_equity = max(self.peak_equity, equity)
        if self.halted:
            return "flatten"
        pnl_frac = equity / self.start_equity - 1.0
        if pnl_frac <= cfg.daily_hard_stop_frac:
            self.halted, self.halt_reason = True, f"daily hard stop {pnl_frac:.2%}"
            return "flatten"
        peak_frac = self.peak_equity / self.start_equity - 1.0
        if peak_frac >= cfg.profit_lock_trigger_frac and pnl_frac <= cfg.profit_lock_floor_frac + 1e-9:
            self.halted = True
            self.halt_reason = f"profit lock: peak {peak_frac:.2%} -> {pnl_frac:.2%}"
            return "flatten"
        return None


def session_bounds(day: date) -> tuple[datetime, datetime]:
    """NYSE regular session 09:30-16:00 ET (Dec 31 / Jan 4 are full days
    for this race window per brief: 5 sessions)."""
    return (datetime.combine(day, dtime(9, 30), NY),
            datetime.combine(day, dtime(16, 0), NY))


def us_entry_window(cfg: Config, now: datetime) -> tuple[bool, str]:
    """New US entries only inside a race session, outside the first
    15 min (open auction noise) and last 30 min (overnight gap)."""
    now_ny = now.astimezone(NY)
    if now_ny.date() not in NYSE_SESSIONS:
        return False, "not a race NYSE session"
    open_, close = session_bounds(now_ny.date())
    if now_ny < open_:
        return False, "before NYSE open"
    if now_ny < open_ + timedelta(minutes=cfg.open_avoid_min):
        return False, "first minutes of NYSE open"
    if now_ny > close - timedelta(minutes=cfg.close_avoid_min):
        return False, "too close to close / overnight gap"
    return True, "ok"


def current_session(now: datetime) -> date | None:
    d = now.astimezone(NY).date()
    return d if d in NYSE_SESSIONS else None


def mppm(returns: list[float], gamma: float = 10.0, periods: int = 252) -> float:
    """Annualized Manipulation-Proof Performance Measure estimate from
    per-split simple returns. Empty/flat history scores 0."""
    if not returns:
        return 0.0
    vals = [(1.0 + r) ** (1.0 - gamma) for r in returns if r > -1.0]
    if not vals:
        return -1.0
    return (sum(vals) / len(vals)) ** (periods / (1.0 - gamma)) - 1.0


class TagCounter:
    """Persistent monotonic mf1.<commit8>.<n> counter.

    The counter is fsynced to disk (atomic rename) BEFORE the tag is
    handed out, so a crash/restart can never reuse a tag. Dry-run
    peeks without consuming."""

    def __init__(self, path: Path, commit8: str) -> None:
        self.path, self.commit8 = Path(path), commit8
        self._n = 0
        if self.path.exists():
            try:
                self._n = int(json.loads(self.path.read_text()).get("counter", 0))
            except (ValueError, TypeError, AttributeError):
                raise RuntimeError(f"corrupt tag state {self.path}; refusing to reuse tags")

    @property
    def value(self) -> int:
        return self._n

    def peek(self) -> str:
        return f"mf1.{self.commit8}.{self._n + 1}"

    def next(self) -> str:
        self._n += 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump({"counter": self._n, "commit8": self.commit8}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            self._n -= 1
            raise
        return f"mf1.{self.commit8}.{self._n}"


class Telemetry:
    """Append-only JSONL logger: spread/slippage/fees/PnL per event."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def log(self, event: str, **fields) -> None:
        rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
