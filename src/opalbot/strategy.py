"""Single unambiguous MVP strategy engine.

Rule (shared identically by BACKTEST / PAPER / TESTNET / LIVE):
- 4H trend filter (closed bars only):
  - LONG_TREND : EMA(fast) > EMA(slow) and Close_4H > EMA(fast)
  - SHORT_TREND: EMA(fast) < EMA(slow) and Close_4H < EMA(fast)
  - NEUTRAL    : otherwise
- 1H entry trigger (closed bars only, Donchian excludes trigger bar):
  - Flat + LONG_TREND + direction allows long + Close_1H > HH(donchian_n) -> ENTER_LONG
  - Flat + SHORT_TREND + direction allows short + Close_1H < LL(donchian_n) -> ENTER_SHORT
- 1H ratchet trailing stop (Chandelier Exit):
  - Long : max(current_sl, highest_close_since_entry - k_trail * ATR(atr_n))
  - Short: min(current_sl, lowest_close_since_entry + k_trail * ATR(atr_n))
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal

from opalbot.config import SymbolConfig
from opalbot.indicators import atr_wilder, donchian_prev, ema
from opalbot.models import Bar, DirectionMode, Position, PositionSide, Signal, SignalAction


@dataclass
class _SymbolBuffers:
    bars_4h: deque[Bar]
    bars_1h: deque[Bar]
    last_4h_close_time: int = -1
    last_1h_close_time: int = -1
    trend_4h: str = "NEUTRAL"  # LONG_TREND | SHORT_TREND | NEUTRAL
    highest_close: Decimal | None = None
    lowest_close: Decimal | None = None
    last_atr: Decimal | None = None
    # Incremental O(1) indicator state
    count_4h: int = 0
    sum_fast_4h: Decimal = Decimal("0")
    sum_slow_4h: Decimal = Decimal("0")
    ema_fast_val: Decimal | None = None
    ema_slow_val: Decimal | None = None
    count_1h: int = 0
    prev_1h_close: Decimal | None = None
    tr_warmup_sum: Decimal = Decimal("0")


class StrategyEngine:
    def __init__(
        self,
        symbol_configs: dict[str, SymbolConfig],
        exit_on_trend_flip: bool = False,
        sl_update_min_ticks: int = 1,
        tick_sizes: dict[str, Decimal] | None = None,
    ) -> None:
        self.symbol_configs = symbol_configs
        self.exit_on_trend_flip = exit_on_trend_flip
        self.sl_update_min_ticks = sl_update_min_ticks
        self.tick_sizes = tick_sizes or {}
        self._bufs: dict[str, _SymbolBuffers] = {}
        for sym, cfg in symbol_configs.items():
            self._bufs[sym] = _SymbolBuffers(
                bars_4h=deque(maxlen=max(cfg.ema_slow + 20, 250)),
                bars_1h=deque(maxlen=max(cfg.donchian_n + 10, cfg.atr_n + 10, 64)),
            )

    def get_trend(self, symbol: str) -> str:
        return self._bufs[symbol].trend_4h

    def get_last_1h_close_time(self, symbol: str) -> int:
        return self._bufs[symbol].last_1h_close_time

    def get_last_4h_close_time(self, symbol: str) -> int:
        return self._bufs[symbol].last_4h_close_time

    def update_4h_bar(self, bar: Bar) -> str:
        if not bar.is_closed or bar.symbol not in self._bufs:
            return "IGNORED"
        buf = self._bufs[bar.symbol]
        if bar.close_time <= buf.last_4h_close_time:
            return buf.trend_4h

        cfg = self.symbol_configs[bar.symbol]
        buf.bars_4h.append(bar)
        buf.last_4h_close_time = bar.close_time
        buf.count_4h += 1

        if buf.count_4h <= cfg.ema_fast:
            buf.sum_fast_4h += bar.close
            if buf.count_4h == cfg.ema_fast:
                buf.ema_fast_val = buf.sum_fast_4h / Decimal(cfg.ema_fast)
        elif buf.ema_fast_val is not None:
            mult_f = Decimal("2") / Decimal(cfg.ema_fast + 1)
            buf.ema_fast_val = (bar.close - buf.ema_fast_val) * mult_f + buf.ema_fast_val

        if buf.count_4h <= cfg.ema_slow:
            buf.sum_slow_4h += bar.close
            if buf.count_4h == cfg.ema_slow:
                buf.ema_slow_val = buf.sum_slow_4h / Decimal(cfg.ema_slow)
        elif buf.ema_slow_val is not None:
            mult_s = Decimal("2") / Decimal(cfg.ema_slow + 1)
            buf.ema_slow_val = (bar.close - buf.ema_slow_val) * mult_s + buf.ema_slow_val

        ema_f = buf.ema_fast_val
        ema_s = buf.ema_slow_val
        if ema_f is None or ema_s is None:
            buf.trend_4h = "NEUTRAL"
        elif ema_f > ema_s and bar.close > ema_f:
            buf.trend_4h = "LONG_TREND"
        elif ema_f < ema_s and bar.close < ema_f:
            buf.trend_4h = "SHORT_TREND"
        else:
            buf.trend_4h = "NEUTRAL"
        return buf.trend_4h

    def _advance_1h_atr(self, buf: _SymbolBuffers, bar: Bar, period: int) -> Decimal | None:
        buf.count_1h += 1
        if buf.prev_1h_close is None:
            buf.prev_1h_close = bar.close
            buf.last_atr = None
            return None
        tr1 = bar.high - bar.low
        tr2 = abs(bar.high - buf.prev_1h_close)
        tr3 = abs(bar.low - buf.prev_1h_close)
        tr = max(tr1, tr2, tr3)
        buf.prev_1h_close = bar.close

        tr_idx = buf.count_1h - 1
        if tr_idx < period:
            buf.tr_warmup_sum += tr
            buf.last_atr = None
        elif tr_idx == period:
            buf.tr_warmup_sum += tr
            buf.last_atr = buf.tr_warmup_sum / Decimal(period)
        elif buf.last_atr is not None:
            buf.last_atr = (buf.last_atr * Decimal(period - 1) + tr) / Decimal(period)
        return buf.last_atr

    def warmup_1h_bar(self, bar: Bar) -> None:
        """Append historical/backfilled 1H bar to update indicators without emitting trade signals."""
        if not bar.is_closed or bar.symbol not in self._bufs:
            return
        buf = self._bufs[bar.symbol]
        if bar.close_time <= buf.last_1h_close_time:
            return
        buf.bars_1h.append(bar)
        buf.last_1h_close_time = bar.close_time
        cfg = self.symbol_configs[bar.symbol]
        self._advance_1h_atr(buf, bar, cfg.atr_n)

    def on_1h_bar(
        self,
        bar: Bar,
        position: Position,
        direction_mode: DirectionMode,
    ) -> Signal:
        if not bar.is_closed or bar.symbol not in self._bufs:
            return Signal(
                symbol=bar.symbol,
                bar_close_time=bar.close_time,
                action=SignalAction.HOLD,
                ref_price=bar.close,
                atr=Decimal("0"),
                reason="bar_not_closed_or_unknown_symbol",
            )

        buf = self._bufs[bar.symbol]
        if bar.close_time <= buf.last_1h_close_time:
            return Signal(
                symbol=bar.symbol,
                bar_close_time=bar.close_time,
                action=SignalAction.HOLD,
                ref_price=bar.close,
                atr=buf.last_atr or Decimal("0"),
                reason="duplicate_bar",
            )

        cfg = self.symbol_configs[bar.symbol]
        buf.bars_1h.append(bar)
        buf.last_1h_close_time = bar.close_time

        highs = [b.high for b in buf.bars_1h]
        lows = [b.low for b in buf.bars_1h]
        atr_val = self._advance_1h_atr(buf, bar, cfg.atr_n)

        if atr_val is None or atr_val <= 0:
            return Signal(
                symbol=bar.symbol,
                bar_close_time=bar.close_time,
                action=SignalAction.HOLD,
                ref_price=bar.close,
                atr=Decimal("0"),
                reason="atr_warming_up",
            )

        # Open position management: optional exit on trend flip, otherwise ratchet trailing stop
        if position.is_open:
            if self.exit_on_trend_flip:
                if position.side == PositionSide.LONG and buf.trend_4h == "SHORT_TREND":
                    return Signal(
                        symbol=bar.symbol,
                        bar_close_time=bar.close_time,
                        action=SignalAction.EXIT,
                        ref_price=bar.close,
                        atr=atr_val,
                        reason="trend_flip_short",
                    )
                if position.side == PositionSide.SHORT and buf.trend_4h == "LONG_TREND":
                    return Signal(
                        symbol=bar.symbol,
                        bar_close_time=bar.close_time,
                        action=SignalAction.EXIT,
                        ref_price=bar.close,
                        atr=atr_val,
                        reason="trend_flip_long",
                    )

            tick = self.tick_sizes.get(bar.symbol, Decimal("0.01"))
            min_move = tick * Decimal(self.sl_update_min_ticks)

            if position.side == PositionSide.LONG:
                prev_high = position.highest_close if position.highest_close is not None else position.entry_price
                new_high = max(prev_high, bar.close)
                position.highest_close = new_high
                candidate = new_high - cfg.k_trail * atr_val
                current_sl = position.stop_price
                if current_sl is None or (candidate > current_sl and (candidate - current_sl) >= min_move):
                    return Signal(
                        symbol=bar.symbol,
                        bar_close_time=bar.close_time,
                        action=SignalAction.UPDATE_SL,
                        ref_price=bar.close,
                        atr=atr_val,
                        proposed_sl=candidate,
                        reason="chandelier_ratchet_long",
                    )
            elif position.side == PositionSide.SHORT:
                prev_low = position.lowest_close if position.lowest_close is not None else position.entry_price
                new_low = min(prev_low, bar.close)
                position.lowest_close = new_low
                candidate = new_low + cfg.k_trail * atr_val
                current_sl = position.stop_price
                if current_sl is None or (candidate < current_sl and (current_sl - candidate) >= min_move):
                    return Signal(
                        symbol=bar.symbol,
                        bar_close_time=bar.close_time,
                        action=SignalAction.UPDATE_SL,
                        ref_price=bar.close,
                        atr=atr_val,
                        proposed_sl=candidate,
                        reason="chandelier_ratchet_short",
                    )

            return Signal(
                symbol=bar.symbol,
                bar_close_time=bar.close_time,
                action=SignalAction.HOLD,
                ref_price=bar.close,
                atr=atr_val,
                reason="position_held",
            )

        # Flat position: check Donchian breakout (excludes current bar via shift(1))
        dc = donchian_prev(highs, lows, cfg.donchian_n)
        if dc is None:
            return Signal(
                symbol=bar.symbol,
                bar_close_time=bar.close_time,
                action=SignalAction.HOLD,
                ref_price=bar.close,
                atr=atr_val,
                reason="donchian_warming_up",
            )
        hh, ll = dc

        if buf.trend_4h == "LONG_TREND" and direction_mode.allows_long() and bar.close > hh:
            return Signal(
                symbol=bar.symbol,
                bar_close_time=bar.close_time,
                action=SignalAction.ENTER_LONG,
                ref_price=bar.close,
                atr=atr_val,
                proposed_sl=bar.close - cfg.k_init * atr_val,
                reason=f"4h_long_trend_1h_donchian_break>{hh}",
            )

        if buf.trend_4h == "SHORT_TREND" and direction_mode.allows_short() and bar.close < ll:
            return Signal(
                symbol=bar.symbol,
                bar_close_time=bar.close_time,
                action=SignalAction.ENTER_SHORT,
                ref_price=bar.close,
                atr=atr_val,
                proposed_sl=bar.close + cfg.k_init * atr_val,
                reason=f"4h_short_trend_1h_donchian_break<{ll}",
            )

        return Signal(
            symbol=bar.symbol,
            bar_close_time=bar.close_time,
            action=SignalAction.HOLD,
            ref_price=bar.close,
            atr=atr_val,
            reason=f"no_entry_signal(trend={buf.trend_4h})",
        )
