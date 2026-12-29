"""Market data helpers: CSV loader for backtests, REST kline fetcher, and gap backfill."""

from __future__ import annotations

import csv
import json
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

from opalbot.models import Bar, FundingEvent


def load_bars_csv(path: str | Path, symbol: str, interval: str) -> list[Bar]:
    bars: list[Bar] = []
    with Path(path).open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            bars.append(
                Bar(
                    symbol=symbol,
                    interval=interval,
                    open_time=int(row["open_time"]),
                    close_time=int(row["close_time"]),
                    open=Decimal(row["open"]),
                    high=Decimal(row["high"]),
                    low=Decimal(row["low"]),
                    close=Decimal(row["close"]),
                    volume=Decimal(row["volume"]),
                    is_closed=True,
                )
            )
    return sorted(bars, key=lambda b: b.close_time)


def load_funding_csv(path: str | Path, symbol: str) -> list[FundingEvent]:
    events: list[FundingEvent] = []
    p = Path(path)
    if not p.exists():
        return events
    with p.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            events.append(
                FundingEvent(
                    symbol=symbol,
                    funding_time=int(row["funding_time"]),
                    funding_rate=Decimal(row["funding_rate"]),
                )
            )
    return sorted(events, key=lambda e: e.funding_time)


def fetch_recent_klines(
    base_url: str,
    symbol: str,
    interval: str,
    limit: int = 250,
    start_time_ms: int | None = None,
    timeout: int = 15,
) -> list[Bar]:
    params: dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": limit}
    if start_time_ms is not None:
        params["startTime"] = start_time_ms
    url = f"{base_url.rstrip('/')}/fapi/v1/klines?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "opalbot/0.1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    bars: list[Bar] = []
    for k in raw:
        bars.append(
            Bar(
                symbol=symbol,
                interval=interval,
                open_time=int(k[0]),
                close_time=int(k[6]),
                open=Decimal(str(k[1])),
                high=Decimal(str(k[2])),
                low=Decimal(str(k[3])),
                close=Decimal(str(k[4])),
                volume=Decimal(str(k[5])),
                is_closed=True,
            )
        )
    return bars
