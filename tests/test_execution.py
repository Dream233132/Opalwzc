from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal
from typing import Any

from opalbot.config import ExecutionConfig
from opalbot.execution import ExecutionEngine
from opalbot.models import AccountState, OrderIntent, Position, PositionSide, SymbolRule, TriggerSource
from opalbot.storage import StateStore


class _FakeExchange:
    def __init__(self, partial_qty: str = "0.5", fail_sl: bool = False) -> None:
        self.partial_qty = partial_qty
        self.fail_sl = fail_sl
        self.sl_calls: list[dict[str, Any]] = []
        self.exit_calls: list[OrderIntent] = []
        self.canceled_algos: list[str] = []

    async def get_exchange_info(self, symbols: list[str]) -> dict[str, SymbolRule]:
        return {}

    async def get_account_state(self) -> AccountState:
        raise NotImplementedError

    async def get_positions(self) -> list[Position]:
        return []

    async def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return []

    async def get_open_algo_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return []

    async def set_leverage_and_margin_type(self, symbol: str, leverage: int, isolated: bool = True) -> None:
        return None

    async def place_entry_order(self, intent: OrderIntent) -> dict[str, Any]:
        return {
            "orderId": "ord-1",
            "status": "PARTIALLY_FILLED",
            "executedQty": self.partial_qty,
            "avgPrice": "50000",
        }

    async def place_exit_order(self, intent: OrderIntent) -> dict[str, Any]:
        self.exit_calls.append(intent)
        return {"orderId": "exit-1", "status": "FILLED", "executedQty": str(intent.quantity)}

    async def place_stop_loss_order(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        stop_price: Decimal,
        trigger_source: TriggerSource,
        client_algo_id: str,
    ) -> dict[str, Any]:
        self.sl_calls.append({"symbol": symbol, "qty": quantity, "stop_price": stop_price})
        if self.fail_sl:
            raise RuntimeError("Simulated SL rejection")
        return {"algoId": f"algo-{len(self.sl_calls)}", "status": "NEW"}

    async def cancel_order(self, symbol: str, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        return {"status": "CANCELED"}

    async def cancel_algo_order(self, symbol: str, algo_id: str | None = None, client_algo_id: str | None = None) -> dict[str, Any]:
        self.canceled_algos.append(str(algo_id))
        return {"status": "CANCELED"}

    async def query_order(self, symbol: str, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        return {"orderId": "ord-1", "status": "CANCELED", "executedQty": self.partial_qty, "avgPrice": "50000"}


class TestExecution(unittest.TestCase):
    def test_partial_fill_immediately_places_sl_for_filled_qty(self) -> None:
        store = StateStore(":memory:")
        ex = _FakeExchange(partial_qty="0.3", fail_sl=False)
        alerts: list[str] = []
        eng = ExecutionEngine(ex, store, ExecutionConfig(order_timeout_sec=0), notify=alerts.append)

        rec, sl_ok = asyncio.run(
            eng.execute_entry_with_sl(
                symbol="BTCUSDT",
                side=PositionSide.LONG,
                quantity=Decimal("1.0"),
                entry_price=Decimal("50000"),
                stop_price=Decimal("49000"),
                tick_size=Decimal("0.1"),
                bar_ts=1_700_000_000_000,
            )
        )
        self.assertTrue(sl_ok)
        self.assertEqual(rec.filled_qty, Decimal("0.3"))
        self.assertEqual(ex.sl_calls[0]["qty"], Decimal("0.3"))
        store.close()

    def test_sl_failure_locks_symbol_and_emergency_flattens(self) -> None:
        store = StateStore(":memory:")
        ex = _FakeExchange(partial_qty="0.5", fail_sl=True)
        alerts: list[str] = []
        eng = ExecutionEngine(
            ex,
            store,
            ExecutionConfig(order_timeout_sec=0, sl_retry_count=2, sl_fail_flatten=True),
            notify=alerts.append,
        )
        _, sl_ok = asyncio.run(
            eng.execute_entry_with_sl(
                symbol="ETHUSDT",
                side=PositionSide.LONG,
                quantity=Decimal("0.5"),
                entry_price=Decimal("2000"),
                stop_price=Decimal("1900"),
                tick_size=Decimal("0.01"),
                bar_ts=1_700_000_000_000,
            )
        )
        self.assertFalse(sl_ok)
        locked, reason = store.is_symbol_locked("ETHUSDT")
        self.assertTrue(locked)
        self.assertEqual(reason, "SL_PLACEMENT_FAILED")
        self.assertEqual(len(ex.exit_calls), 1)
        self.assertTrue(ex.exit_calls[0].reduce_only)
        store.close()

    def test_replace_trailing_sl_creates_new_before_canceling_old(self) -> None:
        store = StateStore(":memory:")
        ex = _FakeExchange(fail_sl=False)
        eng = ExecutionEngine(ex, store, ExecutionConfig())
        pos = Position(
            symbol="BTCUSDT",
            side=PositionSide.LONG,
            quantity=Decimal("0.2"),
            entry_price=Decimal("50000"),
            stop_order_id="algo-old",
            stop_price=Decimal("49000"),
        )
        ok = asyncio.run(eng.replace_trailing_sl(pos, Decimal("49500"), Decimal("0.1"), 123456))
        self.assertTrue(ok)
        self.assertEqual(ex.canceled_algos, ["algo-old"])
        self.assertEqual(pos.stop_price, Decimal("49500"))
        store.close()


if __name__ == "__main__":
    unittest.main()
