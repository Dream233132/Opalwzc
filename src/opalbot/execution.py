"""Execution engine handling idempotent orders, partial fills, SL retry/fallback, and SL ratchet replace."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Any, Callable

from opalbot.config import ExecutionConfig
from opalbot.exchange.base import ExchangeClient
from opalbot.models import (
    OrderIntent,
    OrderRecord,
    OrderRole,
    OrderSide,
    OrderStatus,
    Position,
    PositionSide,
)
from opalbot.risk import round_step_down
from opalbot.storage import StateStore


def make_client_order_id(prefix: str, symbol: str, bar_ts: int, seq: int) -> str:
    short_sym = symbol.replace("USDT", "")[:6]
    return f"op-{prefix}-{short_sym}-{bar_ts % 10_000_000}-{seq}"[:32]


class ExecutionEngine:
    def __init__(
        self,
        exchange: ExchangeClient,
        store: StateStore,
        cfg: ExecutionConfig,
        notify: Callable[[str], None] | None = None,
    ) -> None:
        self.exchange = exchange
        self.store = store
        self.cfg = cfg
        self.notify = notify or (lambda _msg: None)
        self._seq = 0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    async def execute_entry_with_sl(
        self,
        symbol: str,
        side: PositionSide,
        quantity: Decimal,
        entry_price: Decimal,
        stop_price: Decimal,
        tick_size: Decimal,
        bar_ts: int,
    ) -> tuple[OrderRecord, bool]:
        """Submit entry order, handle partial fills/timeout, and immediately attach reduce-only SL.

        Returns (entry_order_record, sl_attached).
        """
        order_side = OrderSide.BUY if side == PositionSide.LONG else OrderSide.SELL
        is_post_only = self.cfg.entry_order_type == "LIMIT_MAKER"
        order_type = "LIMIT" if is_post_only else "MARKET"
        cid = make_client_order_id("en", symbol, bar_ts, self._next_seq())
        rounded_px = round_step_down(entry_price, tick_size)

        intent = OrderIntent(
            client_order_id=cid,
            symbol=symbol,
            role=OrderRole.ENTRY,
            side=order_side,
            order_type=order_type,
            quantity=quantity,
            price=rounded_px if order_type == "LIMIT" else None,
            reduce_only=False,
            post_only=is_post_only,
            timeout_sec=self.cfg.order_timeout_sec,
            max_slippage_bps=self.cfg.max_slippage_bps,
            trigger_source=self.cfg.sl_trigger_source,
        )

        record = OrderRecord(
            client_order_id=cid,
            symbol=symbol,
            role=OrderRole.ENTRY,
            side=order_side,
            order_type=order_type,
            status=OrderStatus.CREATED,
            req_qty=quantity,
            created_at=int(time.time() * 1000),
        )
        self.store.save_order(record)

        try:
            resp = await self.exchange.place_entry_order(intent)
        except Exception as exc:  # noqa: BLE001
            record.status = OrderStatus.ERROR
            record.raw_json = {"error": str(exc)}
            record.updated_at = int(time.time() * 1000)
            self.store.save_order(record)
            self.notify(f"[ENTRY ERROR] {symbol} {side.value} cid={cid}: {exc}")
            return record, False

        record.exchange_order_id = str(resp.get("orderId", "")) or None
        record.raw_json = resp
        status_str = str(resp.get("status", "SUBMITTED")).upper()
        record.filled_qty = Decimal(str(resp.get("executedQty", "0")))
        record.avg_price = Decimal(str(resp.get("avgPrice", "0") or "0"))
        if status_str == "FILLED":
            record.status = OrderStatus.FILLED
        elif status_str == "PARTIALLY_FILLED":
            record.status = OrderStatus.PARTIALLY_FILLED
        elif status_str == "REJECTED":
            record.status = OrderStatus.REJECTED
        else:
            record.status = OrderStatus.SUBMITTED
        record.updated_at = int(time.time() * 1000)
        self.store.save_order(record)

        # Handle resting / partially filled order timeout cancel + re-query
        if record.status in (OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED):
            if self.cfg.order_timeout_sec > 0:
                await asyncio.sleep(min(self.cfg.order_timeout_sec, 0.01) if self.cfg.order_timeout_sec < 1 else self.cfg.order_timeout_sec)
            try:
                await self.exchange.cancel_order(symbol, order_id=record.exchange_order_id, client_order_id=cid)
            except Exception as exc:  # noqa: BLE001
                self.notify(f"[CANCEL WARN] {symbol} cid={cid}: {exc}")
            try:
                q = await self.exchange.query_order(symbol, order_id=record.exchange_order_id, client_order_id=cid)
                record.filled_qty = Decimal(str(q.get("executedQty", record.filled_qty)))
                record.avg_price = Decimal(str(q.get("avgPrice", record.avg_price) or record.avg_price))
                qs = str(q.get("status", "CANCELED")).upper()
                record.status = OrderStatus(qs) if qs in OrderStatus.__members__ else OrderStatus.CANCELED
                record.raw_json = q
                record.updated_at = int(time.time() * 1000)
                self.store.save_order(record)
            except Exception as exc:  # noqa: BLE001
                self.notify(f"[QUERY WARN] {symbol} cid={cid}: {exc}")

        if record.filled_qty <= 0:
            self.notify(f"[ENTRY SKIPPED/NO FILL] {symbol} {side.value} status={record.status.value}")
            return record, False

        # Immediately protect filled_qty (even if partial fill!) with reduce-only conditional SL
        sl_side = "SELL" if side == PositionSide.LONG else "BUY"
        rounded_sl = round_step_down(stop_price, tick_size)
        sl_ok, algo_id = await self._place_sl_with_retry(
            symbol=symbol,
            side=sl_side,
            quantity=record.filled_qty,
            stop_price=rounded_sl,
            bar_ts=bar_ts,
        )

        if sl_ok:
            pos = Position(
                symbol=symbol,
                side=side,
                quantity=record.filled_qty,
                entry_price=record.avg_price if record.avg_price > 0 else rounded_px,
                mark_price=record.avg_price if record.avg_price > 0 else rounded_px,
                stop_order_id=algo_id,
                stop_price=rounded_sl,
                highest_close=record.avg_price if side == PositionSide.LONG else None,
                lowest_close=record.avg_price if side == PositionSide.SHORT else None,
                entry_time=int(time.time() * 1000),
                updated_at=int(time.time() * 1000),
            )
            self.store.save_position(pos)
            self.notify(
                f"[FILLED + SL] {symbol} {side.value} qty={record.filled_qty} "
                f"px={pos.entry_price} sl={rounded_sl}"
            )
            return record, True

        # SL creation failed after retries -> lock symbol and optionally flatten
        self.store.set_symbol_lock(symbol, True, "SL_PLACEMENT_FAILED")
        self.notify(f"[CRITICAL] {symbol} SL placement failed after retries! Symbol LOCKED.")
        if self.cfg.sl_fail_flatten:
            exit_intent = OrderIntent(
                client_order_id=make_client_order_id("ef", symbol, bar_ts, self._next_seq()),
                symbol=symbol,
                role=OrderRole.EXIT,
                side=OrderSide.SELL if side == PositionSide.LONG else OrderSide.BUY,
                order_type="MARKET",
                quantity=record.filled_qty,
                reduce_only=True,
            )
            try:
                await self.exchange.place_exit_order(exit_intent)
                self.notify(f"[EMERGENCY FLATTEN] {symbol} qty={record.filled_qty} executed after SL failure.")
            except Exception as exc:  # noqa: BLE001
                self.notify(f"[EMERGENCY FLATTEN FAILED] {symbol}: {exc} — MANUAL INTERVENTION REQUIRED")
        return record, False

    async def _place_sl_with_retry(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        stop_price: Decimal,
        bar_ts: int,
    ) -> tuple[bool, str | None]:
        for attempt in range(max(1, self.cfg.sl_retry_count)):
            cid = make_client_order_id("sl", symbol, bar_ts, self._next_seq())
            try:
                resp = await self.exchange.place_stop_loss_order(
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    stop_price=stop_price,
                    trigger_source=self.cfg.sl_trigger_source,
                    client_algo_id=cid,
                )
                algo_id = str(resp.get("algoId") or resp.get("orderId") or cid)
                return True, algo_id
            except Exception as exc:  # noqa: BLE001
                self.notify(f"[SL RETRY {attempt + 1}/{self.cfg.sl_retry_count}] {symbol}: {exc}")
                if attempt + 1 < self.cfg.sl_retry_count:
                    await asyncio.sleep(0.2 * (2**attempt))
        return False, None

    async def replace_trailing_sl(
        self,
        position: Position,
        new_stop_price: Decimal,
        tick_size: Decimal,
        bar_ts: int,
    ) -> bool:
        """Create NEW stop-loss FIRST, then cancel OLD stop-loss to minimize unprotected window."""
        if not position.is_open:
            return False
        rounded_sl = round_step_down(new_stop_price, tick_size)
        sl_side = "SELL" if position.side == PositionSide.LONG else "BUY"
        old_algo_id = position.stop_order_id

        ok, new_algo_id = await self._place_sl_with_retry(
            symbol=position.symbol,
            side=sl_side,
            quantity=position.quantity,
            stop_price=rounded_sl,
            bar_ts=bar_ts,
        )
        if not ok:
            self.notify(f"[SL UPDATE FAILED] {position.symbol} keeping old SL={position.stop_price}")
            return False

        position.stop_order_id = new_algo_id
        position.stop_price = rounded_sl
        position.updated_at = int(time.time() * 1000)
        self.store.save_position(position)

        if old_algo_id:
            try:
                await self.exchange.cancel_algo_order(position.symbol, algo_id=old_algo_id)
            except Exception as exc:  # noqa: BLE001
                self.notify(f"[OLD SL CANCEL WARN] {position.symbol} old={old_algo_id}: {exc}")
        return True
