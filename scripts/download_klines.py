#!/usr/bin/env python3
"""Day 3 historical klines & funding rate downloader (stdlib-only CSV output)."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

MAINNET_URL = "https://fapi.binance.com"
TESTNET_URL = "https://testnet.binancefuture.com"


def http_get_json(base_url: str, path: str, params: dict[str, Any], timeout: int = 20) -> Any:
    url = f"{base_url.rstrip('/')}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "opalbot-downloader/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_klines(base_url: str, symbol: str, interval: str, days: int, out_path: Path) -> int:
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * 86_400_000
    cursor = start_ms
    rows_by_open: dict[int, list[Any]] = {}

    while cursor < end_ms:
        batch = http_get_json(
            base_url,
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": interval, "startTime": cursor, "endTime": end_ms, "limit": 1000},
        )
        if not batch:
            break
        for k in batch:
            rows_by_open[int(k[0])] = k
        next_cursor = int(batch[-1][0]) + 1
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(batch) < 1000:
            break
        time.sleep(0.15)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = [rows_by_open[t] for t in sorted(rows_by_open)]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["open_time", "close_time", "open", "high", "low", "close", "volume"])
        for k in ordered:
            writer.writerow([k[0], k[6], k[1], k[2], k[3], k[4], k[5]])
    return len(ordered)


def download_funding(base_url: str, symbol: str, days: int, out_path: Path) -> int:
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - days * 86_400_000
    cursor = start_ms
    by_time: dict[int, str] = {}

    while cursor < end_ms:
        batch = http_get_json(
            base_url,
            "/fapi/v1/fundingRate",
            {"symbol": symbol, "startTime": cursor, "endTime": end_ms, "limit": 1000},
        )
        if not batch:
            break
        for item in batch:
            by_time[int(item["fundingTime"])] = str(item["fundingRate"])
        next_cursor = int(batch[-1]["fundingTime"]) + 1
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if len(batch) < 1000:
            break
        time.sleep(0.15)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["funding_time", "funding_rate"])
        for t in sorted(by_time):
            writer.writerow([t, by_time[t]])
    return len(by_time)


def main() -> int:
    parser = argparse.ArgumentParser(description="Download Binance Futures historical klines & funding rates.")
    parser.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--out-dir", default="data")
    parser.add_argument("--testnet", action="store_true")
    args = parser.parse_args()

    base_url = TESTNET_URL if args.testnet else MAINNET_URL
    out_dir = Path(args.out_dir)
    for sym in [s.upper() for s in args.symbols]:
        n1h = download_klines(base_url, sym, "1h", args.days, out_dir / f"{sym}_1h.csv")
        n4h = download_klines(base_url, sym, "4h", args.days, out_dir / f"{sym}_4h.csv")
        nf = download_funding(base_url, sym, args.days, out_dir / f"{sym}_funding.csv")
        print(f"[{sym}] saved 1h={n1h}, 4h={n4h}, funding={nf} ({dt.datetime.now(dt.timezone.utc).isoformat()})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
