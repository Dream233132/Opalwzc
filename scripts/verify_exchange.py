#!/usr/bin/env python3
"""Day 1 verification script for Binance USDT-M Futures symbols and history.

Stdlib-only so it runs on Python 3.12+ (including Python 3.15 in PyCharm)
without installing third-party dependencies.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "https://fapi.binance.com"
TESTNET_BASE_URL = "https://testnet.binancefuture.com"
DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "QQQUSDT"]


def http_get_json(base_url: str, path: str, params: dict[str, Any] | None = None, timeout: int = 15) -> Any:
    url = f"{base_url.rstrip('/')}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "opalbot-verify/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ms_to_iso(ms: int | None) -> str:
    if not ms:
        return "N/A"
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def extract_filters(symbol_info: dict[str, Any]) -> dict[str, str]:
    filters = {f["filterType"]: f for f in symbol_info.get("filters", [])}
    price_filter = filters.get("PRICE_FILTER", {})
    lot_size = filters.get("LOT_SIZE", {})
    min_notional = filters.get("MIN_NOTIONAL", {})
    return {
        "tickSize": str(price_filter.get("tickSize", "N/A")),
        "stepSize": str(lot_size.get("stepSize", "N/A")),
        "minQty": str(lot_size.get("minQty", "N/A")),
        "minNotional": str(min_notional.get("notional", "N/A")),
    }


def check_symbol_history(base_url: str, symbol: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    # Earliest 1h kline from Binance Futures launch era
    try:
        earliest_1h = http_get_json(
            base_url,
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": "1h", "startTime": 0, "limit": 1},
        )
        latest_1h = http_get_json(
            base_url,
            "/fapi/v1/klines",
            {"symbol": symbol, "interval": "1h", "limit": 1},
        )
        result["earliest_1h_open"] = ms_to_iso(earliest_1h[0][0]) if earliest_1h else "N/A"
        result["latest_1h_open"] = ms_to_iso(latest_1h[0][0]) if latest_1h else "N/A"
        result["latest_1h_close_price"] = str(latest_1h[0][4]) if latest_1h else "N/A"
    except Exception as exc:  # noqa: BLE001
        result["klines_error"] = str(exc)

    try:
        funding = http_get_json(
            base_url,
            "/fapi/v1/fundingRate",
            {"symbol": symbol, "limit": 3},
        )
        if funding:
            times = [int(item["fundingTime"]) for item in funding]
            interval_hours = (
                round((times[-1] - times[-2]) / 3_600_000, 2) if len(times) >= 2 else None
            )
            result["latest_funding_rate"] = str(funding[-1].get("fundingRate", "N/A"))
            result["latest_funding_time"] = ms_to_iso(times[-1])
            result["funding_interval_hours"] = interval_hours
        else:
            result["latest_funding_rate"] = "N/A"
    except Exception as exc:  # noqa: BLE001
        result["funding_error"] = str(exc)

    return result


def verify_symbols(base_url: str, symbols: list[str]) -> dict[str, Any]:
    info = http_get_json(base_url, "/fapi/v1/exchangeInfo")
    server_time_ms = info.get("serverTime")
    symbol_map = {s["symbol"]: s for s in info.get("symbols", [])}

    report: dict[str, Any] = {
        "base_url": base_url,
        "server_time_utc": ms_to_iso(server_time_ms),
        "total_symbols": len(symbol_map),
        "symbols": {},
    }

    for sym in symbols:
        sym_upper = sym.upper()
        if sym_upper not in symbol_map:
            report["symbols"][sym_upper] = {
                "found": False,
                "note": "Not listed in USDT-M Futures exchangeInfo",
            }
            continue

        raw = symbol_map[sym_upper]
        filters = extract_filters(raw)
        history = check_symbol_history(base_url, sym_upper)
        report["symbols"][sym_upper] = {
            "found": True,
            "status": raw.get("status"),
            "contractType": raw.get("contractType"),
            "baseAsset": raw.get("baseAsset"),
            "quoteAsset": raw.get("quoteAsset"),
            "marginAsset": raw.get("marginAsset"),
            "onboardDate": ms_to_iso(raw.get("onboardDate")),
            "underlyingType": raw.get("underlyingType"),
            "underlyingSubType": raw.get("underlyingSubType"),
            "pricePrecision": raw.get("pricePrecision"),
            "quantityPrecision": raw.get("quantityPrecision"),
            "orderTypes": raw.get("orderTypes"),
            "timeInForce": raw.get("timeInForce"),
            **filters,
            **history,
        }

    # Fuzzy search for QQQ-related symbols if exact QQQUSDT is missing
    qqq_matches = [k for k in symbol_map if "QQQ" in k]
    report["qqq_matches"] = sorted(qqq_matches)
    return report


def print_report(report: dict[str, Any]) -> None:
    print(f"Base URL     : {report['base_url']}")
    print(f"Server Time  : {report['server_time_utc']}")
    print(f"Total Symbols: {report['total_symbols']}")
    print(f"QQQ Matches  : {report['qqq_matches']}")
    print("-" * 72)
    for sym, data in report["symbols"].items():
        print(f"[{sym}]")
        if not data.get("found"):
            print(f"  FOUND: False ({data.get('note')})")
            continue
        for key in [
            "found",
            "status",
            "contractType",
            "underlyingType",
            "underlyingSubType",
            "baseAsset",
            "quoteAsset",
            "marginAsset",
            "onboardDate",
            "tickSize",
            "stepSize",
            "minQty",
            "minNotional",
            "pricePrecision",
            "quantityPrecision",
            "earliest_1h_open",
            "latest_1h_open",
            "latest_1h_close_price",
            "funding_interval_hours",
            "latest_funding_rate",
            "latest_funding_time",
            "orderTypes",
        ]:
            if key in data:
                print(f"  {key:24s}: {data[key]}")
        for err_key in ("klines_error", "funding_error"):
            if err_key in data:
                print(f"  {err_key:24s}: {data[err_key]}")
        print()


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify Binance USDT-M Futures symbols and rules.")
    parser.add_argument("--testnet", action="store_true", help="Query Binance Futures Testnet instead of mainnet.")
    parser.add_argument("--base-url", default=None, help="Override API base URL.")
    parser.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS, help="Symbols to verify.")
    parser.add_argument("--json", action="store_true", help="Print raw JSON output.")
    args = parser.parse_args()

    base_url = args.base_url or (TESTNET_BASE_URL if args.testnet else DEFAULT_BASE_URL)
    try:
        report = verify_symbols(base_url, args.symbols)
    except urllib.error.HTTPError as exc:
        print(f"HTTP error querying {base_url}: {exc.code} {exc.reason}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"Error querying {base_url}: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
