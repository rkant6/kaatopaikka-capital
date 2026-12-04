"""Offline checks for the approximate 2024 replay (synthetic quotes, never published)."""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import approx_replay as ar  # noqa: E402


class ApproxReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        quotes, fx, missing = ar.load_market(date(2026, 6, 30), ar.mock_download)
        cls.out = ar.replay(quotes, fx, date(2026, 6, 30), missing)

    def test_fiscal_year_publication_lag(self):
        self.assertEqual(ar.fy_available(date(2024, 2, 29)), 2022)
        self.assertEqual(ar.fy_available(date(2024, 3, 1)), 2023)
        for dec in self.out["decisions"]:
            fy = int(dec["source"].split("FY")[1][:4])
            signal = date.fromisoformat(dec["signal_asof"])
            self.assertLess(date(fy + 1, 3, 1), signal + __import__("datetime").timedelta(days=1),
                            f"FY{fy} used before it was public ({dec['date']})")

    def test_signals_use_previous_session(self):
        for dec in self.out["decisions"]:
            self.assertLess(dec["signal_asof"], dec["date"])

    def test_monthly_rebalance_and_starting_capital(self):
        months = [d["date"][:7] for d in self.out["decisions"]]
        self.assertEqual(len(months), len(set(months)))
        self.assertEqual(months[0], "2024-01")
        first = self.out["history"][0]
        self.assertAlmostEqual(first["nav"], 10_000, delta=60)  # only entry costs
        for w in (d["portfolio_weights"] for d in self.out["decisions"]):
            self.assertLessEqual(sum(w.values()), 1.00001)
            self.assertLessEqual(max(w.values() or [0]), 0.300001)

    def test_split_does_not_create_value(self):
        h = {x["date"]: x for x in self.out["history"]}
        before, after = h["2025-05-02"]["bench_nav"], h["2025-05-05"]["bench_nav"]
        self.assertLess(abs(after / before - 1), 0.02)

    def test_output_is_marked_as_approximation(self):
        self.assertEqual(self.out["method"], "approximate")
        self.assertFalse(self.out["is_investable_track_record"])
        self.assertTrue(self.out["approximation_notes"])


if __name__ == "__main__":
    unittest.main()
