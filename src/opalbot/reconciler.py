"""Startup and reconnect reconciler aligning local SQLite state with exchange ground truth."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from opalbot.exchange.base import ExchangeClient
from opalbot.models import Position, PositionSide
from opalbot.storage import StateStore


@dataclass
class ReconcileReport:
    adopted_positions: list[str] = field(default_factory=list)
    closed_vanished_positions: list[str] = field(default_factory=list)
    unprotected_positions: list[str] = field(default_factory=list)
    orphan_open_orders: list[str] = field(default_factory=list)

    @property
    def has_warnings(self) -> bool:
        return bool(
            self.adopted_positions
            or self.closed_vanished_positions
            or self.unprotected_positions
            or self.orphan_open_orders
        )


class Reconciler:
    def __init__(
        self,
        exchange: ExchangeClient,
        store: StateStore,
        notify: Callable[[str], None] | None = None,
    ) -> None:
        self.exchange = exchange
        self.store = store
        self.notify = notify or (lambda _msg: None)

    async def reconcile(self) -> ReconcileReport:
        report = ReconcileReport()
        local_positions = self.store.load_positions()
        ex_positions = {p.symbol: p for p in await self.exchange.get_positions()}
        ex_open_orders = await self.exchange.get_open_orders()
        ex_algo_orders = await self.exchange.get_open_algo_orders()

        algo_by_symbol: dict[str, list[dict]] = {}
        for ao in ex_algo_orders:
            algo_by_symbol.setdefault(ao.get("symbol", ""), []).append(ao)

        # 1) Exchange has open position not tracked locally -> adopt it and check SL
        for sym, ex_pos in ex_positions.items():
            loc = local_positions.get(sym)
            if loc is None or not loc.is_open:
                report.adopted_positions.append(sym)
            else:
                # Preserve local trailing extremes & stop metadata if still open
                ex_pos.highest_close = loc.highest_close
                ex_pos.lowest_close = loc.lowest_close
                ex_pos.stop_order_id = loc.stop_order_id
                ex_pos.stop_price = loc.stop_price
                ex_pos.entry_time = loc.entry_time or ex_pos.entry_time

            if not algo_by_symbol.get(sym):
                report.unprotected_positions.append(sym)
            self.store.save_position(ex_pos)

        # 2) Local thinks open, exchange is flat -> mark flat
        for sym, loc in local_positions.items():
            if loc.is_open and sym not in ex_positions:
                report.closed_vanished_positions.append(sym)
                self.store.save_position(
                    Position(symbol=sym, side=PositionSide.FLAT, updated_at=int(time.time() * 1000))
                )

        # 3) Flag orphan resting entry orders
        for order in ex_open_orders:
            sym = order.get("symbol", "UNKNOWN")
            oid = str(order.get("orderId", ""))
            report.orphan_open_orders.append(f"{sym}:{oid}")

        if report.has_warnings:
            self.notify(
                f"[RECONCILE WARN] adopted={report.adopted_positions} "
                f"vanished={report.closed_vanished_positions} "
                f"unprotected={report.unprotected_positions} "
                f"orphans={report.orphan_open_orders}"
            )
        return report
