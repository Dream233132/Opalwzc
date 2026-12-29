"""Conservative event-driven backtest engine reusing StrategyEngine and RiskManager.

Key realism rules:
- Signal generated on closed 1H bar executes at NEXT 1H bar open + slippage.
- Real historical funding rates settled when funding_time falls in holding window.
- Intra-bar conservative ordering: stop-loss is checked FIRST before favorable
  extremes or trailing-stop ratchet updates on the same bar.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal

from opalbot.config import AppConfig
from opalbot.models import (
    AccountState,
    Bar,
    DirectionMode,
    FundingEvent,
    Position,
    PositionSide,
    SignalAction,
    SymbolRule,
    TradeRecord,
)
from opalbot.risk import RiskManager, round_step_down
from opalbot.strategy import StrategyEngine


@dataclass(frozen=True)
class BacktestCosts:
    maker_fee_rate: Decimal = Decimal("0.0002")   # Binance VIP0 conservative default
    taker_fee_rate: Decimal = Decimal("0.0005")
    entry_slippage_bps: Decimal = Decimal("2")
    stop_slippage_bps: Decimal = Decimal("8")


@dataclass
class BacktestResult:
    symbol: str
    initial_equity: Decimal
    final_equity: Decimal
    total_return: Decimal
    annualized_return: float
    sharpe_ratio: float
    max_drawdown: Decimal
    calmar_ratio: float
    win_rate: float
    profit_factor: float
    trade_count: int
    max_consecutive_losses: int
    total_fees: Decimal
    total_funding_pnl: Decimal
    halted: bool
    halt_reason: str | None
    trades: list[TradeRecord] = field(default_factory=list)
    equity_curve: list[tuple[int, Decimal]] = field(default_factory=list)


def _apply_slippage(price: Decimal, is_buy: bool, bps: Decimal) -> Decimal:
    factor = bps / Decimal("10000")
    return price * (Decimal("1") + factor) if is_buy else price * (Decimal("1") - factor)


def _compute_metrics(
    symbol: str,
    initial_equity: Decimal,
    equity_curve: list[tuple[int, Decimal]],
    trades: list[TradeRecord],
    max_dd: Decimal,
    total_fees: Decimal,
    total_funding: Decimal,
    halted: bool,
    halt_reason: str | None,
) -> BacktestResult:
    final_equity = equity_curve[-1][1] if equity_curve else initial_equity
    total_return = (final_equity - initial_equity) / initial_equity if initial_equity > 0 else Decimal("0")

    years = 0.0
    if len(equity_curve) >= 2:
        elapsed_ms = equity_curve[-1][0] - equity_curve[0][0]
        years = max(elapsed_ms / (365.25 * 24 * 3_600_000), 1e-6)
    ann_ret = (float(final_equity / initial_equity) ** (1.0 / years) - 1.0) if (initial_equity > 0 and final_equity > 0 and years > 0) else 0.0

    # Hourly returns Sharpe (annualized sqrt(8760))
    rets: list[float] = []
    for i in range(1, len(equity_curve)):
        prev_eq = float(equity_curve[i - 1][1])
        cur_eq = float(equity_curve[i][1])
        if prev_eq > 0:
            rets.append((cur_eq - prev_eq) / prev_eq)
    if len(rets) >= 2:
        mean_r = sum(rets) / len(rets)
        var_r = sum((r - mean_r) ** 2 for r in rets) / (len(rets) - 1)
        std_r = math.sqrt(var_r)
        sharpe = (mean_r / std_r) * math.sqrt(8760) if std_r > 0 else 0.0
    else:
        sharpe = 0.0

    max_dd_f = float(max_dd)
    calmar = (ann_ret / max_dd_f) if max_dd_f > 0 else 0.0

    wins = [t.net_pnl for t in trades if t.net_pnl > 0]
    losses = [abs(t.net_pnl) for t in trades if t.net_pnl < 0]
    win_rate = len(wins) / len(trades) if trades else 0.0
    gross_win = sum(wins, Decimal("0"))
    gross_loss = sum(losses, Decimal("0"))
    profit_factor = float(gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)

    max_consec_loss = 0
    cur_consec = 0
    for t in trades:
        if t.net_pnl < 0:
            cur_consec += 1
            max_consec_loss = max(max_consec_loss, cur_consec)
        else:
            cur_consec = 0

    return BacktestResult(
        symbol=symbol,
        initial_equity=initial_equity,
        final_equity=final_equity,
        total_return=total_return,
        annualized_return=ann_ret,
        sharpe_ratio=sharpe,
        max_drawdown=max_dd,
        calmar_ratio=calmar,
        win_rate=win_rate,
        profit_factor=profit_factor,
        trade_count=len(trades),
        max_consecutive_losses=max_consec_loss,
        total_fees=total_fees,
        total_funding_pnl=total_funding,
        halted=halted,
        halt_reason=halt_reason,
        trades=trades,
        equity_curve=equity_curve,
    )


class BacktestEngine:
    def __init__(
        self,
        cfg: AppConfig,
        rule: SymbolRule,
        initial_equity: Decimal = Decimal("10000"),
        costs: BacktestCosts | None = None,
    ) -> None:
        self.cfg = cfg
        self.rule = rule
        self.initial_equity = initial_equity
        self.costs = costs or BacktestCosts()
        self.strategy = StrategyEngine(
            symbol_configs={rule.symbol: cfg.symbols[rule.symbol]},
            exit_on_trend_flip=cfg.execution.exit_on_trend_flip,
            sl_update_min_ticks=cfg.execution.sl_update_min_ticks,
            tick_sizes={rule.symbol: rule.tick_size},
        )
        self.risk = RiskManager(cfg.risk)

    def run(
        self,
        bars_1h: list[Bar],
        bars_4h: list[Bar],
        funding_events: list[FundingEvent] | None = None,
        direction_mode: DirectionMode | None = None,
    ) -> BacktestResult:
        dir_mode = direction_mode or self.cfg.effective_direction(self.rule.symbol)
        bars_1h_sorted = sorted(bars_1h, key=lambda b: b.close_time)
        bars_4h_sorted = sorted(bars_4h, key=lambda b: b.close_time)
        funding_sorted = sorted(funding_events or [], key=lambda f: f.funding_time)

        f_idx = 0
        idx_4h = 0

        account = AccountState(
            equity=self.initial_equity,
            available_balance=self.initial_equity,
            used_margin=Decimal("0"),
            peak_equity=self.initial_equity,
            day_start_equity=self.initial_equity,
            day_start_date_utc="",
            direction_mode=dir_mode,
        )
        position = Position(symbol=self.rule.symbol)
        trades: list[TradeRecord] = []
        equity_curve: list[tuple[int, Decimal]] = []
        max_dd = Decimal("0")
        total_fees = Decimal("0")
        total_funding = Decimal("0")

        # Pending entry/exit signals queued from PREVIOUS closed 1H bar -> execute at current bar open
        pending_entry: tuple[PositionSide, Decimal, Decimal] | None = None  # (side, qty, sl_dist)
        pending_exit_reason: str | None = None
        accrued_funding = Decimal("0")
        entry_fee = Decimal("0")

        for bar in bars_1h_sorted:
            # 1) Feed any 4H bars that closed at or before current 1H bar's open_time
            while idx_4h < len(bars_4h_sorted) and bars_4h_sorted[idx_4h].close_time <= bar.open_time:
                self.strategy.update_4h_bar(bars_4h_sorted[idx_4h])
                idx_4h += 1

            # 2) Execute pending exit at current bar open
            if pending_exit_reason is not None and position.is_open:
                is_buy_to_close = position.side == PositionSide.SHORT
                exit_px = _apply_slippage(bar.open, is_buy=is_buy_to_close, bps=self.costs.stop_slippage_bps)
                exit_fee = position.quantity * exit_px * self.costs.taker_fee_rate
                gross = (
                    (exit_px - position.entry_price) * position.quantity
                    if position.side == PositionSide.LONG
                    else (position.entry_price - exit_px) * position.quantity
                )
                net = gross - entry_fee - exit_fee + accrued_funding
                account.equity += gross - exit_fee + accrued_funding
                total_fees += exit_fee
                trades.append(
                    TradeRecord(
                        symbol=self.rule.symbol,
                        side=position.side,
                        entry_time=position.entry_time or bar.open_time,
                        exit_time=bar.open_time,
                        entry_price=position.entry_price,
                        exit_price=exit_px,
                        quantity=position.quantity,
                        gross_pnl=gross,
                        fees=entry_fee + exit_fee,
                        funding_pnl=accrued_funding,
                        net_pnl=net,
                        exit_reason=pending_exit_reason,
                    )
                )
                position = Position(symbol=self.rule.symbol)
                account.used_margin = Decimal("0")
                accrued_funding = Decimal("0")
                entry_fee = Decimal("0")
                pending_exit_reason = None

            # 3) Execute pending entry at current bar open + entry slippage
            if pending_entry is not None and not position.is_open and not account.halted:
                side, qty, sl_dist = pending_entry
                is_buy = side == PositionSide.LONG
                fill_px = _apply_slippage(bar.open, is_buy=is_buy, bps=self.costs.entry_slippage_bps)
                fee = qty * fill_px * self.costs.taker_fee_rate
                account.equity -= fee
                total_fees += fee
                entry_fee = fee
                accrued_funding = Decimal("0")
                sl_px = fill_px - sl_dist if side == PositionSide.LONG else fill_px + sl_dist
                sl_px = round_step_down(sl_px, self.rule.tick_size)
                position = Position(
                    symbol=self.rule.symbol,
                    side=side,
                    quantity=qty,
                    entry_price=fill_px,
                    mark_price=fill_px,
                    stop_price=sl_px,
                    highest_close=fill_px if side == PositionSide.LONG else None,
                    lowest_close=fill_px if side == PositionSide.SHORT else None,
                    entry_time=bar.open_time,
                )
                account.used_margin = (qty * fill_px) / self.cfg.risk.max_symbol_leverage
                pending_entry = None
            else:
                pending_entry = None

            # 4) Settle any historical funding events occurring inside this bar while holding
            while f_idx < len(funding_sorted) and funding_sorted[f_idx].funding_time <= bar.close_time:
                fe = funding_sorted[f_idx]
                f_idx += 1
                if position.is_open and fe.funding_time >= (position.entry_time or 0):
                    notional = position.quantity * bar.open
                    # Positive funding rate: longs pay, shorts receive
                    cashflow = -notional * fe.funding_rate if position.side == PositionSide.LONG else notional * fe.funding_rate
                    accrued_funding += cashflow
                    total_funding += cashflow
                    account.equity += cashflow

            # 5) CONSERVATIVE intra-bar stop-loss check FIRST (before favorable extreme / ratchet update)
            if position.is_open and position.stop_price is not None:
                hit_sl = False
                raw_trigger_px = position.stop_price
                if position.side == PositionSide.LONG and bar.low <= position.stop_price:
                    hit_sl = True
                    # Gap-down fills at open if worse than stop price
                    raw_trigger_px = min(bar.open, position.stop_price)
                elif position.side == PositionSide.SHORT and bar.high >= position.stop_price:
                    hit_sl = True
                    raw_trigger_px = max(bar.open, position.stop_price)

                if hit_sl:
                    is_buy_to_close = position.side == PositionSide.SHORT
                    exit_px = _apply_slippage(raw_trigger_px, is_buy=is_buy_to_close, bps=self.costs.stop_slippage_bps)
                    exit_fee = position.quantity * exit_px * self.costs.taker_fee_rate
                    gross = (
                        (exit_px - position.entry_price) * position.quantity
                        if position.side == PositionSide.LONG
                        else (position.entry_price - exit_px) * position.quantity
                    )
                    net = gross - entry_fee - exit_fee + accrued_funding
                    # Entry fee was already deducted at entry; accrued_funding was already applied
                    account.equity += gross - exit_fee
                    total_fees += exit_fee
                    trades.append(
                        TradeRecord(
                            symbol=self.rule.symbol,
                            side=position.side,
                            entry_time=position.entry_time or bar.open_time,
                            exit_time=bar.close_time,
                            entry_price=position.entry_price,
                            exit_price=exit_px,
                            quantity=position.quantity,
                            gross_pnl=gross,
                            fees=entry_fee + exit_fee,
                            funding_pnl=accrued_funding,
                            net_pnl=net,
                            exit_reason="STOP_LOSS",
                        )
                    )
                    position = Position(symbol=self.rule.symbol)
                    account.used_margin = Decimal("0")
                    accrued_funding = Decimal("0")
                    entry_fee = Decimal("0")

            # 6) Feed any 4H bars that closed up to this 1H bar's close_time
            while idx_4h < len(bars_4h_sorted) and bars_4h_sorted[idx_4h].close_time <= bar.close_time:
                self.strategy.update_4h_bar(bars_4h_sorted[idx_4h])
                idx_4h += 1

            # 7) Mark-to-market equity & HWM drawdown breaker check
            mtm_pnl = Decimal("0")
            if position.is_open:
                position.mark_price = bar.close
                mtm_pnl = (
                    (bar.close - position.entry_price) * position.quantity
                    if position.side == PositionSide.LONG
                    else (position.entry_price - bar.close) * position.quantity
                )
            mtm_equity = account.equity + mtm_pnl
            tmp_state = AccountState(
                equity=mtm_equity,
                available_balance=mtm_equity - account.used_margin,
                used_margin=account.used_margin,
                peak_equity=account.peak_equity,
                day_start_equity=account.day_start_equity,
                day_start_date_utc=account.day_start_date_utc,
                halted=account.halted,
                halt_reason=account.halt_reason,
                halt_time=account.halt_time,
                direction_mode=dir_mode,
            )
            self.risk.update_hwm_and_check_breakers(tmp_state, now_ms=bar.close_time)
            account.peak_equity = tmp_state.peak_equity
            account.day_start_equity = tmp_state.day_start_equity
            account.day_start_date_utc = tmp_state.day_start_date_utc
            account.halted = tmp_state.halted
            account.halt_reason = tmp_state.halt_reason
            account.halt_time = tmp_state.halt_time
            max_dd = max(max_dd, tmp_state.drawdown)
            equity_curve.append((bar.close_time, mtm_equity))

            # 8) Evaluate strategy on closed 1H bar
            sig = self.strategy.on_1h_bar(bar, position, dir_mode)
            if sig.action == SignalAction.UPDATE_SL and position.is_open and sig.proposed_sl is not None:
                position.stop_price = round_step_down(sig.proposed_sl, self.rule.tick_size)
            elif sig.action == SignalAction.EXIT and position.is_open:
                pending_exit_reason = sig.reason
            elif sig.action in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT) and not position.is_open:
                decision = self.risk.evaluate_entry(
                    signal=sig,
                    rule=self.rule,
                    account=tmp_state,
                    open_positions=[position],
                )
                if decision.approved and sig.proposed_sl is not None:
                    side = PositionSide.LONG if sig.action == SignalAction.ENTER_LONG else PositionSide.SHORT
                    sl_dist = abs(sig.ref_price - sig.proposed_sl)
                    pending_entry = (side, decision.quantity, sl_dist)

        return _compute_metrics(
            symbol=self.rule.symbol,
            initial_equity=self.initial_equity,
            equity_curve=equity_curve,
            trades=trades,
            max_dd=max_dd,
            total_fees=total_fees,
            total_funding=total_funding,
            halted=account.halted,
            halt_reason=account.halt_reason,
        )
