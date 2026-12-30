from __future__ import annotations

import asyncio
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from opalbot.config import AppConfig, ExecutionConfig, RiskConfig, SymbolConfig
from opalbot.exchange.paper import PaperExchangeClient
from opalbot.models import AccountState, Bar, DirectionMode, OrderRole, OrderStatus, Position, PositionSide, TradingMode, TriggerSource
from opalbot.notifier import TelegramNotifier
from opalbot.runner import TradingRunner
from opalbot.storage import StateStore


def _make_bar(sym: str, iv: str, open_time: int, close_time: int, o: float, h: float, l: float, c: float) -> Bar:
    return Bar(
        symbol=sym,
        interval=iv,
        open_time=open_time,
        close_time=close_time,
        open=Decimal(str(o)),
        high=Decimal(str(h)),
        low=Decimal(str(l)),
        close=Decimal(str(c)),
        volume=Decimal("100"),
        is_closed=True,
    )


def _test_cfg(db_path: Path) -> AppConfig:
    return AppConfig(
        trading_mode=TradingMode.PAPER,
        direction_mode=DirectionMode.BOTH,
        db_path=str(db_path),
        paper_initial_equity=Decimal("10000"),
        symbols={
            "ETHUSDT": SymbolConfig(
                symbol="ETHUSDT",
                enabled=True,
                ema_fast=3,
                ema_slow=6,
                donchian_n=4,
                atr_n=3,
                k_init=Decimal("2.0"),
                k_trail=Decimal("2.0"),
            )
        },
        risk=RiskConfig(risk_per_trade=Decimal("0.01"), max_symbol_leverage=Decimal("5.0"), max_total_leverage=Decimal("5.0")),
        execution=ExecutionConfig(entry_order_type="MARKET", order_timeout_sec=1, sl_retry_count=2),
    )


class TestTradingRunner(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "runner.db"
        self.store = StateStore(self.db_path)
        self.cfg = _test_cfg(self.db_path)
        self.exchange = PaperExchangeClient(self.store, initial_equity=Decimal("10000"))

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_warmup_breakout_entry_trailing_sl_and_paper_stop_trigger(self) -> None:
        base_ts = 1_700_000_000_000
        # 10 rising 4H bars -> LONG_TREND (ema_fast=3 > ema_slow=6 and close > ema_fast)
        bars_4h = [
            _make_bar("ETHUSDT", "4h", base_ts + i * 14_400_000, base_ts + (i + 1) * 14_400_000 - 1, 1800 + i * 20, 1825 + i * 20, 1795 + i * 20, 1820 + i * 20)
            for i in range(10)
        ]
        # 8 flat 1H bars around 2000 (high=2010, low=1990) for warmup
        start_1h = base_ts + 10 * 14_400_000
        bars_1h = [
            _make_bar("ETHUSDT", "1h", start_1h + i * 3_600_000, start_1h + (i + 1) * 3_600_000 - 1, 2000, 2010, 1990, 2000)
            for i in range(8)
        ]
        t_init = bars_1h[-1].close_time + 1000

        feed_4h = list(bars_4h)
        feed_1h = list(bars_1h)

        def fetcher(_base: str, sym: str, iv: str, lim: int) -> list[Bar]:
            src = feed_4h if iv == "4h" else feed_1h
            return src[-lim:]

        runner = TradingRunner(self.cfg, self.exchange, self.store, kline_fetcher=fetcher)
        asyncio.run(runner.initialize(now_ms=t_init))

        assert runner.strategy is not None
        self.assertEqual(runner.strategy.get_trend("ETHUSDT"), "LONG_TREND")
        # No spurious trades during warmup
        self.assertFalse(any(p.is_open for p in self.store.load_positions().values()))
        self.assertEqual(len(self.store.list_equity_snapshots(limit=10)), 1)

        # Add an unclosed breakout 1H bar (close_time > now_ms) -> must NOT open position yet
        brk_open = start_1h + 8 * 3_600_000
        brk_close = brk_open + 3_600_000 - 1
        feed_1h.append(_make_bar("ETHUSDT", "1h", brk_open, brk_close, 2000, 2060, 1995, 2050))
        res_unclosed = asyncio.run(runner.step_once(now_ms=brk_open + 60_000))
        self.assertEqual(res_unclosed["bars_1h"], 0)
        self.assertFalse(any(p.is_open for p in self.store.load_positions().values()))

        # Now bar closes -> ENTER_LONG executes & attaches resting algo SL
        res_entry = asyncio.run(runner.step_once(now_ms=brk_close + 1000))
        self.assertEqual(res_entry["bars_1h"], 1)
        self.assertEqual(res_entry["signals"], [("ETHUSDT", "ENTER_LONG")])

        pos = self.store.load_positions()["ETHUSDT"]
        self.assertTrue(pos.is_open)
        self.assertEqual(pos.side, PositionSide.LONG)
        self.assertIsNotNone(pos.stop_order_id)
        self.assertIsNotNone(pos.stop_price)
        initial_sl = pos.stop_price
        old_algo_id = pos.stop_order_id
        self.assertEqual(len(asyncio.run(self.exchange.get_open_algo_orders("ETHUSDT"))), 1)

        # Next closed 1H bar rallies sharply -> trailing SL ratchets UP and replaces old algo SL
        r2_open = start_1h + 9 * 3_600_000
        r2_close = r2_open + 3_600_000 - 1
        feed_1h.append(_make_bar("ETHUSDT", "1h", r2_open, r2_close, 2050, 2220, 2045, 2200))
        res_trail = asyncio.run(runner.step_once(now_ms=r2_close + 1000))
        self.assertEqual(res_trail["signals"], [("ETHUSDT", "UPDATE_SL")])

        pos2 = self.store.load_positions()["ETHUSDT"]
        assert initial_sl is not None and pos2.stop_price is not None
        self.assertGreater(pos2.stop_price, initial_sl)
        self.assertNotEqual(pos2.stop_order_id, old_algo_id)
        self.assertEqual(len(asyncio.run(self.exchange.get_open_algo_orders("ETHUSDT"))), 1)

        # Next in-progress bar plunges below ratcheted SL -> PaperExchangeClient triggers SL
        drop_open = start_1h + 10 * 3_600_000
        drop_close = drop_open + 3_600_000 - 1
        feed_1h.append(_make_bar("ETHUSDT", "1h", drop_open, drop_close, 2200, 2200, 1900, 1950))
        res_sl = asyncio.run(runner.step_once(now_ms=drop_open + 60_000))
        self.assertEqual(res_sl["sl_triggered"], 1)
        self.assertFalse(self.store.load_positions()["ETHUSDT"].is_open)
        self.assertEqual(asyncio.run(self.exchange.get_open_algo_orders("ETHUSDT")), [])

    def test_sync_account_state_preserves_local_hwm_and_triggers_breaker(self) -> None:
        # Local DB remembers peak=12000, paused=True, direction=LONG_ONLY
        self.store.save_account_state(
            AccountState(
                equity=Decimal("12000"),
                available_balance=Decimal("12000"),
                used_margin=Decimal("0"),
                peak_equity=Decimal("12000"),
                day_start_equity=Decimal("12000"),
                day_start_date_utc="2026-12-30",
                paused=True,
                direction_mode=DirectionMode.LONG_ONLY,
            )
        )

        # Simulate exchange reporting live equity dropped to 9500 (>20% DD from 12000)
        async def _fake_acct() -> AccountState:
            return AccountState(
                equity=Decimal("9500"),
                available_balance=Decimal("9500"),
                used_margin=Decimal("0"),
                peak_equity=Decimal("9500"),
                day_start_equity=Decimal("9500"),
                day_start_date_utc="2026-12-30",
            )

        self.exchange.get_account_state = _fake_acct  # type: ignore[method-assign]
        runner = TradingRunner(self.cfg, self.exchange, self.store)
        merged = asyncio.run(runner.sync_account_state(now_ms=1_798_600_000_000))

        self.assertEqual(merged.equity, Decimal("9500"))
        self.assertEqual(merged.peak_equity, Decimal("12000"))
        self.assertTrue(merged.paused)
        self.assertEqual(merged.direction_mode, DirectionMode.LONG_ONLY)
        self.assertTrue(merged.halted)
        self.assertIn("MAX_DRAWDOWN_HALT", merged.halt_reason or "")

    def test_telegram_commands_whitelist_and_flatten_guard(self) -> None:
        sent: list[str] = []
        notifier = TelegramNotifier(
            bot_token="fake-token",
            admin_chat_id="12345",
            trading_mode=TradingMode.PAPER,
        )
        notifier.send = lambda body: (sent.append(body), True)[1]  # type: ignore[method-assign]
        runner = TradingRunner(self.cfg, self.exchange, self.store, notifier=notifier)

        # Unauthorized chat_id ignored
        self.assertIsNone(asyncio.run(runner.handle_telegram_command("99999", "/status")))
        self.assertEqual(sent, [])

        # /pause & /resume
        r_pause = asyncio.run(runner.handle_telegram_command("12345", "/pause"))
        self.assertIn("暂停", r_pause or "")
        self.assertTrue(self.store.load_account_state().paused)  # type: ignore[union-attr]

        r_resume = asyncio.run(runner.handle_telegram_command("12345", "/resume"))
        self.assertIn("恢复", r_resume or "")
        self.assertFalse(self.store.load_account_state().paused)  # type: ignore[union-attr]

        # /dir global & per-symbol
        asyncio.run(runner.handle_telegram_command("12345", "/dir SHORT_ONLY"))
        self.assertEqual(self.store.load_account_state().direction_mode, DirectionMode.SHORT_ONLY)  # type: ignore[union-attr]
        asyncio.run(runner.handle_telegram_command("12345", "/dir LONG_ONLY ETHUSDT"))
        self.assertEqual(self.store.get_symbol_direction_override("ETHUSDT"), DirectionMode.LONG_ONLY)

        # Seed open position + resting algo SL, test /flatten confirmation guard
        algo = asyncio.run(
            self.exchange.place_stop_loss_order(
                "ETHUSDT", "SELL", Decimal("1"), Decimal("1900"), TriggerSource.MARK_PRICE, "sl-tg-1"
            )
        )
        self.store.save_position(
            Position(
                symbol="ETHUSDT",
                side=PositionSide.LONG,
                quantity=Decimal("1"),
                entry_price=Decimal("2000"),
                mark_price=Decimal("2050"),
                stop_order_id=algo["algoId"],
                stop_price=Decimal("1900"),
                entry_time=1_700_000_000_000,
            )
        )
        self.exchange.update_mark_price("ETHUSDT", Decimal("2050"))

        # Without CONFIRM -> rejected, position stays open
        r_no = asyncio.run(runner.handle_telegram_command("12345", "/flatten ETHUSDT"))
        self.assertIn("二次确认失败", r_no or "")
        self.assertTrue(self.store.load_positions()["ETHUSDT"].is_open)

        # With CONFIRM -> closed, algo SL canceled, EXIT order audited
        r_yes = asyncio.run(runner.handle_telegram_command("12345", "/flatten ETHUSDT CONFIRM"))
        self.assertIn("已市价平仓", r_yes or "")
        self.assertFalse(self.store.load_positions()["ETHUSDT"].is_open)
        self.assertEqual(asyncio.run(self.exchange.get_open_algo_orders("ETHUSDT")), [])
        exits = [o for o in self.store.list_recent_orders(limit=10) if o.role == OrderRole.EXIT]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0].status, OrderStatus.FILLED)

    def test_run_forever_recovers_from_transient_error_and_stops_cleanly(self) -> None:
        calls = {"n": 0}
        stop_event = asyncio.Event()

        def flaky_fetcher(_base: str, sym: str, iv: str, lim: int) -> list[Bar]:
            calls["n"] += 1
            if calls["n"] == 3:  # fail during first step_once (calls 1-2 are initialize)
                raise RuntimeError("transient network timeout")
            if calls["n"] >= 5:
                stop_event.set()
            return []

        runner = TradingRunner(
            self.cfg,
            self.exchange,
            self.store,
            kline_fetcher=flaky_fetcher,
            poll_interval_sec=0.05,
        )
        asyncio.run(runner.run_forever(stop_event=stop_event))
        self.assertGreaterEqual(calls["n"], 5)
        self.assertEqual(runner._consecutive_errors, 0)


if __name__ == "__main__":
    unittest.main()
