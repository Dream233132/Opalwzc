from __future__ import annotations

import unittest
from decimal import Decimal

from opalbot.backtest import BacktestCosts, BacktestEngine
from opalbot.config import load_config
from opalbot.models import Bar, FundingEvent, SymbolRule


def _bar(idx: int, interval: str, o: str, h: str, l: str, c: str) -> Bar:
    step = 14_400_000 if interval == "4h" else 3_600_000
    t0 = idx * step
    return Bar(
        symbol="BTCUSDT",
        interval=interval,
        open_time=t0,
        close_time=t0 + step - 1,
        open=Decimal(o),
        high=Decimal(h),
        low=Decimal(l),
        close=Decimal(c),
        volume=Decimal("100"),
        is_closed=True,
    )


class TestBacktest(unittest.TestCase):
    def test_conservative_stop_loss_first_and_funding_deducted(self) -> None:
        cfg = load_config(env={})
        rule = SymbolRule(
            symbol="BTCUSDT",
            status="TRADING",
            contract_type="PERPETUAL",
            base_asset="BTC",
            quote_asset="USDT",
            step_size=Decimal("0.001"),
            tick_size=Decimal("0.1"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5"),
            max_leverage=Decimal("5"),
        )
        # Shorter periods for deterministic unit test
        from opalbot.config import SymbolConfig

        cfg = cfg.__class__(
            **{
                **cfg.__dict__,
                "symbols": {
                    "BTCUSDT": SymbolConfig(
                        symbol="BTCUSDT", ema_fast=2, ema_slow=4, donchian_n=3, atr_n=2, k_init=Decimal("1"), k_trail=Decimal("2")
                    )
                },
            }
        )
        # Use positive timestamps: 4H warmup bars strictly precede 1H bars (no look-ahead)
        bars_4h = [_bar(i, "4h", str(100 + i * 5), str(102 + i * 5), str(98 + i * 5), str(100 + i * 5)) for i in range(10)]
        # Build flat 1H bars starting after 4H warmup (hour 40+) then breakout then violent whipsaw bar
        bars_1h = [_bar(40 + i, "1h", "100", "102", "98", "100") for i in range(6)]
        bars_1h.append(_bar(46, "1h", "100", "110", "99", "109"))   # triggers ENTER_LONG at bar 7 open
        bars_1h.append(_bar(47, "1h", "109", "130", "90", "128"))   # whipsaw: MUST trigger SL conservatively!
        funding = [FundingEvent(symbol="BTCUSDT", funding_time=bars_1h[7].open_time + 100, funding_rate=Decimal("0.001"))]

        res = BacktestEngine(
            cfg,
            rule,
            initial_equity=Decimal("10000"),
            costs=BacktestCosts(
                maker_fee_rate=Decimal("0.0002"),
                taker_fee_rate=Decimal("0.0005"),
                entry_slippage_bps=Decimal("0"),
                stop_slippage_bps=Decimal("0"),
            ),
        ).run(bars_1h, bars_4h, funding)

        self.assertGreaterEqual(res.trade_count, 1)
        self.assertEqual(res.trades[0].exit_reason, "STOP_LOSS")
        self.assertLess(res.trades[0].funding_pnl, Decimal("0"))
        self.assertGreater(res.total_fees, Decimal("0"))


if __name__ == "__main__":
    unittest.main()
