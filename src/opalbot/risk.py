"""Risk management engine enforcing single-trade, portfolio-level, and HWM drawdown breakers."""

from __future__ import annotations

import datetime as dt
import time
from decimal import ROUND_DOWN, Decimal

from opalbot.config import RiskConfig
from opalbot.models import (
    AccountState,
    Position,
    PositionSide,
    RiskDecision,
    Signal,
    SignalAction,
    SymbolRule,
)


def round_step_down(value: Decimal, step: Decimal) -> Decimal:
    """Round quantity/price DOWN to exact exchange step increment."""
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


class RiskManager:
    def __init__(self, cfg: RiskConfig) -> None:
        self.cfg = cfg

    def update_hwm_and_check_breakers(
        self,
        account: AccountState,
        now_ms: int | None = None,
    ) -> tuple[bool, str | None]:
        """Update UTC day baseline & HWM peak_equity, then evaluate circuit breakers.

        Returns (triggered_halt_now, reason).
        """
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        utc_day = dt.datetime.fromtimestamp(ts_ms / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d")

        if account.day_start_date_utc != utc_day:
            account.day_start_date_utc = utc_day
            account.day_start_equity = account.equity

        if account.equity > account.peak_equity:
            account.peak_equity = account.equity

        if account.halted:
            return False, account.halt_reason

        if account.drawdown >= self.cfg.max_drawdown_halt:
            reason = (
                f"MAX_DRAWDOWN_HALT({account.drawdown:.4f}>={self.cfg.max_drawdown_halt:.4f},"
                f"peak={account.peak_equity},equity={account.equity})"
            )
            account.halted = True
            account.halt_reason = reason
            account.halt_time = ts_ms
            return True, reason

        return False, None

    def reset_halt(self, account: AccountState, confirmation: str) -> bool:
        """Manual reset only. Requires exact 'CONFIRM' string."""
        if confirmation != "CONFIRM":
            return False
        account.halted = False
        account.halt_reason = None
        account.halt_time = None
        # Reset HWM to current equity on explicit manual restart
        account.peak_equity = account.equity
        return True

    def evaluate_entry(
        self,
        signal: Signal,
        rule: SymbolRule,
        account: AccountState,
        open_positions: list[Position],
        symbol_locked: bool = False,
        lock_reason: str | None = None,
    ) -> RiskDecision:
        if signal.action not in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
            return RiskDecision(approved=False, reject_reason="NOT_AN_ENTRY_SIGNAL")

        if account.halted:
            return RiskDecision(approved=False, reject_reason=f"HALTED:{account.halt_reason}")

        if account.paused:
            return RiskDecision(approved=False, reject_reason="MANUAL_PAUSE")

        if account.daily_loss_ratio >= self.cfg.daily_loss_limit:
            return RiskDecision(
                approved=False,
                reject_reason=f"DAILY_LOSS_LIMIT({account.daily_loss_ratio:.4f}>={self.cfg.daily_loss_limit:.4f})",
            )

        if symbol_locked:
            return RiskDecision(
                approved=False,
                reject_reason=f"SYMBOL_LOCKED:{lock_reason or 'unknown'}",
            )

        if account.equity <= 0:
            return RiskDecision(approved=False, reject_reason="NON_POSITIVE_EQUITY")

        target_side = PositionSide.LONG if signal.action == SignalAction.ENTER_LONG else PositionSide.SHORT
        active = [p for p in open_positions if p.is_open]

        same_dir_count = sum(1 for p in active if p.side == target_side)
        if same_dir_count >= self.cfg.max_same_direction_positions:
            return RiskDecision(
                approved=False,
                reject_reason=f"CORRELATION_CAP(same_dir={same_dir_count}>={self.cfg.max_same_direction_positions})",
            )

        entry_price = signal.ref_price
        if signal.proposed_sl is None or entry_price <= 0:
            return RiskDecision(approved=False, reject_reason="MISSING_SL_OR_PRICE")

        sl_dist = abs(entry_price - signal.proposed_sl)
        if sl_dist <= 0:
            return RiskDecision(approved=False, reject_reason="INVALID_SL_DISTANCE")

        # 1) ATR risk-based sizing
        risk_budget = account.equity * self.cfg.risk_per_trade
        qty_risk = risk_budget / sl_dist

        # 2) Single-symbol leverage cap (min of config and exchange max)
        eff_sym_lev = min(self.cfg.max_symbol_leverage, rule.max_leverage)
        qty_sym_cap = (account.equity * eff_sym_lev) / entry_price

        # 3) Account-wide total notional cap
        total_open_notional = sum((p.notional for p in active), Decimal("0"))
        remaining_notional = (account.equity * self.cfg.max_total_leverage) - total_open_notional
        if remaining_notional <= 0:
            return RiskDecision(approved=False, reject_reason="TOTAL_NOTIONAL_CAP_EXHAUSTED")
        qty_total_cap = remaining_notional / entry_price

        # 4) Account-wide margin usage cap (using effective symbol leverage as margin requirement proxy)
        max_margin = account.equity * self.cfg.max_margin_usage_ratio
        remaining_margin = max_margin - account.used_margin
        if remaining_margin <= 0:
            return RiskDecision(approved=False, reject_reason="MARGIN_USAGE_CAP_EXHAUSTED")
        qty_margin_cap = (remaining_margin * eff_sym_lev) / entry_price

        # 5) Portfolio open stop-loss risk cap
        existing_open_risk = sum((p.open_risk() for p in active), Decimal("0"))
        remaining_portfolio_risk = (account.equity * self.cfg.max_portfolio_open_risk) - existing_open_risk
        if remaining_portfolio_risk <= 0:
            return RiskDecision(approved=False, reject_reason="PORTFOLIO_OPEN_RISK_CAP_EXHAUSTED")
        qty_portfolio_risk_cap = remaining_portfolio_risk / sl_dist

        raw_qty = min(qty_risk, qty_sym_cap, qty_total_cap, qty_margin_cap, qty_portfolio_risk_cap)
        qty = round_step_down(raw_qty, rule.step_size)

        if qty <= 0 or qty < rule.min_qty:
            return RiskDecision(
                approved=False,
                reject_reason=f"BELOW_MIN_QTY(qty={qty},min_qty={rule.min_qty})",
            )

        notional = qty * entry_price
        if notional < rule.min_notional:
            return RiskDecision(
                approved=False,
                reject_reason=f"BELOW_MIN_NOTIONAL(notional={notional:.4f},min={rule.min_notional})",
            )

        est_risk = qty * sl_dist
        # Tiny 1% rounding tolerance above risk_budget
        if est_risk > risk_budget * Decimal("1.01"):
            return RiskDecision(
                approved=False,
                reject_reason=f"RISK_BUDGET_EXCEEDED(est={est_risk:.4f},budget={risk_budget:.4f})",
            )

        leverage = notional / account.equity
        return RiskDecision(
            approved=True,
            quantity=qty,
            notional=notional,
            leverage=leverage,
            estimated_risk=est_risk,
        )
