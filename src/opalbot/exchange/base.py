"""Abstract ExchangeClient protocol shared by PAPER, TESTNET, and LIVE."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Protocol

from opalbot.models import AccountState, OrderIntent, Position, SymbolRule, TriggerSource


class ExchangeError(RuntimeError):
    """Raised when an exchange API request fails or rejects an order."""


class ExchangeClient(Protocol):
    async def get_exchange_info(self, symbols: list[str]) -> dict[str, SymbolRule]: ...

    async def get_account_state(self) -> AccountState: ...

    async def get_positions(self) -> list[Position]: ...

    async def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]: ...

    async def get_open_algo_orders(self, symbol: str | None = None) -> list[dict[str, Any]]: ...

    async def set_leverage_and_margin_type(
        self, symbol: str, leverage: int, isolated: bool = True
    ) -> None: ...

    async def place_entry_order(self, intent: OrderIntent) -> dict[str, Any]: ...

    async def place_exit_order(self, intent: OrderIntent) -> dict[str, Any]: ...

    async def place_stop_loss_order(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        stop_price: Decimal,
        trigger_source: TriggerSource,
        client_algo_id: str,
    ) -> dict[str, Any]: ...

    async def cancel_order(
        self, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> dict[str, Any]: ...

    async def cancel_algo_order(
        self, symbol: str, algo_id: str | None = None, client_algo_id: str | None = None
    ) -> dict[str, Any]: ...

    async def query_order(
        self, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> dict[str, Any]: ...
