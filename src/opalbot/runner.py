"""Real-time trading event loop connecting market data, StrategyEngine, RiskManager, ExecutionEngine, Reconciler, and Telegram."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from decimal import Decimal
from typing import Any, Callable

from opalbot.config import AppConfig
from opalbot.exchange.base import ExchangeClient
from opalbot.exchange.binance import MAINNET_BASE_URL, TESTNET_BASE_URL
from opalbot.exchange.paper import PaperExchangeClient
from opalbot.execution import ExecutionEngine, make_client_order_id
from opalbot.market_data import fetch_recent_klines
from opalbot.models import (
    AccountState,
    Bar,
    DirectionMode,
    HaltPositionAction,
    OrderIntent,
    OrderRecord,
    OrderRole,
    OrderSide,
    OrderStatus,
    Position,
    PositionSide,
    SignalAction,
    SymbolRule,
    TradingMode,
)
from opalbot.notifier import TelegramNotifier
from opalbot.reconciler import Reconciler
from opalbot.risk import RiskManager
from opalbot.storage import StateStore
from opalbot.strategy import StrategyEngine

LOG = logging.getLogger("opalbot.runner")

KlineFetcher = Callable[[str, str, str, int], list[Bar]]


def default_symbol_rule(symbol: str, max_leverage: Decimal = Decimal("5")) -> SymbolRule:
    sym = symbol.upper()
    if sym == "BTCUSDT":
        return SymbolRule(
            symbol="BTCUSDT",
            status="TRADING",
            contract_type="PERPETUAL",
            base_asset="BTC",
            quote_asset="USDT",
            step_size=Decimal("0.001"),
            tick_size=Decimal("0.10"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("50"),
            max_leverage=max_leverage,
        )
    return SymbolRule(
        symbol=sym,
        status="TRADING",
        contract_type="PERPETUAL",
        base_asset=sym.replace("USDT", ""),
        quote_asset="USDT",
        step_size=Decimal("0.001"),
        tick_size=Decimal("0.01"),
        min_qty=Decimal("0.001"),
        min_notional=Decimal("20"),
        max_leverage=max_leverage,
    )


def _fmt_duration(ms: int) -> str:
    sec = max(0, ms // 1000)
    days, rem = divmod(sec, 86400)
    hrs, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hrs}h {mins}m"
    if hrs > 0:
        return f"{hrs}h {mins}m"
    return f"{mins}m"


class TradingRunner:
    """Orchestrates startup reconcile, indicator warmup, periodic kline polling, execution, and Telegram commands."""

    def __init__(
        self,
        cfg: AppConfig,
        exchange: ExchangeClient,
        store: StateStore,
        notifier: TelegramNotifier | None = None,
        market_base_url: str | None = None,
        kline_fetcher: KlineFetcher | None = None,
        poll_interval_sec: float = 15.0,
        reconcile_interval_sec: float = 300.0,
        snapshot_interval_sec: float = 300.0,
    ) -> None:
        self.cfg = cfg
        self.exchange = exchange
        self.store = store
        self.notifier = notifier
        self.market_base_url = (
            market_base_url
            or (TESTNET_BASE_URL if cfg.trading_mode == TradingMode.TESTNET else MAINNET_BASE_URL)
        ).rstrip("/")
        self._kline_fetcher: KlineFetcher = kline_fetcher or (
            lambda base, sym, iv, lim: fetch_recent_klines(base, sym, iv, limit=lim)
        )
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))
        self.reconcile_interval_sec = max(1.0, float(reconcile_interval_sec))
        self.snapshot_interval_sec = max(1.0, float(snapshot_interval_sec))

        self.risk = RiskManager(cfg.risk)
        self.execution = ExecutionEngine(
            exchange=exchange,
            store=store,
            cfg=cfg.execution,
            notify=self._notify,
        )
        self.reconciler = Reconciler(
            exchange=exchange,
            store=store,
            notify=self._notify,
        )
        self.rules: dict[str, SymbolRule] = {}
        self.strategy: StrategyEngine | None = None
        self._initialized = False
        self._last_reconcile_ms = 0
        self._last_snapshot_ms = 0
        self._seq = 0
        self._consecutive_errors = 0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _notify(self, msg: str) -> None:
        LOG.info("NOTIFY | %s", msg)
        if self.notifier is not None:
            try:
                self.notifier.send(msg)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Telegram send failed: %s", exc)

    async def _fetch_klines(self, symbol: str, interval: str, limit: int) -> list[Bar]:
        bars = await asyncio.to_thread(self._kline_fetcher, self.market_base_url, symbol, interval, limit)
        return sorted(bars, key=lambda b: b.close_time)

    async def initialize(self, now_ms: int | None = None) -> None:
        """Load exchange rules, set leverage/margin, reconcile state, and warm up indicators."""
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        symbols = self.cfg.enabled_symbols()

        # 1) Load symbol rules (seed verified defaults for PaperExchangeClient)
        if isinstance(self.exchange, PaperExchangeClient):
            seeded = {s: default_symbol_rule(s, self.cfg.risk.max_symbol_leverage) for s in symbols}
            self.exchange.set_rules(seeded)

        fetched_rules = await self.exchange.get_exchange_info(symbols)
        for sym in symbols:
            self.rules[sym] = fetched_rules.get(sym) or default_symbol_rule(sym, self.cfg.risk.max_symbol_leverage)

        # 2) Ensure isolated margin & capped leverage on exchange
        lev_int = max(1, int(self.cfg.risk.max_symbol_leverage))
        for sym in symbols:
            try:
                await self.exchange.set_leverage_and_margin_type(sym, lev_int, isolated=True)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("set_leverage_and_margin_type(%s, %dx) warning: %s", sym, lev_int, exc)

        # 3) Reconcile BEFORE allowing any strategy signals
        await self.reconciler.reconcile()
        self._last_reconcile_ms = ts_ms

        # 4) Sync account state & record initial equity snapshot
        acct = await self.sync_account_state(now_ms=ts_ms)
        self.store.record_equity_snapshot(ts_ms, acct, self.cfg.trading_mode.value)
        self._last_snapshot_ms = ts_ms

        # 5) Initialize StrategyEngine and warm up with closed historical bars only
        sym_cfgs = {s: self.cfg.symbols[s] for s in symbols}
        tick_sizes = {s: self.rules[s].tick_size for s in symbols}
        self.strategy = StrategyEngine(
            symbol_configs=sym_cfgs,
            exit_on_trend_flip=self.cfg.execution.exit_on_trend_flip,
            sl_update_min_ticks=self.cfg.execution.sl_update_min_ticks,
            tick_sizes=tick_sizes,
        )

        for sym in symbols:
            scfg = sym_cfgs[sym]
            lim_4h = max(scfg.ema_slow + 30, 300)
            lim_1h = max(scfg.donchian_n + 20, scfg.atr_n + 20, 120)
            bars_4h = await self._fetch_klines(sym, "4h", lim_4h)
            bars_1h = await self._fetch_klines(sym, "1h", lim_1h)

            closed_4h = [b for b in bars_4h if b.close_time <= ts_ms]
            closed_1h = [b for b in bars_1h if b.close_time <= ts_ms]

            for b in closed_4h:
                self.strategy.update_4h_bar(b)
            for b in closed_1h:
                self.strategy.warmup_1h_bar(b)

            if isinstance(self.exchange, PaperExchangeClient) and bars_1h:
                self.exchange.update_mark_price(sym, bars_1h[-1].close)

            LOG.info(
                "Warmup %s: 4h=%d (trend=%s) 1h=%d last_1h_close=%d",
                sym,
                len(closed_4h),
                self.strategy.get_trend(sym),
                len(closed_1h),
                self.strategy.get_last_1h_close_time(sym),
            )

        self._initialized = True

    async def sync_account_state(self, now_ms: int | None = None) -> AccountState:
        """Fetch live balances from exchange and merge with persisted HWM / halt / control flags."""
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        ex_st = await self.exchange.get_account_state()
        local_st = self.store.load_account_state()

        if local_st is None:
            merged = AccountState(
                equity=ex_st.equity,
                available_balance=ex_st.available_balance,
                used_margin=ex_st.used_margin,
                peak_equity=ex_st.equity,
                day_start_equity=ex_st.equity,
                day_start_date_utc=dt.datetime.fromtimestamp(ts_ms / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d"),
                direction_mode=self.cfg.direction_mode,
            )
        else:
            merged = AccountState(
                equity=ex_st.equity,
                available_balance=ex_st.available_balance,
                used_margin=ex_st.used_margin,
                peak_equity=local_st.peak_equity,
                day_start_equity=local_st.day_start_equity,
                day_start_date_utc=local_st.day_start_date_utc,
                halted=local_st.halted,
                halt_reason=local_st.halt_reason,
                halt_time=local_st.halt_time,
                paused=local_st.paused,
                direction_mode=local_st.direction_mode,
            )

        triggered, reason = self.risk.update_hwm_and_check_breakers(merged, now_ms=ts_ms)
        self.store.save_account_state(merged)

        if triggered:
            self._notify(f"[HWM HALT TRIGGERED] {reason}")
            if self.cfg.risk.halt_position_action == HaltPositionAction.FLATTEN_ALL:
                _, msg = await self.flatten_all(now_ms=ts_ms)
                self._notify(f"[HALT FLATTEN] {msg}")
        return merged

    async def flatten_position(
        self,
        symbol: str,
        now_ms: int | None = None,
        reason: str = "exit",
    ) -> tuple[bool, str]:
        """Execute a reduce-only MARKET exit for a single open position and cancel its resting algo SL."""
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        sym = symbol.upper()
        pos = self.store.load_positions().get(sym)
        if not pos or not pos.is_open:
            return False, f"{sym} 当前无活跃持仓"

        exit_side = OrderSide.SELL if pos.side == PositionSide.LONG else OrderSide.BUY
        cid = make_client_order_id("ex", sym, ts_ms, self._next_seq())
        intent = OrderIntent(
            client_order_id=cid,
            symbol=sym,
            role=OrderRole.EXIT,
            side=exit_side,
            order_type="MARKET",
            quantity=pos.quantity,
            reduce_only=True,
        )
        record = OrderRecord(
            client_order_id=cid,
            symbol=sym,
            role=OrderRole.EXIT,
            side=exit_side,
            order_type="MARKET",
            status=OrderStatus.CREATED,
            req_qty=pos.quantity,
            created_at=ts_ms,
            updated_at=ts_ms,
        )
        self.store.save_order(record)

        try:
            resp = await self.exchange.place_exit_order(intent)
        except Exception as exc:  # noqa: BLE001
            record.status = OrderStatus.ERROR
            record.raw_json = {"error": str(exc), "reason": reason}
            record.updated_at = int(time.time() * 1000)
            self.store.save_order(record)
            return False, f"{sym} 平仓失败: {exc}"

        if str(resp.get("status", "FILLED")).upper() == "REJECTED":
            record.status = OrderStatus.REJECTED
            record.raw_json = resp
            record.updated_at = int(time.time() * 1000)
            self.store.save_order(record)
            return False, f"{sym} 平仓被拒绝: {resp.get('msg', 'REJECTED')}"

        if pos.stop_order_id:
            try:
                await self.exchange.cancel_algo_order(sym, algo_id=pos.stop_order_id)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Cancel old SL %s warning: %s", pos.stop_order_id, exc)

        fill_px = Decimal(str(resp.get("avgPrice") or pos.mark_price or pos.entry_price))
        filled_qty = Decimal(str(resp.get("executedQty") or pos.quantity))
        record.exchange_order_id = str(resp.get("orderId", "")) or None
        record.status = OrderStatus.FILLED
        record.filled_qty = filled_qty
        record.avg_price = fill_px
        record.raw_json = resp
        record.updated_at = int(time.time() * 1000)
        self.store.save_order(record)

        recheck = self.store.load_positions().get(sym)
        if recheck and recheck.is_open:
            self.store.save_position(Position(symbol=sym, side=PositionSide.FLAT, updated_at=int(time.time() * 1000)))

        msg = f"{sym} 已市价平仓 ({pos.side.value} {filled_qty} @ {fill_px}, reason={reason})"
        return True, msg

    async def flatten_all(self, now_ms: int | None = None, reason: str = "flatten_all") -> tuple[bool, str]:
        open_pos = [p for p in self.store.load_positions().values() if p.is_open]
        if not open_pos:
            return True, "当前无活跃持仓"
        ok_msgs: list[str] = []
        err_msgs: list[str] = []
        for p in open_pos:
            ok, msg = await self.flatten_position(p.symbol, now_ms=now_ms, reason=reason)
            (ok_msgs if ok else err_msgs).append(msg)
        if err_msgs:
            return False, "；".join(err_msgs)
        return True, "；".join(ok_msgs)

    async def handle_telegram_command(
        self,
        chat_id: str | int,
        text: str,
        now_ms: int | None = None,
    ) -> str | None:
        """Process a single whitelisted Telegram admin command and return the reply text."""
        if self.notifier is None:
            return None
        parsed = self.notifier.parse_command(chat_id, text)
        if parsed is None:
            return None
        cmd, args = parsed
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        acct = await self.sync_account_state(now_ms=ts_ms)

        if cmd == "/help":
            reply = (
                "可用指令:\n"
                "/status - 查询账户与持仓状态\n"
                "/pause - 暂停新开仓\n"
                "/resume - 恢复新开仓\n"
                "/dir <BOTH|LONG_ONLY|SHORT_ONLY> [SYMBOL] - 切换方向\n"
                "/flatten <SYMBOL|ALL> CONFIRM - 手动市价平仓\n"
                "/reset_halt CONFIRM - 人工解除 HWM 熔断"
            )
        elif cmd == "/status":
            positions = [p for p in self.store.load_positions().values() if p.is_open]
            lines = [
                f"Equity: {acct.equity:.2f} USDT (Peak: {acct.peak_equity:.2f})",
                f"DD: {acct.drawdown * 100:.2f}% | DailyLoss: {acct.daily_loss_ratio * 100:.2f}%",
                f"Paused: {acct.paused} | Halted: {acct.halted}" + (f" ({acct.halt_reason})" if acct.halted else ""),
            ]
            if positions:
                for p in positions:
                    hold = _fmt_duration(ts_ms - p.entry_time) if p.entry_time else "-"
                    lines.append(
                        f"POS {p.symbol} {p.side.value} qty={p.quantity} "
                        f"entry={p.entry_price} mark={p.mark_price} sl={p.stop_price} "
                        f"uPnL={p.unrealized_pnl:+.2f} hold={hold}"
                    )
            else:
                lines.append("Positions: FLAT")
            locked = [s for s in self.cfg.enabled_symbols() if self.store.is_symbol_locked(s)[0]]
            if locked:
                lines.append(f"Locked: {', '.join(locked)}")
            reply = "\n".join(lines)
        elif cmd == "/pause":
            acct.paused = True
            self.store.save_account_state(acct)
            reply = "已暂停新开仓信号（已有持仓止损继续生效）"
        elif cmd == "/resume":
            acct.paused = False
            self.store.save_account_state(acct)
            reply = "已恢复新开仓信号"
        elif cmd == "/dir":
            if not args:
                reply = "用法: /dir <BOTH|LONG_ONLY|SHORT_ONLY> [SYMBOL]"
            else:
                raw_mode = args[0].upper()
                if raw_mode not in DirectionMode.__members__:
                    reply = f"无效方向模式: {raw_mode}（可选 BOTH / LONG_ONLY / SHORT_ONLY）"
                else:
                    mode = DirectionMode(raw_mode)
                    if len(args) >= 2:
                        sym = args[1].upper()
                        self.store.set_symbol_direction_override(sym, mode)
                        reply = f"{sym} 独立方向已切换为 {mode.value}"
                    else:
                        acct.direction_mode = mode
                        self.store.save_account_state(acct)
                        reply = f"全局交易方向已切换为 {mode.value}"
        elif cmd == "/reset_halt":
            confirm = args[0] if args else ""
            if self.risk.reset_halt(acct, confirm):
                self.store.save_account_state(acct)
                reply = f"HWM 熔断已复位，新峰值基准: {acct.peak_equity:.2f} USDT"
            else:
                reply = "熔断复位失败：请发送 /reset_halt CONFIRM"
        elif cmd == "/flatten":
            if len(args) < 2 or args[1] != "CONFIRM":
                reply = "二次确认失败：请发送 /flatten <SYMBOL|ALL> CONFIRM"
            else:
                target = args[0].upper()
                if target == "ALL":
                    _, msg = await self.flatten_all(now_ms=ts_ms, reason="telegram_flatten_all")
                    reply = msg
                else:
                    _, msg = await self.flatten_position(target, now_ms=ts_ms, reason="telegram_flatten")
                    reply = msg
                await self.sync_account_state(now_ms=ts_ms)
        else:
            reply = f"未知指令: {cmd}（发送 /help 查看可用指令）"

        self._notify(reply)
        return reply

    async def poll_telegram_commands(self, now_ms: int | None = None) -> int:
        if self.notifier is None or not self.notifier.enabled:
            return 0
        updates = await asyncio.to_thread(self.notifier.poll_updates, 0)
        handled = 0
        for upd in updates:
            msg = upd.get("message") or {}
            chat_id = msg.get("chat", {}).get("id")
            text = msg.get("text", "")
            if chat_id is None or not text:
                continue
            res = await self.handle_telegram_command(chat_id, text, now_ms=now_ms)
            if res is not None:
                handled += 1
        return handled

    async def _process_1h_bar(self, sym: str, bar: Bar, acct: AccountState, now_ms: int) -> SignalAction:
        assert self.strategy is not None
        scfg = self.cfg.symbols[sym]
        rule = self.rules[sym]
        positions = self.store.load_positions()
        pos = positions.get(sym, Position(symbol=sym))

        db_override = self.store.get_symbol_direction_override(sym)
        eff_dir = db_override or scfg.direction_override or acct.direction_mode

        sig = self.strategy.on_1h_bar(bar, pos, eff_dir)

        if sig.action == SignalAction.HOLD:
            if pos.is_open:
                pos.updated_at = now_ms
                self.store.save_position(pos)
            return sig.action

        if sig.action == SignalAction.UPDATE_SL and sig.proposed_sl is not None:
            self.store.save_position(pos)
            updated = await self.execution.replace_trailing_sl(
                position=pos,
                new_stop_price=sig.proposed_sl,
                tick_size=rule.tick_size,
                bar_ts=bar.close_time,
            )
            if updated:
                LOG.info("Updated trailing SL %s -> %s", sym, pos.stop_price)
            return sig.action

        if sig.action == SignalAction.EXIT:
            ok, msg = await self.flatten_position(sym, now_ms=now_ms, reason=sig.reason)
            self._notify(f"[SIGNAL EXIT] {msg}" if ok else f"[SIGNAL EXIT FAIL] {msg}")
            await self.sync_account_state(now_ms=now_ms)
            return sig.action

        if sig.action in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
            locked, lock_reason = self.store.is_symbol_locked(sym)
            open_positions = [p for p in self.store.load_positions().values() if p.is_open]
            decision = self.risk.evaluate_entry(
                signal=sig,
                rule=rule,
                account=acct,
                open_positions=open_positions,
                symbol_locked=locked,
                lock_reason=lock_reason,
            )
            if not decision.approved:
                LOG.info(
                    "Entry rejected %s %s: %s (reason=%s)",
                    sym,
                    sig.action.value,
                    decision.reject_reason,
                    sig.reason,
                )
                return sig.action

            side = PositionSide.LONG if sig.action == SignalAction.ENTER_LONG else PositionSide.SHORT
            assert sig.proposed_sl is not None
            await self.execution.execute_entry_with_sl(
                symbol=sym,
                side=side,
                quantity=decision.quantity,
                entry_price=sig.ref_price,
                stop_price=sig.proposed_sl,
                tick_size=rule.tick_size,
                bar_ts=bar.close_time,
            )
            await self.sync_account_state(now_ms=now_ms)
            return sig.action

        return sig.action

    async def step_once(self, now_ms: int | None = None) -> dict[str, Any]:
        """Execute one full polling cycle: Telegram commands, account sync, klines, signals, reconcile, snapshot."""
        if not self._initialized:
            await self.initialize(now_ms=now_ms)

        assert self.strategy is not None
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        summary: dict[str, Any] = {
            "bars_4h": 0,
            "bars_1h": 0,
            "signals": [],
            "commands": 0,
            "reconciled": False,
            "sl_triggered": 0,
        }

        # 1) Telegram admin commands
        summary["commands"] = await self.poll_telegram_commands(now_ms=ts_ms)

        # 2) Sync live account state & HWM breakers
        acct = await self.sync_account_state(now_ms=ts_ms)

        # 3) Periodic exchange reconciliation
        if ts_ms - self._last_reconcile_ms >= int(self.reconcile_interval_sec * 1000):
            await self.reconciler.reconcile()
            self._last_reconcile_ms = ts_ms
            summary["reconciled"] = True
            acct = await self.sync_account_state(now_ms=ts_ms)

        # 4) Poll market data & evaluate closed 4H / 1H bars per symbol
        for sym in self.cfg.enabled_symbols():
            bars_4h = await self._fetch_klines(sym, "4h", 5)
            bars_1h = await self._fetch_klines(sym, "1h", 5)

            # Paper simulator: update mark price & check resting stop-loss triggers
            if isinstance(self.exchange, PaperExchangeClient) and bars_1h:
                triggered_algos = self.exchange.update_mark_price(sym, bars_1h[-1].close)
                if triggered_algos:
                    summary["sl_triggered"] += len(triggered_algos)
                    for ao in triggered_algos:
                        self._notify(
                            f"[PAPER SL TRIGGERED] {sym} trigger={ao.get('triggerPrice')} mark={bars_1h[-1].close}"
                        )
                    acct = await self.sync_account_state(now_ms=ts_ms)

            # Closed 4H bars
            last_4h = self.strategy.get_last_4h_close_time(sym)
            for b4 in bars_4h:
                if b4.close_time <= ts_ms and b4.close_time > last_4h:
                    trend = self.strategy.update_4h_bar(b4)
                    last_4h = b4.close_time
                    summary["bars_4h"] += 1
                    LOG.info("Closed 4H %s close=%s trend=%s", sym, b4.close, trend)

            # Closed 1H bars
            last_1h = self.strategy.get_last_1h_close_time(sym)
            for b1 in bars_1h:
                if b1.close_time <= ts_ms and b1.close_time > last_1h:
                    action = await self._process_1h_bar(sym, b1, acct, ts_ms)
                    last_1h = b1.close_time
                    summary["bars_1h"] += 1
                    summary["signals"].append((sym, action.value))
                    acct = await self.sync_account_state(now_ms=ts_ms)

        # 5) Periodic or bar-close equity snapshot
        if summary["bars_1h"] > 0 or (ts_ms - self._last_snapshot_ms >= int(self.snapshot_interval_sec * 1000)):
            self.store.record_equity_snapshot(ts_ms, acct, self.cfg.trading_mode.value)
            self._last_snapshot_ms = ts_ms

        return summary

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """Initialize and run the real-time event loop until cancelled or stop_event is set."""
        if not self._initialized:
            await self.initialize()

        while True:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                await self.step_once()
                self._consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._consecutive_errors += 1
                LOG.exception("Event loop tick error (%d): %s", self._consecutive_errors, exc)
                if self._consecutive_errors in (1, 5, 20):
                    self._notify(f"[LOOP ERROR x{self._consecutive_errors}] {exc}")

            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval_sec)
                    break
                except asyncio.TimeoutError:
                    continue
            else:
                await asyncio.sleep(self.poll_interval_sec)
