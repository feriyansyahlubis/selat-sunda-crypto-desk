#!/usr/bin/env python3
"""Unit tests for the Selat Sunda Crypto Desk signal/sizing logic."""
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot


def series(drift, n=100, wiggle=0.001):
    return [100 * (1 + drift) ** i * (1 + wiggle * math.sin(i))
            for i in range(n)]


class TestSignal(unittest.TestCase):
    def test_uptrend_scores_positive(self):
        v = bot.momentum_score(series(0.002))
        self.assertGreater(v["score"], 0)
        self.assertGreater(v["r6"], 0)

    def test_downtrend_scores_negative(self):
        v = bot.momentum_score(series(-0.002))
        self.assertLess(v["score"], 0)

    def test_short_series_rejected(self):
        self.assertIsNone(bot.momentum_score([100.0] * 10))


class TestTargets(unittest.TestCase):
    def sig(self, score, r6=0.01, r24=0.02):
        return {"score": score, "r6": r6, "r24": r24, "r72": 0.03,
                "price": 100.0}

    def test_caps_respected(self):
        signals = {f"S{i}-USD": self.sig(1.0 - i * 0.1) for i in range(6)}
        w = bot.target_weights(signals)
        self.assertLessEqual(len(w), bot.TOP_K)
        self.assertLessEqual(sum(w.values()), bot.GROSS_CAP + 1e-9)
        self.assertTrue(all(v <= bot.SYMBOL_CAP + 1e-9
                            for v in w.values()))

    def test_gates_block_weak_names(self):
        signals = {"A-USD": self.sig(0.05, r6=0.002),       # score+6h low
                   "B-USD": self.sig(0.9, r6=-0.01),        # 6h negative
                   "C-USD": self.sig(0.9, r24=-0.05)}       # 24h collapse
        self.assertEqual(bot.target_weights(signals), {})

    def test_empty_when_no_signal(self):
        self.assertEqual(bot.target_weights({}), {})


class TestEntrypoint(unittest.TestCase):
    def test_copy_byte_identical(self):
        import main as entry
        here = os.path.dirname(os.path.abspath(__file__))
        src = os.path.join(here, "PREDICTED.json")
        created = not os.path.exists(src)
        if created:
            with open(src, "wb") as fh:
                fh.write(b'{"handle":"test"}\n')
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["OUTPUT_DIR"] = tmp
                self.assertEqual(entry.main(), 0)
                with open(src, "rb") as a, \
                        open(os.path.join(tmp, "PREDICTED.json"), "rb") as b:
                    self.assertEqual(a.read(), b.read())
        finally:
            os.environ.pop("OUTPUT_DIR", None)
            if created:
                os.remove(src)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestRevision(unittest.TestCase):
    def test_signal_carries_vol(self):
        v = bot.momentum_score(series(0.001))
        self.assertIn("vol", v)
        self.assertGreater(v["vol"], 0)

    def test_gross_scaling_caps(self):
        sig = {"score": 0.9, "r6": 0.01, "r24": 0.02, "r72": 0.03,
               "price": 100.0, "vol": 0.005}
        w = bot.target_weights({"A-USD": sig, "B-USD": dict(sig)},
                               gross_cap=0.2)
        self.assertLessEqual(sum(w.values()), 0.2 + 1e-9)

class TestLeaderSleeve(unittest.TestCase):
    def test_single_leader_half_size(self):
        sig = {"score": 0.045, "r6": 0.0113, "r24": -0.0018,
               "r72": -0.0135, "price": 800.0, "vol": 0.004}
        w = bot.target_weights({"ZEC-USD": sig})
        self.assertIn("ZEC-USD", w)
        self.assertLessEqual(w["ZEC-USD"], bot.SYMBOL_CAP)

    def test_weak_leader_stays_flat(self):
        sig = {"score": 0.045, "r6": 0.003, "r24": -0.0018,
               "r72": -0.0135, "price": 800.0, "vol": 0.004}
        self.assertEqual(bot.target_weights({"ZEC-USD": sig}), {})
