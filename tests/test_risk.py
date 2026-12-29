from __future__ import annotations

import unittest
from decimal import Decimal

from opalbot.config import RiskConfig
from opalbot.models import AccountState, Position, PositionSide, Signal, SignalAction, SymbolRule
from opalbot.risk import RiskManager
from opalbot.storage import StateStore


class TestRiskAndStorage(unittest.TestCase):
    def _btc_rule(self, min_notional: str = "50") -> SymbolRule:
        return SymbolRule(
            symbol="BTCUSDT",
            status="TRADING",
            contract_type="PERPETUAL",
            base_asset="BTC",
            quote_asset="USDT",
            step_size=Decimal("0.0001"),
            tick_size=Decimal("0.10"),
            min_qty=Decimal("0.0001"),
            min_notional=Decimal(min_notional),
            max_leverage=Decimal("5"),
        )

    def _account(self, equity: str, peak: str | None = None) -> AccountState:
        eq = Decimal(equity)
        return AccountState(
            equity=eq,
            available_balance=eq,
            used_margin=Decimal("0"),
            peak_equity=Decimal(peak) if peak else eq,
            day_start_equity=eq,
            day_start_date_utc="2026-12-28",
        )

    def test_10u_account_skips_below_min_notional(self) -> None:
        rm = RiskManager(RiskConfig(risk_per_trade=Decimal("0.015")))
        sig = Signal(
            symbol="BTCUSDT",
            bar_close_time=1000,
            action=SignalAction.ENTER_LONG,
            ref_price=Decimal("50000"),
            atr=Decimal("500"),
            proposed_sl=Decimal("49000"),  # 1000 dist -> 0.15/1000 = 0.00015 -> rounded 0.0001 (notional=5 < 50)
        )
        decision = rm.evaluate_entry(sig, self._btc_rule("50"), self._account("10"), [])
        self.assertFalse(decision.approved)
        self.assertIn("BELOW_MIN_NOTIONAL", decision.reject_reason or "")

    def test_portfolio_total_notional_cap_prevents_over_stacking(self) -> None:
        rm = RiskManager(RiskConfig(risk_per_trade=Decimal("0.02"), max_total_leverage=Decimal("5")))
        acc = self._account("1000")
        # Existing BTC position already uses 4500 notional (4.5x)
        existing = Position(
            symbol="BTCUSDT",
            side=PositionSide.LONG,
            quantity=Decimal("0.09"),
            entry_price=Decimal("50000"),
            mark_price=Decimal("50000"),
            stop_price=Decimal("49900"),
        )
        eth_rule = SymbolRule(
            symbol="ETHUSDT",
            status="TRADING",
            contract_type="PERPETUAL",
            base_asset="ETH",
            quote_asset="USDT",
            step_size=Decimal("0.001"),
            tick_size=Decimal("0.01"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("20"),
            max_leverage=Decimal("5"),
        )
        sig = Signal(
            symbol="ETHUSDT",
            bar_close_time=2000,
            action=SignalAction.ENTER_LONG,
            ref_price=Decimal("2000"),
            atr=Decimal("10"),
            proposed_sl=Decimal("1990"),
        )
        decision = rm.evaluate_entry(sig, eth_rule, acc, [existing])
        self.assertTrue(decision.approved)
        # Remaining notional cap is 5000 - 4500 = 500 USDT
        self.assertLessEqual(decision.notional, Decimal("500"))

    def test_hwm_drawdown_halt_persists_in_sqlite(self) -> None:
        store = StateStore(":memory:")
        rm = RiskManager(RiskConfig(max_drawdown_halt=Decimal("0.20")))
        acc = self._account("1000")
        # Equity grows to 1500 -> HWM becomes 1500 (halt line is 1200, NOT 800!)
        acc.equity = Decimal("1500")
        triggered, _ = rm.update_hwm_and_check_breakers(acc, now_ms=1_700_000_000_000)
        self.assertFalse(triggered)
        self.assertEqual(acc.peak_equity, Decimal("1500"))

        # Drop to 1200 -> exactly 20% drawdown from HWM -> halt!
        acc.equity = Decimal("1200")
        triggered, reason = rm.update_hwm_and_check_breakers(acc, now_ms=1_700_000_001_000)
        self.assertTrue(triggered)
        self.assertTrue(acc.halted)
        self.assertIn("MAX_DRAWDOWN_HALT", reason or "")
        store.save_account_state(acc)

        reloaded = store.load_account_state()
        assert reloaded is not None
        self.assertTrue(reloaded.halted)
        self.assertEqual(reloaded.peak_equity, Decimal("1500"))

        # Reset requires exact CONFIRM
        self.assertFalse(rm.reset_halt(reloaded, "yes"))
        self.assertTrue(reloaded.halted)
        self.assertTrue(rm.reset_halt(reloaded, "CONFIRM"))
        self.assertFalse(reloaded.halted)
        store.close()


if __name__ == "__main__":
    unittest.main()
