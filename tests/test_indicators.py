from __future__ import annotations

import unittest
from decimal import Decimal

from opalbot.indicators import atr_wilder, donchian_prev, ema


class TestIndicators(unittest.TestCase):
    def test_ema_warmup_and_value(self) -> None:
        vals = [Decimal(str(x)) for x in [1, 2, 3, 4, 5]]
        res = ema(vals, 3)
        self.assertEqual(res[:2], [None, None])
        self.assertEqual(res[2], Decimal("2"))
        # k = 0.5: next = (4-2)*0.5 + 2 = 3
        self.assertEqual(res[3], Decimal("3"))
        self.assertEqual(res[4], Decimal("4"))

    def test_donchian_prev_excludes_current_bar(self) -> None:
        highs = [Decimal("10"), Decimal("11"), Decimal("12"), Decimal("999")]
        lows = [Decimal("5"), Decimal("6"), Decimal("7"), Decimal("1")]
        # Previous 3 bars exclude index -1 (999 / 1)
        dc = donchian_prev(highs, lows, period=3)
        self.assertEqual(dc, (Decimal("12"), Decimal("5")))

    def test_atr_wilder_basic(self) -> None:
        highs = [Decimal("12")] * 20
        lows = [Decimal("10")] * 20
        closes = [Decimal("11")] * 20
        res = atr_wilder(highs, lows, closes, period=14)
        self.assertIsNone(res[13])
        self.assertEqual(res[14], Decimal("2"))
        self.assertEqual(res[-1], Decimal("2"))


if __name__ == "__main__":
    unittest.main()
