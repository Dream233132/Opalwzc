"""SQLite persistence layer for account state, HWM halt lock, orders, positions, and snapshots."""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from opalbot.models import (
    AccountState,
    DirectionMode,
    OrderRecord,
    OrderRole,
    OrderSide,
    OrderStatus,
    Position,
    PositionSide,
)


def _d(val: Any) -> Decimal:
    return Decimal(str(val)) if val is not None else Decimal("0")


def _d_opt(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    return Decimal(str(val))


class StateStore:
    def __init__(self, db_path: str | Path = "data/opalbot.db") -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS account_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                equity TEXT NOT NULL,
                available_balance TEXT NOT NULL,
                used_margin TEXT NOT NULL,
                peak_equity TEXT NOT NULL,
                day_start_equity TEXT NOT NULL,
                day_start_date_utc TEXT NOT NULL,
                halted INTEGER NOT NULL DEFAULT 0,
                halt_reason TEXT,
                halt_time INTEGER,
                paused INTEGER NOT NULL DEFAULT 0,
                direction_mode TEXT NOT NULL DEFAULT 'BOTH',
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS symbol_state (
                symbol TEXT PRIMARY KEY,
                direction_override TEXT,
                locked INTEGER NOT NULL DEFAULT 0,
                lock_reason TEXT,
                last_1h_close_time INTEGER NOT NULL DEFAULT -1,
                last_4h_close_time INTEGER NOT NULL DEFAULT -1,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS orders (
                client_order_id TEXT PRIMARY KEY,
                exchange_order_id TEXT,
                symbol TEXT NOT NULL,
                role TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                status TEXT NOT NULL,
                req_qty TEXT NOT NULL,
                filled_qty TEXT NOT NULL DEFAULT '0',
                avg_price TEXT NOT NULL DEFAULT '0',
                stop_price TEXT,
                raw_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS positions (
                symbol TEXT PRIMARY KEY,
                side TEXT NOT NULL,
                quantity TEXT NOT NULL,
                entry_price TEXT NOT NULL,
                mark_price TEXT NOT NULL DEFAULT '0',
                unrealized_pnl TEXT NOT NULL DEFAULT '0',
                liquidation_price TEXT,
                stop_order_id TEXT,
                stop_price TEXT,
                highest_close TEXT,
                lowest_close TEXT,
                entry_time INTEGER,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS equity_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts INTEGER NOT NULL,
                equity TEXT NOT NULL,
                peak_equity TEXT NOT NULL,
                drawdown TEXT NOT NULL,
                mode TEXT NOT NULL
            );
            """
        )
        self._conn.commit()

    def load_account_state(self) -> AccountState | None:
        row = self._conn.execute("SELECT * FROM account_state WHERE id = 1").fetchone()
        if row is None:
            return None
        return AccountState(
            equity=_d(row["equity"]),
            available_balance=_d(row["available_balance"]),
            used_margin=_d(row["used_margin"]),
            peak_equity=_d(row["peak_equity"]),
            day_start_equity=_d(row["day_start_equity"]),
            day_start_date_utc=row["day_start_date_utc"],
            halted=bool(row["halted"]),
            halt_reason=row["halt_reason"],
            halt_time=row["halt_time"],
            paused=bool(row["paused"]),
            direction_mode=DirectionMode(row["direction_mode"]),
        )

    def save_account_state(self, state: AccountState) -> None:
        now = int(time.time() * 1000)
        self._conn.execute(
            """
            INSERT INTO account_state (
                id, equity, available_balance, used_margin, peak_equity,
                day_start_equity, day_start_date_utc, halted, halt_reason,
                halt_time, paused, direction_mode, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                equity=excluded.equity,
                available_balance=excluded.available_balance,
                used_margin=excluded.used_margin,
                peak_equity=excluded.peak_equity,
                day_start_equity=excluded.day_start_equity,
                day_start_date_utc=excluded.day_start_date_utc,
                halted=excluded.halted,
                halt_reason=excluded.halt_reason,
                halt_time=excluded.halt_time,
                paused=excluded.paused,
                direction_mode=excluded.direction_mode,
                updated_at=excluded.updated_at
            """,
            (
                str(state.equity),
                str(state.available_balance),
                str(state.used_margin),
                str(state.peak_equity),
                str(state.day_start_equity),
                state.day_start_date_utc,
                int(state.halted),
                state.halt_reason,
                state.halt_time,
                int(state.paused),
                state.direction_mode.value,
                now,
            ),
        )
        self._conn.commit()

    def set_symbol_lock(self, symbol: str, locked: bool, reason: str | None = None) -> None:
        now = int(time.time() * 1000)
        self._conn.execute(
            """
            INSERT INTO symbol_state (symbol, locked, lock_reason, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                locked=excluded.locked,
                lock_reason=excluded.lock_reason,
                updated_at=excluded.updated_at
            """,
            (symbol, int(locked), reason, now),
        )
        self._conn.commit()

    def is_symbol_locked(self, symbol: str) -> tuple[bool, str | None]:
        row = self._conn.execute(
            "SELECT locked, lock_reason FROM symbol_state WHERE symbol = ?",
            (symbol,),
        ).fetchone()
        if row is None:
            return False, None
        return bool(row["locked"]), row["lock_reason"]

    def set_symbol_direction_override(self, symbol: str, mode: DirectionMode | None) -> None:
        now = int(time.time() * 1000)
        self._conn.execute(
            """
            INSERT INTO symbol_state (symbol, direction_override, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                direction_override=excluded.direction_override,
                updated_at=excluded.updated_at
            """,
            (symbol, mode.value if mode else None, now),
        )
        self._conn.commit()

    def get_symbol_direction_override(self, symbol: str) -> DirectionMode | None:
        row = self._conn.execute(
            "SELECT direction_override FROM symbol_state WHERE symbol = ?",
            (symbol,),
        ).fetchone()
        if row is None or not row["direction_override"]:
            return None
        return DirectionMode(row["direction_override"])

    def save_order(self, order: OrderRecord) -> None:
        now = int(time.time() * 1000)
        self._conn.execute(
            """
            INSERT INTO orders (
                client_order_id, exchange_order_id, symbol, role, side, order_type,
                status, req_qty, filled_qty, avg_price, stop_price, raw_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(client_order_id) DO UPDATE SET
                exchange_order_id=excluded.exchange_order_id,
                status=excluded.status,
                filled_qty=excluded.filled_qty,
                avg_price=excluded.avg_price,
                stop_price=excluded.stop_price,
                raw_json=excluded.raw_json,
                updated_at=excluded.updated_at
            """,
            (
                order.client_order_id,
                order.exchange_order_id,
                order.symbol,
                order.role.value,
                order.side.value,
                order.order_type,
                order.status.value,
                str(order.req_qty),
                str(order.filled_qty),
                str(order.avg_price),
                str(order.stop_price) if order.stop_price is not None else None,
                json.dumps(order.raw_json, default=str),
                order.created_at or now,
                order.updated_at or now,
            ),
        )
        self._conn.commit()

    def load_order(self, client_order_id: str) -> OrderRecord | None:
        row = self._conn.execute(
            "SELECT * FROM orders WHERE client_order_id = ?",
            (client_order_id,),
        ).fetchone()
        if row is None:
            return None
        return OrderRecord(
            client_order_id=row["client_order_id"],
            exchange_order_id=row["exchange_order_id"],
            symbol=row["symbol"],
            role=OrderRole(row["role"]),
            side=OrderSide(row["side"]),
            order_type=row["order_type"],
            status=OrderStatus(row["status"]),
            req_qty=_d(row["req_qty"]),
            filled_qty=_d(row["filled_qty"]),
            avg_price=_d(row["avg_price"]),
            stop_price=_d_opt(row["stop_price"]),
            raw_json=json.loads(row["raw_json"] or "{}"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def save_position(self, pos: Position) -> None:
        now = int(time.time() * 1000)
        self._conn.execute(
            """
            INSERT INTO positions (
                symbol, side, quantity, entry_price, mark_price, unrealized_pnl,
                liquidation_price, stop_order_id, stop_price, highest_close,
                lowest_close, entry_time, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                side=excluded.side,
                quantity=excluded.quantity,
                entry_price=excluded.entry_price,
                mark_price=excluded.mark_price,
                unrealized_pnl=excluded.unrealized_pnl,
                liquidation_price=excluded.liquidation_price,
                stop_order_id=excluded.stop_order_id,
                stop_price=excluded.stop_price,
                highest_close=excluded.highest_close,
                lowest_close=excluded.lowest_close,
                entry_time=excluded.entry_time,
                updated_at=excluded.updated_at
            """,
            (
                pos.symbol,
                pos.side.value,
                str(pos.quantity),
                str(pos.entry_price),
                str(pos.mark_price),
                str(pos.unrealized_pnl),
                str(pos.liquidation_price) if pos.liquidation_price is not None else None,
                pos.stop_order_id,
                str(pos.stop_price) if pos.stop_price is not None else None,
                str(pos.highest_close) if pos.highest_close is not None else None,
                str(pos.lowest_close) if pos.lowest_close is not None else None,
                pos.entry_time,
                pos.updated_at or now,
            ),
        )
        self._conn.commit()

    def load_positions(self) -> dict[str, Position]:
        rows = self._conn.execute("SELECT * FROM positions").fetchall()
        out: dict[str, Position] = {}
        for row in rows:
            out[row["symbol"]] = Position(
                symbol=row["symbol"],
                side=PositionSide(row["side"]),
                quantity=_d(row["quantity"]),
                entry_price=_d(row["entry_price"]),
                mark_price=_d(row["mark_price"]),
                unrealized_pnl=_d(row["unrealized_pnl"]),
                liquidation_price=_d_opt(row["liquidation_price"]),
                stop_order_id=row["stop_order_id"],
                stop_price=_d_opt(row["stop_price"]),
                highest_close=_d_opt(row["highest_close"]),
                lowest_close=_d_opt(row["lowest_close"]),
                entry_time=row["entry_time"],
                updated_at=row["updated_at"],
            )
        return out

    def record_equity_snapshot(self, ts: int, state: AccountState, mode: str) -> None:
        self._conn.execute(
            """
            INSERT INTO equity_snapshots (ts, equity, peak_equity, drawdown, mode)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ts, str(state.equity), str(state.peak_equity), str(state.drawdown), mode),
        )
        self._conn.commit()

    def list_recent_orders(self, limit: int = 50) -> list[OrderRecord]:
        rows = self._conn.execute(
            "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [
            OrderRecord(
                client_order_id=row["client_order_id"],
                exchange_order_id=row["exchange_order_id"],
                symbol=row["symbol"],
                role=OrderRole(row["role"]),
                side=OrderSide(row["side"]),
                order_type=row["order_type"],
                status=OrderStatus(row["status"]),
                req_qty=_d(row["req_qty"]),
                filled_qty=_d(row["filled_qty"]),
                avg_price=_d(row["avg_price"]),
                stop_price=_d_opt(row["stop_price"]),
                raw_json=json.loads(row["raw_json"] or "{}"),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    def list_equity_snapshots(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT ts, equity, peak_equity, drawdown, mode FROM equity_snapshots ORDER BY ts DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        out = [
            {
                "ts": int(r["ts"]),
                "equity": float(_d(r["equity"])),
                "peak_equity": float(_d(r["peak_equity"])),
                "drawdown": float(_d(r["drawdown"])),
                "mode": str(r["mode"]),
            }
            for r in rows
        ]
        out.reverse()
        return out

