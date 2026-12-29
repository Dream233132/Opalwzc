from __future__ import annotations

import unittest
from decimal import Decimal

from opalbot.config import SymbolConfig
from opalbot.models import Bar, DirectionMode, Position, PositionSide, SignalAction
from opalbot.strategy import StrategyEngine


def _make_bar(sym: str, interval: str, idx: int, o: str, h: str, l: str, c: str) -> Bar:
    step = 14_400_000 if interval == "4h" else 3_600_000
    open_t = idx * step
    return Bar(
        symbol=sym,
        interval=interval,
        open_time=open_t,
        close_time=open_t + step - 1,
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
        volume=Decimal("100"),
        is_closed=True,
    )


class TestStrategy(unittest.TestCase):
    def _build_engine(self) -> StrategyEngine:
        sc = SymbolConfig(symbol="BTCUSDT", ema_fast=2, ema_slow=4, donchian_n=3, atr_n=2, k_init=Decimal("2"), k_trail=Decimal("2"))
        return StrategyEngine({"BTCUSDT": sc}, tick_sizes={"BTCUSDT": Decimal("0.1")})

    def test_enter_long_respects_direction_mode_and_dedup(self) -> None:
        eng = self._build_engine()
        for i in range(6):
            px = str(100 + i * 5)
            eng.update_4h_bar(_make_bar("BTCUSDT", "4h", i, px, px, px, px))
        self.assertEqual(eng.get_trend("BTCUSDT"), "LONG_TREND")

        pos = Position(symbol="BTCUSDT")
        for i in range(4):
            eng.on_1h_bar(_make_bar("BTCUSDT", "1h", i, "100", "102", "99", "101"), pos, DirectionMode.BOTH)

        breakout = _make_bar("BTCUSDT", "1h", 4, "101", "110", "100", "109")
        # Blocked under SHORT_ONLY
        sig_blocked = eng.on_1h_bar(breakout, pos, DirectionMode.SHORT_ONLY)
        self.assertEqual(sig_blocked.action, SignalAction.HOLD)

        # Fresh breakout bar under LONG_ONLY enters long
        breakout2 = _make_bar("BTCUSDT", "1h", 5, "109", "120", "108", "119")
        sig = eng.on_1h_bar(breakout2, pos, DirectionMode.LONG_ONLY)
        self.assertEqual(sig.action, SignalAction.ENTER_LONG)
        self.assertIsNotNone(sig.proposed_sl)

        # Duplicate bar close_time must HOLD
        dup = eng.on_1h_bar(breakout2, pos, DirectionMode.LONG_ONLY)
        self.assertEqual(dup.action, SignalAction.HOLD)
        self.assertEqual(dup.reason, "duplicate_bar")

    def test_chandelier_trailing_stop_is_monotonic(self) -> None:
        eng = self._build_engine()
        pos = Position(
            symbol="BTCUSDT",
            side=PositionSide.LONG,
            quantity=Decimal("1"),
            entry_price=Decimal("100"),
            stop_price=Decimal("95"),
            highest_close=Decimal("100"),
        )
        for i in range(3):
            eng.warmup_1h_bar(_make_bar("BTCUSDT", "1h", i, "100", "101", "99", "100"))

        up_bar = _make_bar("BTCUSDT", "1h", 3, "100", "112", "100", "112")
        sig1 = eng.on_1h_bar(up_bar, pos, DirectionMode.BOTH)
        self.assertEqual(sig1.action, SignalAction.UPDATE_SL)
        assert sig1.proposed_sl is not None
        self.assertGreater(sig1.proposed_sl, pos.stop_price)
        pos.stop_price = sig1.proposed_sl

        # Pullback bar must NOT lower stop price
        down_bar = _make_bar("BTCUSDT", "1h", 4, "112", "112", "104", "105")
        sig2 = eng.on_1h_bar(down_bar, pos, DirectionMode.BOTH)
        self.assertEqual(sig2.action, SignalAction.HOLD)


if __name__ == "__main__":
    unittest.main()
