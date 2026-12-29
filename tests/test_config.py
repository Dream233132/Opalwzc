from __future__ import annotations

import unittest
from pathlib import Path

from opalbot.config import ConfigError, load_config
from opalbot.models import TradingMode


class TestConfig(unittest.TestCase):
    def test_defaults_to_paper(self) -> None:
        cfg = load_config(env={})
        self.assertEqual(cfg.trading_mode, TradingMode.PAPER)

    def test_loads_json_example(self) -> None:
        path = Path(__file__).resolve().parents[1] / "config" / "config.example.json"
        cfg = load_config(path, env={})
        self.assertEqual(cfg.enabled_symbols(), ["BTCUSDT", "ETHUSDT"])
        self.assertEqual(cfg.risk.max_drawdown_halt, cfg.risk.max_drawdown_halt.__class__("0.20"))

    def test_live_blocked_without_confirm(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(
                env={
                    "TRADING_MODE": "LIVE",
                    "LIVE_CONFIRM": "false",
                    "BINANCE_LIVE_API_KEY": "live-key",
                    "BINANCE_LIVE_API_SECRET": "live-sec",
                }
            )

    def test_live_blocked_when_reusing_testnet_key(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(
                env={
                    "TRADING_MODE": "LIVE",
                    "LIVE_CONFIRM": "true",
                    "BINANCE_TESTNET_API_KEY": "same-key",
                    "BINANCE_LIVE_API_KEY": "same-key",
                    "BINANCE_LIVE_API_SECRET": "live-sec",
                }
            )

    def test_live_allowed_with_confirm_and_distinct_keys(self) -> None:
        cfg = load_config(
            env={
                "TRADING_MODE": "LIVE",
                "LIVE_CONFIRM": "true",
                "BINANCE_TESTNET_API_KEY": "test-key",
                "BINANCE_LIVE_API_KEY": "live-key",
                "BINANCE_LIVE_API_SECRET": "live-sec",
            }
        )
        self.assertEqual(cfg.trading_mode, TradingMode.LIVE)


if __name__ == "__main__":
    unittest.main()
