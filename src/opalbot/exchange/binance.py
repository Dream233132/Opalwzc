"""Binance USD-M Futures REST client implementing Day 1 verified API contracts.

Key verified facts (2026-12-28):
- Conditional stop-loss orders MUST use Algo Order endpoints:
    POST   /fapi/v1/algoOrder
    GET    /fapi/v1/algoOrder
    DELETE /fapi/v1/algoOrder
  Sending STOP_MARKET to POST /fapi/v1/order returns error -4120.
- Post-Only Maker limit orders on USD-M Futures use type=LIMIT & timeInForce=GTX
  (NOT LIMIT_MAKER, which is Spot-only).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from typing import Any, Callable

from opalbot.exchange.base import ExchangeError
from opalbot.models import AccountState, OrderIntent, Position, PositionSide, SymbolRule, TriggerSource

MAINNET_BASE_URL = "https://fapi.binance.com"
TESTNET_BASE_URL = "https://testnet.binancefuture.com"


def _parse_symbol_rule(raw: dict[str, Any]) -> SymbolRule:
    filters = {f["filterType"]: f for f in raw.get("filters", [])}
    return SymbolRule(
        symbol=raw["symbol"],
        status=raw.get("status", ""),
        contract_type=raw.get("contractType", ""),
        base_asset=raw.get("baseAsset", ""),
        quote_asset=raw.get("quoteAsset", ""),
        tick_size=Decimal(str(filters.get("PRICE_FILTER", {}).get("tickSize", "0.01"))),
        step_size=Decimal(str(filters.get("LOT_SIZE", {}).get("stepSize", "0.001"))),
        min_qty=Decimal(str(filters.get("LOT_SIZE", {}).get("minQty", "0.001"))),
        min_notional=Decimal(str(filters.get("MIN_NOTIONAL", {}).get("notional", "5"))),
        onboard_date=raw.get("onboardDate"),
    )


class BinanceFuturesClient:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        testnet: bool = True,
        base_url: str | None = None,
        timeout: int = 15,
        transport: Callable[[str, str, dict[str, str], str | None], Any] | None = None,
    ) -> None:
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = (base_url or (TESTNET_BASE_URL if testnet else MAINNET_BASE_URL)).rstrip("/")
        self.timeout = timeout
        self._transport = transport

    def _sign(self, params: dict[str, Any]) -> str:
        clean = {k: v for k, v in params.items() if v is not None}
        clean["timestamp"] = int(time.time() * 1000)
        clean.setdefault("recvWindow", 5000)
        query = urllib.parse.urlencode(clean)
        sig = hmac.new(self.api_secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{query}&signature={sig}"

    def _request_sync(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
    ) -> Any:
        headers = {"User-Agent": "opalbot/0.1.0"}
        if self.api_key:
            headers["X-MBX-APIKEY"] = self.api_key

        query_str = ""
        body: str | None = None
        if signed:
            signed_qs = self._sign(params or {})
            if method in ("GET", "DELETE"):
                query_str = f"?{signed_qs}"
            else:
                body = signed_qs
                headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif params:
            query_str = f"?{urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})}"

        url = f"{self.base_url}{path}{query_str}"
        if self._transport is not None:
            return self._transport(method, path, headers, body or query_str.lstrip("?"))

        data = body.encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise ExchangeError(f"Binance HTTP {exc.code} on {method} {path}: {err_body}") from exc

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
        retries: int = 2,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return await asyncio.to_thread(self._request_sync, method, path, params, signed)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(0.5 * (2**attempt))
        raise ExchangeError(str(last_exc))

    def build_entry_payload(self, intent: OrderIntent) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "symbol": intent.symbol,
            "side": intent.side.value,
            "type": intent.order_type,
            "quantity": str(intent.quantity),
            "newClientOrderId": intent.client_order_id,
        }
        if intent.reduce_only:
            payload["reduceOnly"] = "true"
        if intent.order_type == "LIMIT":
            if intent.price is None:
                raise ExchangeError("LIMIT order requires price")
            payload["price"] = str(intent.price)
            payload["timeInForce"] = "GTX" if intent.post_only else "GTC"
        return payload

    def build_stop_loss_payload(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        stop_price: Decimal,
        trigger_source: TriggerSource,
        client_algo_id: str,
    ) -> dict[str, Any]:
        """Build payload for POST /fapi/v1/algoOrder (conditional STOP_MARKET)."""
        return {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": side,
            "type": "STOP_MARKET",
            "quantity": str(quantity),
            "triggerPrice": str(stop_price),
            "workingType": trigger_source.value,
            "reduceOnly": "true",
            "clientAlgoId": client_algo_id,
        }

    async def get_exchange_info(self, symbols: list[str]) -> dict[str, SymbolRule]:
        data = await self._request("GET", "/fapi/v1/exchangeInfo", signed=False)
        wanted = {s.upper() for s in symbols}
        out: dict[str, SymbolRule] = {}
        for item in data.get("symbols", []):
            if item.get("symbol") in wanted:
                out[item["symbol"]] = _parse_symbol_rule(item)
        return out

    async def get_account_state(self) -> AccountState:
        data = await self._request("GET", "/fapi/v2/account", signed=True)
        equity = Decimal(str(data.get("totalMarginBalance", "0")))
        avail = Decimal(str(data.get("availableBalance", "0")))
        used_margin = Decimal(str(data.get("totalInitialMargin", "0")))
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        return AccountState(
            equity=equity,
            available_balance=avail,
            used_margin=used_margin,
            peak_equity=equity,
            day_start_equity=equity,
            day_start_date_utc=today,
        )

    async def get_positions(self) -> list[Position]:
        data = await self._request("GET", "/fapi/v2/positionRisk", signed=True)
        positions: list[Position] = []
        for row in data:
            amt = Decimal(str(row.get("positionAmt", "0")))
            if amt == 0:
                continue
            positions.append(
                Position(
                    symbol=row["symbol"],
                    side=PositionSide.LONG if amt > 0 else PositionSide.SHORT,
                    quantity=abs(amt),
                    entry_price=Decimal(str(row.get("entryPrice", "0"))),
                    mark_price=Decimal(str(row.get("markPrice", "0"))),
                    unrealized_pnl=Decimal(str(row.get("unRealizedProfit", "0"))),
                    liquidation_price=Decimal(str(row.get("liquidationPrice", "0"))) or None,
                    updated_at=int(time.time() * 1000),
                )
            )
        return positions

    async def get_open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else {}
        return await self._request("GET", "/fapi/v1/openOrders", params=params, signed=True)

    async def get_open_algo_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        params = {"symbol": symbol} if symbol else {}
        res = await self._request("GET", "/fapi/v1/openAlgoOrders", params=params, signed=True)
        return res if isinstance(res, list) else res.get("orders", [])

    async def set_leverage_and_margin_type(
        self, symbol: str, leverage: int, isolated: bool = True
    ) -> None:
        try:
            await self._request(
                "POST",
                "/fapi/v1/marginType",
                params={"symbol": symbol, "marginType": "ISOLATED" if isolated else "CROSSED"},
                signed=True,
                retries=0,
            )
        except ExchangeError as exc:
            # -4046 means margin type is already set
            if "-4046" not in str(exc):
                raise
        await self._request(
            "POST",
            "/fapi/v1/leverage",
            params={"symbol": symbol, "leverage": leverage},
            signed=True,
        )

    async def place_entry_order(self, intent: OrderIntent) -> dict[str, Any]:
        payload = self.build_entry_payload(intent)
        return await self._request("POST", "/fapi/v1/order", params=payload, signed=True, retries=0)

    async def place_exit_order(self, intent: OrderIntent) -> dict[str, Any]:
        payload = self.build_entry_payload(intent)
        return await self._request("POST", "/fapi/v1/order", params=payload, signed=True, retries=0)

    async def place_stop_loss_order(
        self,
        symbol: str,
        side: str,
        quantity: Decimal,
        stop_price: Decimal,
        trigger_source: TriggerSource,
        client_algo_id: str,
    ) -> dict[str, Any]:
        payload = self.build_stop_loss_payload(
            symbol=symbol,
            side=side,
            quantity=quantity,
            stop_price=stop_price,
            trigger_source=trigger_source,
            client_algo_id=client_algo_id,
        )
        return await self._request("POST", "/fapi/v1/algoOrder", params=payload, signed=True, retries=0)

    async def cancel_order(
        self, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        if client_order_id is not None:
            params["origClientOrderId"] = client_order_id
        return await self._request("DELETE", "/fapi/v1/order", params=params, signed=True)

    async def cancel_algo_order(
        self, symbol: str, algo_id: str | None = None, client_algo_id: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"symbol": symbol}
        if algo_id is not None:
            params["algoId"] = algo_id
        if client_algo_id is not None:
            params["clientAlgoId"] = client_algo_id
        return await self._request("DELETE", "/fapi/v1/algoOrder", params=params, signed=True)

    async def query_order(
        self, symbol: str, order_id: str | None = None, client_order_id: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        if client_order_id is not None:
            params["origClientOrderId"] = client_order_id
        return await self._request("GET", "/fapi/v1/order", params=params, signed=True)
