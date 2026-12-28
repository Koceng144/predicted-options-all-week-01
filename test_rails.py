"""Unit tests for rails.py — run: python3 -m unittest test_rails -v"""
import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from rails import (Config, DayRisk, Quote, TagCounter, bs_price_delta,
                   cost_gate, delta_in_band, estimate_fee_usd, mppm,
                   position_size_usd, us_entry_window)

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

    def test_spy_atm_premium_exceeds_conservative_cap(self):
        # Why the old bot was unsafe: 1 SPY ATM contract ~14d is >> $150.
        price, _ = bs_price_delta(600, 600, 14, 0.18, "C")
        self.assertGreater(price * 100, CFG.per_trade_cap_usd)


class RiskRails(unittest.TestCase):
    def test_sizing_caps(self):
        self.assertEqual(position_size_usd(CFG, 100_000, 0), 150.0)
        self.assertEqual(position_size_usd(CFG, 100_000, 450), 50.0)
        self.assertEqual(position_size_usd(CFG, 100_000, 600), 0.0)

    def test_daily_hard_stop_flattens_and_halts(self):
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertIsNone(day.update(CFG, 99_500))       # -0.5% ok
        self.assertEqual(day.update(CFG, 99_000), "flatten")  # -1.0% trips
        self.assertTrue(day.halted)
        self.assertEqual(day.update(CFG, 100_500), "flatten")  # stays halted

    def test_profit_lock(self):
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertIsNone(day.update(CFG, 102_500))  # +2.5% arms lock
        self.assertIsNone(day.update(CFG, 101_500))  # +1.5% still above floor
        self.assertEqual(day.update(CFG, 101_000), "flatten")  # back to +1%

    def test_no_lock_below_trigger(self):
        day = DayRisk(date(2026, 12, 28), 100_000)
        self.assertIsNone(day.update(CFG, 101_500))
        self.assertIsNone(day.update(CFG, 100_500))  # never armed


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


if __name__ == "__main__":
    unittest.main()
