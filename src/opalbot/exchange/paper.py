"""Local PAPER trading simulator persisting virtual account and positions in SQLite."""

from __future__ import annotations

import datetime as dt
import time
from decimal import Decimal
from typing import Any

from opalbot.models import (
    AccountState,
    OrderIntent,
    OrderSide,
    Position,
    PositionSide,
    SymbolRule,
    TriggerSource,
)
from opalbot.storage import StateStore


class PaperExchangeClient:
    def __init__(
        self,
        store: StateStore,
        initial_equity: Decimal = Decimal("10.0"),
        maker_fee: Decimal = Decimal("0.0002"),
        taker_fee: Decimal = Decimal("0.0005"),
        slippage_bps: Decimal = Decimal("2"),
    ) -> None:
        self.store = store
        self.maker_fee = maker_fee
        self.taker_fee = taker_fee
        self.slippage_bps = slippage_bps
        self._rules: dict[str, SymbolRule] = {}
        self._mark_prices: dict[str, Decimal] = {}
        self._algo_orders: dict[str, dict[str, Any]] = {}
        self._orders: dict[str, dict[str, Any]] = {}
        self._seq = 0

        existing = self.store.load_account_state()
        if existing is None:
            today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            state = AccountState(
                equity=initial_equity,
                available_balance=initial_equity,
                used_margin=Decimal("0"),
                peak_equity=initial_equity,
                day_start_equity=initial_equity,
                day_start_date_utc=today,
            )
            self.store.save_account_state(state)

    def set_rules(self, rules: dict[str, SymbolRule]) -> None:
        self._rules = dict(rules)

    def update_mark_price(self, symbol: str, price: Decimal) -> list[dict[str, Any]]:
        """Update simulated mark price and trigger any resting stop-loss algo orders."""
        self._mark_prices[symbol] = price
        positions = self.store.load_positions()
        pos = positions.get(symbol)
        triggered: list[dict[str, Any]] = []

        if pos and pos.is_open:
            pos.mark_price = price
            pos.unrealized_pnl = (
                (price - pos.entry_price) * pos.quantity
                if pos.side == PositionSide.LONG
                else (pos.entry_price - price) * pos.quantity
            )
            self.store.save_position(pos)

            # Check active stop-loss algo orders for this symbol
            for algo_id, ao in list(self._algo_orders.items()):
                if ao["symbol"] != symbol or ao["status"] != "NEW":
                    continue
                tp = Decimal(ao["triggerPrice"])
                hit = (pos.side == PositionSide.LONG and price <= tp) or (
                    pos.side == PositionSide.SHORT and price >= tp
                )
                if hit:
                    ao["status"] = "TRIGGERED"
                    slip = self.slippage_bps / Decimal("10000")
                    fill_px = price * (Decimal("1") - slip) if pos.side == PositionSide.LONG else price * (Decimal("1") + slip)
                    self._close_position(pos, fill_px, self.taker_fee)
                    del self._algo_orders[algo_id]
                    triggered.append(ao)
        return triggered

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{int(time.time() * 1000)}-{self._seq}"

    def _close_position(self, pos: Position, fill_px: Decimal, fee_rate: Decimal) -> Decimal:
        state = self.store.load_account_state()
        assert state is not None
        gross = (
            (fill_px - pos.entry_price) * pos.quantity
            if pos.side == PositionSide.LONG
            else (pos.entry_price - fill_px) * pos.quantity
        )
        fee = pos.quantity * fill_px * fee_rate
        state.equity += gross - fee
        state.used_margin = max(Decimal("0"), state.used_margin - (pos.quantity * pos.entry_price) / Decimal("5"))
        state.available_balance = state.equity - state.used_margin
        self.store.save_account_state(state)

        flat = Position(symbol=pos.symbol, side=PositionSide.FLAT, updated_at=int(time.time() * 1000))
        self.store.save_position(flat)
        return gross - fee

    async def get_exchange_info(self, symbols: list[str]) -> dict[str, SymbolRule]:
        return {s: self._rules[s] for s in symbols if s in self._rules}

    async def get_account_state(self) -> AccountState:
        state = self.store.load_account_state()
        assert state is not None
        return state

    async def get_positions(self) -> list[Position]:
        return [p for p in self.store.load_positions().values() if p.is_open]

    async def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return [
            o
            for o in self._orders.values()
            if o["status"] == "NEW" and (symbol is None or o["symbol"] == symbol)
        ]

    async def get_open_algo_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        return [
            ao
            for ao in self._algo_orders.values()
            if ao["status"] == "NEW" and (symbol is None or ao["symbol"] == symbol)
        ]

    async def set_leverage_and_margin_type(
        self, symbol: str, leverage: int, isolated: bool = True
    ) -> None:
        return None

    async def place_entry_order(self, intent: OrderIntent) -> dict[str, Any]:
        ref_px = intent.price or self._mark_prices.get(intent.symbol, Decimal("0"))
        if ref_px <= 0:
            return {"status": "REJECTED", "msg": "No mark price available in PAPER simulator"}
        fee_rate = self.maker_fee if intent.post_only else self.taker_fee
        slip = Decimal("0") if intent.post_only else self.slippage_bps / Decimal("10000")
        fill_px = ref_px * (Decimal("1") + slip) if intent.side == OrderSide.BUY else ref_px * (Decimal("1") - slip)

        state = self.store.load_account_state()
        assert state is not None
        fee = intent.quantity * fill_px * fee_rate
        state.equity -= fee
        state.used_margin += (intent.quantity * fill_px) / Decimal("5")
        state.available_balance = state.equity - state.used_margin
        self.store.save_account_state(state)

        pos = Position(
            symbol=intent.symbol,
            side=PositionSide.LONG if intent.side == OrderSide.BUY else PositionSide.SHORT,
            quantity=intent.quantity,
            entry_price=fill_px,
            mark_price=fill_px,
            highest_close=fill_px if intent.side == OrderSide.BUY else None,
            lowest_close=fill_px if intent.side == OrderSide.SELL else None,
            entry_time=int(time.time() * 1000),
            updated_at=int(time.time() * 1000),
        )
        self.store.save_position(pos)

        oid = self._next_id("paper-ord")
        resp = {
            "orderId": oid,
            "clientOrderId": intent.client_order_id,
            "symbol": intent.symbol,
            "status": "FILLED",
            "executedQty": str(intent.quantity),
            "avgPrice": str(fill_px),
        }
        self._orders[oid] = resp
        return resp

    async def place_exit_order(self, intent: OrderIntent) -> dict[str, Any]:
        positions = self.store.load_positions()
        pos = positions.get(intent.symbol)
        if not pos or not pos.is_open:
            return {"status": "REJECTED", "msg": "No open position to exit"}
        ref_px = intent.price or self._mark_prices.get(intent.symbol, pos.entry_price)
        slip = self.slippage_bps / Decimal("10000")
        fill_px = ref_px * (Decimal("1") + slip) if intent.side == OrderSide.BUY else ref_px * (Decimal("1") - slip)
        self._close_position(pos, fill_px, self.taker_fee)

        oid = self._next_id("paper-exit")
        resp = {
            "orderId": oid,
            "clientOrderId": intent.client_order_id,
            "symbol": intent.symbol,
            "status": "FILLED",
            "executedQty": str(pos.quantity),
            "avgPrice": str(fill_px),
        }
        self._orders[oid] = resp
        return resp

    async def place_stop_loss_order(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        stop_price: Decimal,
        trigger_source: TriggerSource,
        client_algo_id: str,
    ) -> dict[str, Any]:
        algo_id = self._next_id("paper-algo")
        resp = {
            "algoId": algo_id,
            "clientAlgoId": client_algo_id,
            "algoType": "CONDITIONAL",
            "type": "STOP_MARKET",
            "symbol": symbol,
            "side": side,
            "quantity": str(quantity),
            "triggerPrice": str(stop_price),
            "workingType": trigger_source.value,
            "reduceOnly": True,
            "status": "NEW",
        }
        self._algo_orders[algo_id] = resp
        return resp

    async def cancel_order(
        self, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> dict[str, Any]:
        for oid, o in self._orders.items():
            if o["symbol"] == symbol and (oid == order_id or o.get("clientOrderId") == client_order_id):
                o["status"] = "CANCELED"
                return o
        return {"status": "CANCELED", "orderId": order_id}

    async def cancel_algo_order(
        self, symbol: str, algo_id: str | None = None, client_algo_id: str | None = None
    ) -> dict[str, Any]:
        for aid, ao in list(self._algo_orders.items()):
            if ao["symbol"] == symbol and (aid == algo_id or ao.get("clientAlgoId") == client_algo_id):
                ao["status"] = "CANCELED"
                del self._algo_orders[aid]
                return ao
        return {"status": "CANCELED", "algoId": algo_id}

    async def query_order(
        self, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> dict[str, Any]:
        for oid, o in self._orders.items():
            if o["symbol"] == symbol and (oid == order_id or o.get("clientOrderId") == client_order_id):
                return o
        return {"status": "NOT_FOUND", "orderId": order_id}
