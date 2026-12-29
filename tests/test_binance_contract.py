from __future__ import annotations

import asyncio
import unittest
from decimal import Decimal

from opalbot.exchange.binance import BinanceFuturesClient
from opalbot.models import DirectionMode, OrderIntent, OrderRole, OrderSide, TradingMode, TriggerSource
from opalbot.notifier import TelegramNotifier


class TestBinanceContractAndNotifier(unittest.TestCase):
    def test_stop_loss_uses_algo_order_endpoint_never_legacy_order(self) -> None:
        calls: list[tuple[str, str, str | None]] = []

        def fake_transport(method: str, path: str, headers: dict, body: str | None):
            calls.append((method, path, body))
            return {"algoId": 12345, "status": "NEW"}

        client = BinanceFuturesClient("k", "s", testnet=True, transport=fake_transport)
        asyncio.run(
            client.place_stop_loss_order(
                symbol="BTCUSDT",
                side="SELL",
                quantity=Decimal("0.01"),
                stop_price=Decimal("48000"),
                trigger_source=TriggerSource.MARK_PRICE,
                client_algo_id="op-sl-test",
            )
        )
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[0][1], "/fapi/v1/algoOrder")
        assert calls[0][2] is not None
        self.assertIn("algoType=CONDITIONAL", calls[0][2])
        self.assertIn("type=STOP_MARKET", calls[0][2])
        self.assertIn("reduceOnly=true", calls[0][2])
        self.assertIn("workingType=MARK_PRICE", calls[0][2])

    def test_post_only_entry_uses_limit_gtx(self) -> None:
        client = BinanceFuturesClient("k", "s", testnet=True)
        intent = OrderIntent(
            client_order_id="op-en-1",
            symbol="ETHUSDT",
            role=OrderRole.ENTRY,
            side=OrderSide.BUY,
            order_type="LIMIT",
            quantity=Decimal("0.1"),
            price=Decimal("2000"),
            post_only=True,
        )
        payload = client.build_entry_payload(intent)
        self.assertEqual(payload["type"], "LIMIT")
        self.assertEqual(payload["timeInForce"], "GTX")

    def test_telegram_whitelist_and_prefix(self) -> None:
        notifier = TelegramNotifier(
            bot_token="tok",
            admin_chat_id="12345",
            trading_mode=TradingMode.PAPER,
            direction_mode_getter=lambda: DirectionMode.LONG_ONLY,
        )
        self.assertTrue(notifier.format_message("hi").startswith("[PAPER | LONG_ONLY]"))
        self.assertIsNone(notifier.parse_command("99999", "/status"))
        self.assertEqual(notifier.parse_command("12345", "/dir BOTH BTCUSDT"), ("/dir", ["BOTH", "BTCUSDT"]))


if __name__ == "__main__":
    unittest.main()
