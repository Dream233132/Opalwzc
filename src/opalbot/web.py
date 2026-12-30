"""Zero-dependency Web Console HTTP server and JSON API for opalbot."""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import logging
import mimetypes
import threading
import time
import urllib.parse
from decimal import Decimal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from opalbot.backtest import BacktestEngine
from opalbot.config import AppConfig
from opalbot.exchange.base import ExchangeClient
from opalbot.execution import make_client_order_id
from opalbot.indicators import donchian_prev
from opalbot.market_data import fetch_recent_klines, load_bars_csv, load_funding_csv
from opalbot.models import (
    AccountState,
    DirectionMode,
    OrderIntent,
    OrderRecord,
    OrderRole,
    OrderSide,
    OrderStatus,
    Position,
    PositionSide,
    SymbolRule,
)
from opalbot.risk import RiskManager
from opalbot.storage import StateStore

LOG = logging.getLogger("opalbot.web")
STATIC_DIR = Path(__file__).resolve().parent / "static"

DEFAULT_RULES: dict[str, SymbolRule] = {
    "BTCUSDT": SymbolRule(
        symbol="BTCUSDT",
        status="TRADING",
        contract_type="PERPETUAL",
        base_asset="BTC",
        quote_asset="USDT",
        step_size=Decimal("0.001"),
        tick_size=Decimal("0.10"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("50"),
        max_leverage=Decimal("5"),
    ),
    "ETHUSDT": SymbolRule(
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
    ),
}


class WebDashboardContext:
    """Thread-safe state facade connecting HTTP handlers to StateStore, RiskManager, ExchangeClient, and BacktestEngine."""

    def __init__(
        self,
        cfg: AppConfig,
        store: StateStore,
        data_dir: str | Path = "data",
        exchange: ExchangeClient | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.data_dir = Path(data_dir)
        self.exchange = exchange
        self.loop = loop
        self.risk = RiskManager(cfg.risk)
        self._lock = threading.Lock()
        self._seq = 0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _run_coro(self, coro: Any) -> Any:
        if self.loop is not None and self.loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
            return fut.result(timeout=15)
        return asyncio.run(coro)

    def ensure_account_state(self) -> AccountState:
        st = self.store.load_account_state()
        if st is None:
            today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            init_eq = self.cfg.paper_initial_equity
            st = AccountState(
                equity=init_eq,
                available_balance=init_eq,
                used_margin=Decimal("0"),
                peak_equity=init_eq,
                day_start_equity=init_eq,
                day_start_date_utc=today,
                direction_mode=self.cfg.direction_mode,
            )
            self.store.save_account_state(st)
        return st

    def get_status_payload(self) -> dict[str, Any]:
        with self._lock:
            now_ms = int(time.time() * 1000)
            st = self.ensure_account_state()
            positions = self.store.load_positions()
            snapshots = self.store.list_equity_snapshots(limit=180)
            symbols_info = []
            for sym, scfg in self.cfg.symbols.items():
                locked, lock_reason = self.store.is_symbol_locked(sym)
                db_override = self.store.get_symbol_direction_override(sym)
                eff_dir = db_override or scfg.direction_override or st.direction_mode
                rule = DEFAULT_RULES.get(sym)
                symbols_info.append(
                    {
                        "symbol": sym,
                        "enabled": scfg.enabled,
                        "effective_direction": eff_dir.value,
                        "direction_override": (db_override or scfg.direction_override).value
                        if (db_override or scfg.direction_override)
                        else None,
                        "locked": locked,
                        "lock_reason": lock_reason,
                        "ema_fast": scfg.ema_fast,
                        "ema_slow": scfg.ema_slow,
                        "donchian_n": scfg.donchian_n,
                        "atr_n": scfg.atr_n,
                        "k_init": float(scfg.k_init),
                        "k_trail": float(scfg.k_trail),
                        "tick_size": float(rule.tick_size) if rule else 0.01,
                        "step_size": float(rule.step_size) if rule else 0.001,
                        "min_notional": float(rule.min_notional) if rule else 20.0,
                    }
                )

            open_pos_list = []
            total_open_notional = Decimal("0")
            total_open_risk = Decimal("0")
            for sym, p in positions.items():
                if p.is_open:
                    total_open_notional += p.notional
                    total_open_risk += p.open_risk()
                holding_ms = max(0, now_ms - p.entry_time) if (p.is_open and p.entry_time) else 0
                open_pos_list.append(
                    {
                        "symbol": p.symbol,
                        "side": p.side.value,
                        "is_open": p.is_open,
                        "quantity": float(p.quantity),
                        "entry_price": float(p.entry_price),
                        "mark_price": float(p.mark_price),
                        "unrealized_pnl": float(p.unrealized_pnl),
                        "stop_price": float(p.stop_price) if p.stop_price is not None else None,
                        "stop_order_id": p.stop_order_id,
                        "notional": float(p.notional),
                        "open_risk": float(p.open_risk()),
                        "entry_time": p.entry_time,
                        "holding_ms": holding_ms,
                        "updated_at": p.updated_at,
                    }
                )

            return {
                "server_time_ms": now_ms,
                "trading_mode": self.cfg.trading_mode.value,
                "account": {
                    "equity": float(st.equity),
                    "available_balance": float(st.available_balance),
                    "used_margin": float(st.used_margin),
                    "peak_equity": float(st.peak_equity),
                    "day_start_equity": float(st.day_start_equity),
                    "day_start_date_utc": st.day_start_date_utc,
                    "drawdown_pct": round(float(st.drawdown) * 100, 3),
                    "daily_loss_pct": round(float(st.daily_loss_ratio) * 100, 3),
                    "halted": st.halted,
                    "halt_reason": st.halt_reason,
                    "halt_time": st.halt_time,
                    "paused": st.paused,
                    "direction_mode": st.direction_mode.value,
                    "total_open_notional": float(total_open_notional),
                    "total_open_risk": float(total_open_risk),
                },
                "risk_limits": {
                    "risk_per_trade_pct": round(float(self.cfg.risk.risk_per_trade) * 100, 2),
                    "max_symbol_leverage": float(self.cfg.risk.max_symbol_leverage),
                    "max_total_leverage": float(self.cfg.risk.max_total_leverage),
                    "max_margin_usage_pct": round(float(self.cfg.risk.max_margin_usage_ratio) * 100, 1),
                    "max_portfolio_open_risk_pct": round(float(self.cfg.risk.max_portfolio_open_risk) * 100, 1),
                    "max_drawdown_halt_pct": round(float(self.cfg.risk.max_drawdown_halt) * 100, 1),
                    "daily_loss_limit_pct": round(float(self.cfg.risk.daily_loss_limit) * 100, 1),
                    "halt_position_action": self.cfg.risk.halt_position_action.value,
                },
                "execution": {
                    "entry_order_type": self.cfg.execution.entry_order_type,
                    "order_timeout_sec": self.cfg.execution.order_timeout_sec,
                    "sl_trigger_source": self.cfg.execution.sl_trigger_source.value,
                    "exit_on_trend_flip": self.cfg.execution.exit_on_trend_flip,
                },
                "symbols": symbols_info,
                "positions": open_pos_list,
                "snapshots": snapshots,
            }

    def get_orders_payload(self, limit: int = 50) -> dict[str, Any]:
        with self._lock:
            orders = self.store.list_recent_orders(limit=limit)
            return {
                "orders": [
                    {
                        "client_order_id": o.client_order_id,
                        "exchange_order_id": o.exchange_order_id,
                        "symbol": o.symbol,
                        "role": o.role.value,
                        "side": o.side.value,
                        "order_type": o.order_type,
                        "status": o.status.value,
                        "req_qty": float(o.req_qty),
                        "filled_qty": float(o.filled_qty),
                        "avg_price": float(o.avg_price),
                        "stop_price": float(o.stop_price) if o.stop_price is not None else None,
                        "created_at": o.created_at,
                        "updated_at": o.updated_at,
                    }
                    for o in orders
                ]
            }

    def get_klines_payload(self, symbol: str, interval: str = "1h", limit: int = 96) -> dict[str, Any]:
        sym = symbol.upper()
        iv = interval if interval in ("1h", "4h") else "1h"
        lim = max(25, min(int(limit), 240))
        csv_path = self.data_dir / f"{sym}_{iv}.csv"
        source = "local_csv"
        if csv_path.exists():
            bars = load_bars_csv(csv_path, sym, iv)[-lim:]
        else:
            source = "binance_rest"
            bars = fetch_recent_klines("https://fapi.binance.com", sym, iv, limit=lim)

        scfg = self.cfg.symbols.get(sym)
        dc_n = scfg.donchian_n if scfg else 72
        highs = [b.high for b in bars]
        lows = [b.low for b in bars]
        items = []
        for idx, b in enumerate(bars):
            dc = donchian_prev(highs[: idx + 1], lows[: idx + 1], dc_n)
            items.append(
                {
                    "open_time": b.open_time,
                    "close_time": b.close_time,
                    "open": float(b.open),
                    "high": float(b.high),
                    "low": float(b.low),
                    "close": float(b.close),
                    "volume": float(b.volume),
                    "dc_high": float(dc[0]) if dc else None,
                    "dc_low": float(dc[1]) if dc else None,
                }
            )
        return {"symbol": sym, "interval": iv, "source": source, "donchian_n": dc_n, "bars": items}

    def _close_single_position_locked(self, pos: Position) -> tuple[bool, str]:
        now_ms = int(time.time() * 1000)
        exit_side = OrderSide.SELL if pos.side == PositionSide.LONG else OrderSide.BUY
        cid = make_client_order_id("mc", pos.symbol, now_ms, self._next_seq())
        intent = OrderIntent(
            client_order_id=cid,
            symbol=pos.symbol,
            role=OrderRole.EXIT,
            side=exit_side,
            order_type="MARKET",
            quantity=pos.quantity,
            reduce_only=True,
        )
        record = OrderRecord(
            client_order_id=cid,
            symbol=pos.symbol,
            role=OrderRole.EXIT,
            side=exit_side,
            order_type="MARKET",
            status=OrderStatus.CREATED,
            req_qty=pos.quantity,
            created_at=now_ms,
            updated_at=now_ms,
        )
        self.store.save_order(record)

        if self.exchange is not None:
            async def _do_exchange_close() -> dict[str, Any]:
                resp = await self.exchange.place_exit_order(intent)  # type: ignore[union-attr]
                if pos.stop_order_id:
                    try:
                        await self.exchange.cancel_algo_order(pos.symbol, algo_id=pos.stop_order_id)  # type: ignore[union-attr]
                    except Exception as exc:  # noqa: BLE001
                        LOG.warning("Cancel old SL algo %s warning: %s", pos.stop_order_id, exc)
                return resp

            try:
                resp = self._run_coro(_do_exchange_close())
            except Exception as exc:  # noqa: BLE001
                record.status = OrderStatus.ERROR
                record.raw_json = {"error": str(exc)}
                record.updated_at = int(time.time() * 1000)
                self.store.save_order(record)
                return False, f"{pos.symbol} 手动平仓失败: {exc}"

            status_str = str(resp.get("status", "FILLED")).upper()
            if status_str == "REJECTED":
                record.status = OrderStatus.REJECTED
                record.raw_json = resp
                record.updated_at = int(time.time() * 1000)
                self.store.save_order(record)
                return False, f"{pos.symbol} 平仓被拒绝: {resp.get('msg', 'REJECTED')}"

            fill_px = Decimal(str(resp.get("avgPrice") or pos.mark_price or pos.entry_price))
            filled_qty = Decimal(str(resp.get("executedQty") or pos.quantity))
            record.exchange_order_id = str(resp.get("orderId", "")) or None
            record.status = OrderStatus.FILLED
            record.filled_qty = filled_qty
            record.avg_price = fill_px
            record.raw_json = resp
            record.updated_at = int(time.time() * 1000)
            self.store.save_order(record)

            # Ensure SQLite position is marked FLAT (PaperExchangeClient also flattens internally)
            recheck = self.store.load_positions().get(pos.symbol)
            if recheck and recheck.is_open:
                self.store.save_position(
                    Position(symbol=pos.symbol, side=PositionSide.FLAT, updated_at=int(time.time() * 1000))
                )
            return True, f"{pos.symbol} 已手动市价平仓 ({pos.side.value} {filled_qty} @ {fill_px:.2f})"

        # Local DB-only fallback (when WebDashboardContext runs without attached ExchangeClient)
        fill_px = pos.mark_price if pos.mark_price > 0 else pos.entry_price
        gross = (
            (fill_px - pos.entry_price) * pos.quantity
            if pos.side == PositionSide.LONG
            else (pos.entry_price - fill_px) * pos.quantity
        )
        fee = pos.quantity * fill_px * Decimal("0.0005")
        net = gross - fee

        st = self.ensure_account_state()
        st.equity += net
        margin_rel = (pos.quantity * pos.entry_price) / self.cfg.risk.max_symbol_leverage
        st.used_margin = max(Decimal("0"), st.used_margin - margin_rel)
        st.available_balance = st.equity - st.used_margin
        self.risk.update_hwm_and_check_breakers(st, now_ms=now_ms)
        self.store.save_account_state(st)

        record.status = OrderStatus.FILLED
        record.filled_qty = pos.quantity
        record.avg_price = fill_px
        record.raw_json = {"source": "manual_local_close", "net_pnl": str(net)}
        record.updated_at = now_ms
        self.store.save_order(record)

        self.store.save_position(Position(symbol=pos.symbol, side=PositionSide.FLAT, updated_at=now_ms))
        return True, f"{pos.symbol} 已手动平仓 ({pos.side.value} {pos.quantity} @ {fill_px:.2f}, 净盈亏 {net:+.2f} USDT)"

    def handle_control(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        action = str(body.get("action", "")).strip().lower()
        with self._lock:
            st = self.ensure_account_state()
            if action == "pause":
                st.paused = True
                self.store.save_account_state(st)
                return 200, {"ok": True, "message": "已暂停新开仓信号（已有持仓止损继续生效）"}
            if action == "resume":
                st.paused = False
                self.store.save_account_state(st)
                return 200, {"ok": True, "message": "已恢复新开仓信号监控"}
            if action == "set_direction":
                raw_dir = body.get("direction_mode")
                sym = body.get("symbol")
                if sym:
                    sym_u = str(sym).upper()
                    if raw_dir in (None, "", "INHERIT"):
                        self.store.set_symbol_direction_override(sym_u, None)
                        return 200, {"ok": True, "message": f"{sym_u} 已恢复跟随全局方向 ({st.direction_mode.value})"}
                    mode = DirectionMode(str(raw_dir).upper())
                    self.store.set_symbol_direction_override(sym_u, mode)
                    return 200, {"ok": True, "message": f"{sym_u} 独立方向已切换为 {mode.value}"}
                mode = DirectionMode(str(raw_dir).upper())
                st.direction_mode = mode
                self.store.save_account_state(st)
                return 200, {"ok": True, "message": f"全局交易方向已切换为 {mode.value}"}
            if action == "unlock_symbol":
                sym_u = str(body.get("symbol", "")).upper()
                if not sym_u:
                    return 400, {"ok": False, "error": "缺少 symbol 参数"}
                self.store.set_symbol_lock(sym_u, False, None)
                return 200, {"ok": True, "message": f"{sym_u} 异常锁定已人工解除"}
            if action == "close_position":
                sym_u = str(body.get("symbol", "")).upper()
                if not sym_u:
                    return 400, {"ok": False, "error": "缺少 symbol 参数"}
                pos = self.store.load_positions().get(sym_u)
                if not pos or not pos.is_open:
                    return 400, {"ok": False, "error": f"{sym_u} 当前无活跃持仓可平"}
                ok, msg = self._close_single_position_locked(pos)
                return (200, {"ok": True, "message": msg}) if ok else (500, {"ok": False, "error": msg})
            if action == "flatten_all":
                open_positions = [p for p in self.store.load_positions().values() if p.is_open]
                if not open_positions:
                    return 200, {"ok": True, "message": "当前无任何活跃持仓"}
                msgs = []
                errors = []
                for p in open_positions:
                    ok, msg = self._close_single_position_locked(p)
                    if ok:
                        msgs.append(msg)
                    else:
                        errors.append(msg)
                if errors:
                    return 500, {"ok": False, "error": "；".join(errors)}
                return 200, {"ok": True, "message": f"已完成一键全平（共 {len(msgs)} 笔）：" + "；".join(msgs)}
            if action == "reset_halt":
                confirm = str(body.get("confirm", "")).strip()
                if not self.risk.reset_halt(st, confirm):
                    return 400, {"ok": False, "error": "熔断复位失败：必须输入大写 CONFIRM 确认交易所持仓已核查"}
                self.store.save_account_state(st)
                return 200, {"ok": True, "message": f"HWM 熔断已人工复位，新净值峰值基准重置为 {st.peak_equity} USDT"}
            return 400, {"ok": False, "error": f"未知操作类型: {action}"}

    def run_backtest(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        sym = str(body.get("symbol", "ETHUSDT")).upper()
        p1 = self.data_dir / f"{sym}_1h.csv"
        p4 = self.data_dir / f"{sym}_4h.csv"
        pf = self.data_dir / f"{sym}_funding.csv"
        if not p1.exists() or not p4.exists():
            return 400, {
                "ok": False,
                "error": f"未找到 {sym} 本地历史数据 ({self.data_dir})，请先运行 scripts/download_klines.py",
            }

        days = max(30, min(int(body.get("days", 365)), 1500))
        init_eq = Decimal(str(body.get("initial_equity", "10000")))
        risk_pt = Decimal(str(body.get("risk_per_trade", self.cfg.risk.risk_per_trade)))
        dd_halt = Decimal(str(body.get("max_drawdown_halt", self.cfg.risk.max_drawdown_halt)))
        base_sc = self.cfg.symbols.get(sym)
        dc_n = max(5, min(int(body.get("donchian_n", base_sc.donchian_n if base_sc else 72)), 200))
        ema_f = max(5, min(int(body.get("ema_fast", base_sc.ema_fast if base_sc else 60)), 200))
        ema_s = max(ema_f + 5, min(int(body.get("ema_slow", base_sc.ema_slow if base_sc else 240)), 500))
        k_init = Decimal(str(body.get("k_init", base_sc.k_init if base_sc else "2.0")))
        k_trail = Decimal(str(body.get("k_trail", base_sc.k_trail if base_sc else "3.6")))
        dmode = DirectionMode(str(body.get("direction_mode", "BOTH")).upper())

        sim_cfg = copy.deepcopy(self.cfg)
        object.__setattr__(sim_cfg.risk, "risk_per_trade", risk_pt)
        object.__setattr__(sim_cfg.risk, "max_drawdown_halt", dd_halt)
        if sym in sim_cfg.symbols:
            sc = sim_cfg.symbols[sym]
            object.__setattr__(sc, "donchian_n", dc_n)
            object.__setattr__(sc, "ema_fast", ema_f)
            object.__setattr__(sc, "ema_slow", ema_s)
            object.__setattr__(sc, "k_init", k_init)
            object.__setattr__(sc, "k_trail", k_trail)

        bars_1h = load_bars_csv(p1, sym, "1h")
        bars_4h = load_bars_csv(p4, sym, "4h")
        funding = load_funding_csv(pf, sym)
        if not bars_1h:
            return 400, {"ok": False, "error": f"{sym} 1H K线数据为空"}

        cutoff_ms = bars_1h[-1].open_time - days * 86_400_000
        win_1h = [b for b in bars_1h if b.open_time >= cutoff_ms]
        prior_1h = [b for b in bars_1h if b.open_time < cutoff_ms]
        win_4h = [b for b in bars_4h if b.open_time >= cutoff_ms - (ema_s + 50) * 14_400_000]
        win_fd = [f for f in funding if f.funding_time >= cutoff_ms]

        rule = DEFAULT_RULES.get(sym, DEFAULT_RULES["BTCUSDT"])
        engine = BacktestEngine(sim_cfg, rule, initial_equity=init_eq)
        for wb in prior_1h[-(dc_n + 30) :]:
            engine.strategy.warmup_1h_bar(wb)

        res = engine.run(win_1h, win_4h, win_fd, direction_mode=dmode)
        step = max(1, len(res.equity_curve) // 180)
        sampled_curve = []
        peak_running = float(init_eq)
        for ts, eq_dec in res.equity_curve[::step]:
            eq_f = round(float(eq_dec), 2)
            peak_running = max(peak_running, eq_f)
            dd_f = round(((peak_running - eq_f) / peak_running) * 100, 2) if peak_running > 0 else 0.0
            sampled_curve.append({"ts": ts, "equity": eq_f, "drawdown_pct": dd_f})
        if res.equity_curve and sampled_curve[-1]["ts"] != res.equity_curve[-1][0]:
            last_ts, last_eq_d = res.equity_curve[-1]
            eq_f = round(float(last_eq_d), 2)
            peak_running = max(peak_running, eq_f)
            dd_f = round(((peak_running - eq_f) / peak_running) * 100, 2) if peak_running > 0 else 0.0
            sampled_curve.append({"ts": last_ts, "equity": eq_f, "drawdown_pct": dd_f})

        gross_pnl = sum((t.gross_pnl for t in res.trades), Decimal("0"))
        return 200, {
            "ok": True,
            "result": {
                "symbol": sym,
                "days": days,
                "direction_mode": dmode.value,
                "initial_equity": float(res.initial_equity),
                "final_equity": round(float(res.final_equity), 2),
                "total_return_pct": round(float(res.total_return) * 100, 2),
                "annualized_return_pct": round(res.annualized_return * 100, 2),
                "sharpe_ratio": round(res.sharpe_ratio, 2),
                "max_drawdown_pct": round(float(res.max_drawdown) * 100, 2),
                "calmar_ratio": round(res.calmar_ratio, 2),
                "win_rate_pct": round(res.win_rate * 100, 1),
                "profit_factor": round(res.profit_factor, 2) if res.profit_factor != float("inf") else 99.0,
                "trade_count": res.trade_count,
                "max_consecutive_losses": res.max_consecutive_losses,
                "gross_pnl": round(float(gross_pnl), 2),
                "total_fees": round(float(res.total_fees), 2),
                "total_funding_pnl": round(float(res.total_funding_pnl), 2),
                "halted": res.halted,
                "halt_reason": res.halt_reason,
                "equity_curve": sampled_curve,
                "trades": [
                    {
                        "side": t.side.value,
                        "entry_time": t.entry_time,
                        "exit_time": t.exit_time,
                        "holding_ms": max(0, t.exit_time - t.entry_time),
                        "entry_price": round(float(t.entry_price), 2),
                        "exit_price": round(float(t.exit_price), 2),
                        "quantity": float(t.quantity),
                        "gross_pnl": round(float(t.gross_pnl), 2),
                        "fees": round(float(t.fees), 2),
                        "funding_pnl": round(float(t.funding_pnl), 2),
                        "net_pnl": round(float(t.net_pnl), 2),
                        "exit_reason": t.exit_reason,
                    }
                    for t in res.trades[-50:]
                ],
            },
        }


def make_http_handler(ctx: WebDashboardContext) -> type[BaseHTTPRequestHandler]:
    class OpalbotRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.debug("HTTP %s - " + fmt, self.address_string(), *args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (STATIC_DIR / clean).resolve()
            if not str(target).startswith(str(STATIC_DIR)) or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            content = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if parsed.path == "/api/status":
                    self._send_json(200, ctx.get_status_payload())
                elif parsed.path == "/api/orders":
                    limit = int(qs.get("limit", ["50"])[0])
                    self._send_json(200, ctx.get_orders_payload(limit=limit))
                elif parsed.path == "/api/klines":
                    sym = qs.get("symbol", ["BTCUSDT"])[0]
                    iv = qs.get("interval", ["1h"])[0]
                    lim = int(qs.get("limit", ["96"])[0])
                    self._send_json(200, ctx.get_klines_payload(sym, iv, lim))
                else:
                    self._serve_static(parsed.path)
            except Exception as exc:  # noqa: BLE001
                LOG.exception("GET %s failed", self.path)
                self._send_json(500, {"ok": False, "error": str(exc)})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8") or "{}")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                return

            try:
                if parsed.path == "/api/control":
                    code, resp = ctx.handle_control(body)
                    self._send_json(code, resp)
                elif parsed.path == "/api/backtest":
                    code, resp = ctx.run_backtest(body)
                    self._send_json(code, resp)
                else:
                    self._send_json(404, {"ok": False, "error": "Unknown API endpoint"})
            except Exception as exc:  # noqa: BLE001
                LOG.exception("POST %s failed", self.path)
                self._send_json(500, {"ok": False, "error": str(exc)})

    return OpalbotRequestHandler


def start_web_server(
    ctx: WebDashboardContext,
    host: str = "127.0.0.1",
    port: int = 8080,
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    """Start ThreadingHTTPServer in a daemon thread and return (server, thread)."""
    server = ThreadingHTTPServer((host, port), make_http_handler(ctx))
    thread = threading.Thread(target=server.serve_forever, name="opalbot-web", daemon=True)
    thread.start()
    bound_host, bound_port = server.server_address[:2]
    LOG.info("Opalbot Web Console listening on http://%s:%s", bound_host, bound_port)
    return server, thread
