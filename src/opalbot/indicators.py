"""Pure-function technical indicators using Decimal precision.

No look-ahead bias: Donchian channels explicitly exclude the current bar (shift(1)).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Sequence


def ema(values: Sequence[Decimal], period: int) -> list[Decimal | None]:
    """Compute Exponential Moving Average. Returns None until `period` values exist."""
    if period <= 0:
        raise ValueError("EMA period must be > 0")
    out: list[Decimal | None] = [None] * len(values)
    if len(values) < period:
        return out

    multiplier = Decimal("2") / Decimal(period + 1)
    sma = sum(values[:period], Decimal("0")) / Decimal(period)
    out[period - 1] = sma
    prev = sma
    for i in range(period, len(values)):
        cur = (values[i] - prev) * multiplier + prev
        out[i] = cur
        prev = cur
    return out


def atr_wilder(
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    closes: Sequence[Decimal],
    period: int = 14,
) -> list[Decimal | None]:
    """Compute Wilder's Average True Range."""
    n = len(closes)
    if not (len(highs) == len(lows) == n):
        raise ValueError("highs, lows, closes must have the same length")
    if period <= 0:
        raise ValueError("ATR period must be > 0")

    out: list[Decimal | None] = [None] * n
    if n < period + 1:
        return out

    trs: list[Decimal] = [Decimal("0")] * n
    for i in range(1, n):
        tr1 = highs[i] - lows[i]
        tr2 = abs(highs[i] - closes[i - 1])
        tr3 = abs(lows[i] - closes[i - 1])
        trs[i] = max(tr1, tr2, tr3)

    first_atr = sum(trs[1 : period + 1], Decimal("0")) / Decimal(period)
    out[period] = first_atr
    prev = first_atr
    p_dec = Decimal(period)
    p_minus_1 = Decimal(period - 1)
    for i in range(period + 1, n):
        cur = (prev * p_minus_1 + trs[i]) / p_dec
        out[i] = cur
        prev = cur
    return out


def donchian_prev(
    highs: Sequence[Decimal],
    lows: Sequence[Decimal],
    period: int = 20,
) -> tuple[Decimal, Decimal] | None:
    """Return (HH, LL) of the PREVIOUS `period` completed bars, excluding the latest bar.

    Requires at least `period + 1` bars so the trigger bar is strictly excluded (shift(1)).
    """
    if period <= 0:
        raise ValueError("Donchian period must be > 0")
    if len(highs) != len(lows):
        raise ValueError("highs and lows must have the same length")
    if len(highs) < period + 1:
        return None
    window_highs = highs[-(period + 1) : -1]
    window_lows = lows[-(period + 1) : -1]
    return max(window_highs), min(window_lows)
