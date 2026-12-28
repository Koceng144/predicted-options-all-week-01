"""Unit tests for rails.py — run: python3 -m unittest test_rails -v"""
import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from bot import filter_unverified_us, tp_cut_exit
from rails import (Config, DayRisk, Quote, TagCounter, bs_price_delta,
                   cost_gate, count_order_fills, delta_in_band,
                   estimate_fee_usd, expected_edge_usd, fill_pacing,
                   filter_deribit_instruments, is_us_occ_symbol, mppm,
                   position_cost_basis_usd, position_size_usd,
                   profit_lock_floor, risk_day_key, sessions_elapsed,
                   trend_signal, us_entry_window, us_eod_flatten_due)

CFG = Config()
NOW = 1_800_000_000.0


def q(bid, ask, age=0, delta=0.65):
    return Quote(bid=bid, ask=ask, ts=NOW - age, delta=delta)


class CostGate(unittest.TestCase):
    def gate(self, quote, edge=500.0, venue="us", qty=1, mult=100, notional=60_000):
        return cost_gate(CFG, quote, qty=qty, multiplier=mult, venue=venue,
                         underlying_notional_usd=notional,
                         expected_edge_usd=edge, now=NOW)

    def test_tight_quote_passes(self):
        # $5.00/$5.10, spread 2%, premium $510, fee $1 = 0.2%
        self.assertTrue(self.gate(q(5.00, 5.10)).ok)

    def test_wide_spread_rejected(self):
        r = self.gate(q(4.50, 5.50))  # 20% spread
        self.assertFalse(r.ok)
        self.assertTrue(any("spread" in x for x in r.reasons))

    def test_spread_boundary(self):
        # mid 10.00, spread 0.50 = exactly 5% -> allowed; 0.52 -> rejected
        self.assertTrue(self.gate(q(9.75, 10.25)).ok)
        self.assertFalse(self.gate(q(9.74, 10.26)).ok)

    def test_stale_quote_rejected(self):
        r = self.gate(q(5.00, 5.10, age=CFG.max_quote_age_s + 1))
        self.assertFalse(r.ok)
        self.assertTrue(any("stale" in x for x in r.reasons))

    def test_cheap_premium_fee_dominates(self):
        # $0.05 ask x100 = $5 premium, $1 min fee = 20% of premium
        r = self.gate(q(0.049, 0.051))
        self.assertFalse(r.ok)
        self.assertTrue(any("fee" in x for x in r.reasons))

    def test_edge_must_be_2p5x_round_trip(self):
        quote = q(5.00, 5.10)  # spread cost $10 + fees $2 = $12 round trip
        self.assertFalse(self.gate(quote, edge=29.0).ok)   # < 2.5*12=30
        self.assertTrue(self.gate(quote, edge=30.0).ok)

    def test_deribit_fee_capped(self):
        # 0.03% of $90k = $27, capped at 12.5% of $124 premium = $15.50
        self.assertAlmostEqual(estimate_fee_usd("deribit", 0.01, 90_000, 124), 15.50)
        self.assertEqual(estimate_fee_usd("us", 1, 60_000, 500), 1.00)

    def test_preferred_spread_scores_higher(self):
        tight = self.gate(q(5.00, 5.10))
        wide = self.gate(q(4.90, 5.10))  # 4% spread, still allowed
        self.assertTrue(wide.ok)
        self.assertGreater(tight.score, wide.score)


class DeltaAndPricing(unittest.TestCase):
    def test_atm_delta_in_band(self):
        price, delta = bs_price_delta(600, 600, 14, 0.18, "C")
        self.assertTrue(0.45 < delta < 0.65)
        self.assertGreater(price, 0)

    def test_deep_otm_delta_out_of_band(self):
        _, delta = bs_price_delta(600, 660, 14, 0.18, "C")
        self.assertFalse(delta_in_band(CFG, delta))

    def test_itm_put_delta_negative_in_band(self):
        _, delta = bs_price_delta(600, 615, 14, 0.18, "P")
        self.assertTrue(delta_in_band(CFG, delta))

    def test_spy_atm_premium_fits_new_cap_not_old(self):
        # Old $150 cap could not buy 1 SPY ATM contract (US-fill blocker);
        # new $1,500 cap can.
        price, _ = bs_price_delta(600, 600, 14, 0.18, "C")
        self.assertGreater(price * 100, 150.0)
        self.assertLessEqual(price * 100, CFG.per_trade_cap_usd)


class RiskRails(unittest.TestCase):
    def test_sizing_caps(self):
        self.assertEqual(CFG.per_trade_cap_usd, 1500.0)
        self.assertEqual(CFG.max_concurrent_usd, 4000.0)
        self.assertEqual(CFG.take_profit_frac, 0.30)
        self.assertEqual(CFG.cut_loss_frac, -0.20)
        # One cut at full size = -0.3% equity, inside -1% daily stop.
        self.assertAlmostEqual(
            CFG.per_trade_cap_usd * abs(CFG.cut_loss_frac) / 100_000, 0.003)
        self.assertEqual(position_size_usd(CFG, 100_000, 0), 1500.0)
        self.assertEqual(position_size_usd(CFG, 100_000, 3500), 500.0)
        self.assertEqual(position_size_usd(CFG, 100_000, 4500), 0.0)

    def test_daily_hard_stop_flattens_and_halts(self):
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertIsNone(day.update(CFG, 99_500))       # -0.5% ok
        self.assertEqual(day.update(CFG, 99_000), "flatten")  # -1.0% trips
        self.assertTrue(day.halted)
        self.assertEqual(day.update(CFG, 100_500), "flatten")  # stays halted

    def test_profit_lock(self):
        # Tiered: peak +2.5% -> tier 4 floor +1.8% (old flat lock was
        # +2% trigger / +1% floor, giving back half a big green day).
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertIsNone(day.update(CFG, 102_500))
        self.assertIsNone(day.update(CFG, 101_900))  # above +1.8% floor
        self.assertEqual(day.update(CFG, 101_800), "flatten")

    def test_no_lock_below_first_tier(self):
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertIsNone(day.update(CFG, 100_300))  # +0.3% < +0.4% tier 1
        self.assertIsNone(day.update(CFG, 100_100))  # never armed


class Timing(unittest.TestCase):
    def test_open_avoid(self):
        # Mon Dec 28 2026 09:35 ET = 14:35 UTC
        ok, why = us_entry_window(CFG, datetime(2026, 12, 28, 14, 35, tzinfo=timezone.utc))
        self.assertFalse(ok)

    def test_mid_session_ok(self):
        ok, _ = us_entry_window(CFG, datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc))
        self.assertTrue(ok)

    def test_close_avoid_and_non_session(self):
        ok, _ = us_entry_window(CFG, datetime(2026, 12, 28, 20, 45, tzinfo=timezone.utc))
        self.assertFalse(ok)  # 15:45 ET
        ok, _ = us_entry_window(CFG, datetime(2027, 1, 2, 16, 0, tzinfo=timezone.utc))
        self.assertFalse(ok)  # Saturday, not a session


class TagPersistence(unittest.TestCase):
    def test_monotonic_across_restarts(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tags.json"
            t = TagCounter(p, "caabd792")
            self.assertEqual(t.peek(), "mf1.caabd792.1")
            self.assertEqual(t.value, 0)  # peek does not consume
            self.assertEqual(t.next(), "mf1.caabd792.1")
            self.assertEqual(t.next(), "mf1.caabd792.2")
            t2 = TagCounter(p, "caabd792")  # simulated restart
            self.assertEqual(t2.next(), "mf1.caabd792.3")

    def test_corrupt_state_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tags.json"
            p.write_text("not json")
            with self.assertRaises(RuntimeError):
                TagCounter(p, "caabd792")


class Mppm(unittest.TestCase):
    def test_flat_is_zero(self):
        self.assertEqual(mppm([]), 0.0)
        self.assertAlmostEqual(mppm([0.0, 0.0]), 0.0)

    def test_steady_beats_volatile_same_mean(self):
        steady = mppm([0.002] * 5)
        volatile = mppm([0.02, -0.016, 0.02, -0.016, 0.002])
        self.assertGreater(steady, volatile)

    def test_loss_is_negative(self):
        self.assertLess(mppm([-0.01] * 5), 0)

    def test_log_return_formula_exact(self):
        import math
        rets = [0.01, -0.005, 0.002, 0.0, 0.003]
        vals = [(1 + r) ** (1 - 10) for r in rets]
        expected = (252 / (1 - 10)) * math.log(sum(vals) / len(vals))
        self.assertAlmostEqual(mppm(rets), expected)
        # Log form, not the old (mean)**(252/(1-gamma)) - 1 form.
        old = (sum(vals) / len(vals)) ** (252 / (1 - 10)) - 1
        self.assertNotAlmostEqual(mppm(rets), old, places=3)


class SignalAndEdge(unittest.TestCase):
    def test_bullish_bearish_chop(self):
        up = [100 * (1.002 ** i) for i in range(60)]
        down = [100 * (0.998 ** i) for i in range(60)]
        flat = [100.0] * 60
        self.assertEqual(trend_signal(up).direction, "bullish")
        self.assertEqual(trend_signal(down).direction, "bearish")
        self.assertEqual(trend_signal(flat).direction, "chop")
        self.assertEqual(trend_signal(up[:10]).direction, "chop")

    def test_expected_move_from_realized_vol(self):
        noisy = [100 * (1.01 if i % 2 else 0.99) for i in range(60)]
        sig = trend_signal(noisy)
        self.assertGreater(sig.realized_vol_per_bar, 0.005)
        self.assertGreater(sig.expected_move_frac, sig.realized_vol_per_bar)

    def test_edge_real_cost_calculation(self):
        base = dict(spot=50_000, qty=0.5, multiplier=1.0,
                    premium_usd=1500, take_profit_frac=0.30)
        e = expected_edge_usd(delta=0.65, expected_move_frac=0.02, **base)
        # delta value .65*.02*50000*.5=325, TP cap 450, haircut .35
        self.assertAlmostEqual(e, 325 * 0.35)
        # Scales with delta and move; zero move / no delta = zero edge.
        self.assertLess(expected_edge_usd(delta=0.3, expected_move_frac=0.02, **base), e)
        self.assertEqual(expected_edge_usd(delta=0.65, expected_move_frac=0.0, **base), 0.0)
        self.assertEqual(expected_edge_usd(delta=None, expected_move_frac=0.02, **base), 0.0)
        # Capped at TP target x haircut, never the old hardcoded formula.
        big = expected_edge_usd(delta=0.8, expected_move_frac=0.20, **base)
        self.assertAlmostEqual(big, 0.30 * 1500 * 0.35)


class DiscoveryFilter(unittest.TestCase):
    def inst(self, name, base, right, dte_days, strike, quote="USDC", active=True):
        return {"instrument_name": name, "base_currency": base,
                "quote_currency": quote, "option_type": right,
                "strike": strike, "is_active": active,
                "expiration_timestamp": NOW * 1000 + dte_days * 86_400_000}

    def test_filters_direction_dte_and_quote(self):
        pool = [
            self.inst("BTC_USDC-14D-50000-C", "BTC", "call", 14, 50_000),
            self.inst("BTC_USDC-14D-50000-P", "BTC", "put", 14, 50_000),
            self.inst("BTC_USDC-3D-50000-C", "BTC", "call", 3, 50_000),
            self.inst("BTC_USDC-60D-50000-C", "BTC", "call", 60, 50_000),
            self.inst("BTC-14D-50000-C", "BTC", "call", 14, 50_000, quote="BTC"),
            self.inst("ETH_USDC-14D-1600-P", "ETH", "put", 14, 1600),
            self.inst("ETH_USDC-14D-1600-C", "ETH", "call", 14, 1600),
            self.inst("SOL_USDC-14D-100-C", "SOL", "call", 14, 100),
        ]
        out = filter_deribit_instruments(
            pool, index_by_base={"BTC": 50_000, "ETH": 1600},
            direction_by_base={"BTC": "bullish", "ETH": "bearish"},
            cfg=CFG, now_ms=NOW * 1000)
        self.assertEqual([i["instrument_name"] for i in out],
                         ["BTC_USDC-14D-50000-C", "ETH_USDC-14D-1600-P"])
        chop = filter_deribit_instruments(
            pool, index_by_base={"BTC": 50_000, "ETH": 1600},
            direction_by_base={"BTC": "chop", "ETH": "chop"},
            cfg=CFG, now_ms=NOW * 1000)
        self.assertEqual(chop, [])


class EodAndOffHours(unittest.TestCase):
    def test_daily_us_eod_flatten(self):
        # Mon Dec 28: 15:44 ET no, 15:45 ET yes, 16:00 ET market closed.
        self.assertFalse(us_eod_flatten_due(
            CFG, datetime(2026, 12, 28, 20, 44, tzinfo=timezone.utc)))
        self.assertTrue(us_eod_flatten_due(
            CFG, datetime(2026, 12, 28, 20, 45, tzinfo=timezone.utc)))
        self.assertFalse(us_eod_flatten_due(
            CFG, datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc)))
        # Thu Dec 31 same rule (no carry over holiday gap); Sat Jan 2 no.
        self.assertTrue(us_eod_flatten_due(
            CFG, datetime(2026, 12, 31, 20, 50, tzinfo=timezone.utc)))
        self.assertFalse(us_eod_flatten_due(
            CFG, datetime(2027, 1, 2, 20, 50, tzinfo=timezone.utc)))

    def test_off_hours_day_risk_utc_fallback(self):
        key, is_session = risk_day_key(datetime(2027, 1, 2, 3, 0, tzinfo=timezone.utc))
        self.assertEqual((key, is_session), ("utc:2027-01-02", False))
        key, is_session = risk_day_key(datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc))
        self.assertEqual((key, is_session), ("2026-12-28", True))
        day = DayRisk("utc:2027-01-02", 100_000)
        self.assertEqual(day.update(CFG, 98_900), "flatten")  # rails run off-hours
        self.assertTrue(day.halted)


class Reconciliation(unittest.TestCase):
    def test_count_order_fills(self):
        orders = [
            {"asset_class": "option", "status": "filled", "filled_qty": "1",
             "symbol": "SPY270115C00600000", "client_order_id": "mf1.abcd1234.1"},
            {"asset_class": "option", "status": "partially_filled",
             "filled_qty": "0.5", "symbol": "BTC_USDC-29JAN27-60000-C",
             "client_order_id": "mf1.abcd1234.2"},
            {"asset_class": "option", "status": "accepted", "filled_qty": "0",
             "symbol": "SPY270115C00600000", "client_order_id": "mf1.abcd1234.3"},
            {"asset_class": "option", "status": "filled", "filled_qty": "1",
             "symbol": "SPY270115C00600000", "client_order_id": "mf1:bindnonce"},
            {"asset_class": "crypto", "status": "filled", "filled_qty": "1",
             "symbol": "BTC-USD", "client_order_id": "mf1.abcd1234.4"},
        ]
        self.assertEqual(count_order_fills(orders), (2, 1))
        self.assertTrue(is_us_occ_symbol("SPY270115C00600000"))
        self.assertFalse(is_us_occ_symbol("BTC_USDC-29JAN27-60000-C"))

    def test_position_cost_basis(self):
        self.assertEqual(position_cost_basis_usd(
            {"symbol": "SPY270115C00600000", "cost_basis": "1234.5",
             "avg_cost": "12.0", "qty": "1"}), 1234.5)
        self.assertEqual(position_cost_basis_usd(
            {"symbol": "SPY270115C00600000", "avg_cost": "12.0", "qty": "1"}),
            1200.0)  # x100 multiplier
        self.assertEqual(position_cost_basis_usd(
            {"symbol": "BTC_USDC-29JAN27-60000-C", "avg_cost": "500",
             "qty": "0.5"}), 250.0)
        self.assertIsNone(position_cost_basis_usd({"symbol": "X"}))


class UnverifiedUsFilter(unittest.TestCase):
    US_UNVERIFIED = {"venue": "us", "symbol": "SPY270115C00600000",
                     "quote_verified": False, "reference_fresh": False}
    US_STALE_REF = {"venue": "us", "symbol": "QQQ270115C00500000",
                    "quote_verified": True, "reference_fresh": False}
    US_VERIFIED = {"venue": "us", "symbol": "SPY270115C00600000",
                   "quote_verified": True, "reference_fresh": True}
    DERIBIT = {"venue": "deribit", "symbol": "BTC_USDC-29JAN27-60000-C"}

    def test_unverified_us_does_not_block_deribit_live(self):
        # Sorted order when us_fills == 0: unverified US first, Deribit
        # behind it. Live without ALLOW_UNQUOTED_US the Deribit trade
        # must still be eligible.
        eligible, skipped = filter_unverified_us(
            [self.US_UNVERIFIED, self.DERIBIT],
            live=True, allow_unquoted_us=False)
        self.assertEqual(eligible, [self.DERIBIT])
        self.assertEqual(skipped, [self.US_UNVERIFIED])

    def test_stale_reference_also_skipped(self):
        eligible, skipped = filter_unverified_us(
            [self.US_STALE_REF, self.DERIBIT],
            live=True, allow_unquoted_us=False)
        self.assertEqual(eligible, [self.DERIBIT])
        self.assertEqual(skipped, [self.US_STALE_REF])

    def test_verified_us_kept_live(self):
        eligible, skipped = filter_unverified_us(
            [self.US_VERIFIED, self.DERIBIT],
            live=True, allow_unquoted_us=False)
        self.assertEqual(eligible, [self.US_VERIFIED, self.DERIBIT])
        self.assertEqual(skipped, [])

    def test_allow_unquoted_keeps_unverified_us(self):
        eligible, skipped = filter_unverified_us(
            [self.US_UNVERIFIED, self.DERIBIT],
            live=True, allow_unquoted_us=True)
        self.assertEqual(eligible, [self.US_UNVERIFIED, self.DERIBIT])
        self.assertEqual(skipped, [])

    def test_dry_run_keeps_everything_for_preview(self):
        eligible, skipped = filter_unverified_us(
            [self.US_UNVERIFIED, self.DERIBIT],
            live=False, allow_unquoted_us=False)
        self.assertEqual(eligible, [self.US_UNVERIFIED, self.DERIBIT])
        self.assertEqual(skipped, [])

    def test_only_unverified_us_leaves_nothing_eligible(self):
        eligible, skipped = filter_unverified_us(
            [self.US_UNVERIFIED], live=True, allow_unquoted_us=False)
        self.assertEqual(eligible, [])
        self.assertEqual(skipped, [self.US_UNVERIFIED])


class CutLossBypassesMinHold(unittest.TestCase):
    def test_cut_loss_is_hard(self):
        reason, hard = tp_cut_exit(CFG.cut_loss_frac, CFG)  # exactly -20%
        self.assertIn("cut loss", reason)
        self.assertTrue(hard)  # bypasses min_hold_min in the exit loop
        reason, hard = tp_cut_exit(-0.45, CFG)
        self.assertIn("cut loss", reason)
        self.assertTrue(hard)

    def test_take_profit_stays_soft(self):
        reason, hard = tp_cut_exit(CFG.take_profit_frac, CFG)  # exactly +30%
        self.assertIn("take profit", reason)
        self.assertFalse(hard)  # min-hold still applies
        reason, hard = tp_cut_exit(0.80, CFG)
        self.assertIn("take profit", reason)
        self.assertFalse(hard)

    def test_between_thresholds_no_exit(self):
        self.assertEqual(tp_cut_exit(0.0, CFG), (None, False))
        self.assertEqual(tp_cut_exit(-0.19, CFG), (None, False))
        self.assertEqual(tp_cut_exit(0.29, CFG), (None, False))


if __name__ == "__main__":
    unittest.main()


class TieredProfitLock(unittest.TestCase):
    def test_tier_floors(self):
        self.assertEqual(profit_lock_floor(CFG, 0.003), (0, None))
        self.assertEqual(profit_lock_floor(CFG, 0.004), (1, 0.002))
        self.assertEqual(profit_lock_floor(CFG, 0.008), (2, 0.005))
        self.assertEqual(profit_lock_floor(CFG, 0.015), (3, 0.010))
        self.assertEqual(profit_lock_floor(CFG, 0.025), (4, 0.018))
        self.assertEqual(profit_lock_floor(CFG, 0.09), (4, 0.018))

    def test_floor_monotonic_and_locks_at_least_half_early(self):
        floors = [profit_lock_floor(CFG, p / 1000)[1] or 0 for p in range(0, 40)]
        self.assertEqual(floors, sorted(floors))
        # Tier 1 locks half the peak (reference design locked a quarter).
        tier, floor = profit_lock_floor(CFG, 0.004)
        self.assertGreaterEqual(floor, 0.004 / 2)

    def test_first_tier_flattens_on_giveback_to_floor(self):
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertIsNone(day.update(CFG, 100_450))   # +0.45% arms tier 1
        self.assertIsNone(day.update(CFG, 100_250))   # above +0.20% floor
        self.assertEqual(day.update(CFG, 100_200), "flatten")
        self.assertIn("tier 1", day.halt_reason)

    def test_green_day_never_surrendered_to_red(self):
        for peak in (100_400, 100_800, 101_500, 102_500):
            day = DayRisk(date(2026, 12, 28), 100_000)
            day.update(CFG, peak)
            self.assertEqual(day.update(CFG, 100_000), "flatten")

    def test_lock_tier_derisks_size(self):
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertEqual(day.size_scale(CFG), 1.0)
        day.update(CFG, 100_500)
        self.assertEqual((day.lock_tier(CFG), day.size_scale(CFG)), (1, 0.75))
        day.update(CFG, 101_000)
        self.assertEqual((day.lock_tier(CFG), day.size_scale(CFG)), (2, 0.5))
        day.update(CFG, 102_000)
        self.assertEqual((day.lock_tier(CFG), day.size_scale(CFG)), (3, 0.35))


class FillPacing(unittest.TestCase):
    def test_on_pace_normal_size(self):
        p = fill_pacing(CFG, fills=3, elapsed_sessions=1.0)  # expected 2.8
        self.assertEqual(p.status, "on_pace")
        self.assertEqual((p.size_scale, p.cooldown_min), (1.0, 60))

    def test_behind_trades_smaller_not_worse(self):
        p = fill_pacing(CFG, fills=2, elapsed_sessions=2.0)  # expected 5.6
        self.assertEqual(p.status, "critical")  # deficit 3.6
        p = fill_pacing(CFG, fills=4, elapsed_sessions=2.0)  # deficit 1.6
        self.assertEqual(p.status, "behind")
        self.assertEqual(p.size_scale, 0.5)
        self.assertTrue(p.prefer_cheap)
        # Gates never relax, at any urgency.
        for fills, elapsed in [(0, 4.0), (2, 2.0), (4, 2.0), (0, 5.0)]:
            self.assertGreaterEqual(
                fill_pacing(CFG, fills, elapsed).edge_multiple,
                CFG.min_edge_multiple)

    def test_critical_last_session_below_gate(self):
        p = fill_pacing(CFG, fills=8, elapsed_sessions=4.0)  # weekend
        self.assertEqual(p.status, "critical")
        self.assertEqual((p.size_scale, p.cooldown_min), (0.35, 15))
        # At/above gate in last session is not critical.
        self.assertNotEqual(fill_pacing(CFG, 11, 4.0).status, "critical")

    def test_ahead_demands_exceptional_edge(self):
        p = fill_pacing(CFG, fills=8, elapsed_sessions=1.0)  # expected 2.8
        self.assertEqual(p.status, "ahead")
        self.assertEqual(p.edge_multiple, 4.0)
        self.assertEqual(p.cooldown_min, 90)

    def test_done_at_target(self):
        p = fill_pacing(CFG, fills=14, elapsed_sessions=3.0)
        self.assertEqual(p.status, "done")
        self.assertEqual(p.size_scale, 0.0)

    def test_sessions_elapsed(self):
        # Before race, mid first session (12:45 ET), weekend, after end.
        self.assertEqual(sessions_elapsed(
            datetime(2026, 12, 27, 16, 0, tzinfo=timezone.utc)), 0.0)
        mid = sessions_elapsed(datetime(2026, 12, 28, 17, 45, tzinfo=timezone.utc))
        self.assertTrue(0.4 < mid < 0.6)
        self.assertEqual(sessions_elapsed(
            datetime(2027, 1, 2, 16, 0, tzinfo=timezone.utc)), 4.0)
        self.assertEqual(sessions_elapsed(
            datetime(2027, 1, 5, 16, 0, tzinfo=timezone.utc)), 5.0)
