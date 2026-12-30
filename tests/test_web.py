from __future__ import annotations

import asyncio
import csv
import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

from opalbot.config import load_config
from opalbot.exchange.paper import PaperExchangeClient
from opalbot.models import (
    AccountState,
    DirectionMode,
    OrderRole,
    OrderSide,
    OrderStatus,
    Position,
    PositionSide,
    TriggerSource,
)
from opalbot.storage import StateStore
from opalbot.web import WebDashboardContext, start_web_server


class TestWebConsole(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = StateStore(self.tmp_path / "test.db")
        self.cfg = load_config(None, env={})
        self.data_dir = self.tmp_path / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._seed_csv("ETHUSDT")

        self.ctx = WebDashboardContext(self.cfg, self.store, data_dir=self.data_dir)
        self.server, self.thread = start_web_server(self.ctx, host="127.0.0.1", port=0)
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        self._tmp.cleanup()

    def _seed_csv(self, sym: str) -> None:
        base_ts = 1_700_000_000_000
        with (self.data_dir / f"{sym}_4h.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["open_time", "close_time", "open", "high", "low", "close", "volume"])
            for i in range(230):
                ot = base_ts + i * 14_400_000
                px = 1500 + i * 3
                w.writerow([ot, ot + 14_399_999, px, px + 8, px - 5, px + 2, 1000])

        with (self.data_dir / f"{sym}_1h.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["open_time", "close_time", "open", "high", "low", "close", "volume"])
            start_1h = base_ts + 205 * 14_400_000
            for i in range(100):
                ot = start_1h + i * 3_600_000
                px = 2100 + i * 5
                w.writerow([ot, ot + 3_599_999, px, px + 15, px - 6, px + 10, 500])

    def _get(self, path: str) -> tuple[int, str]:
        with urllib.request.urlopen(f"{self.base_url}{path}", timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def _post_json(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_serves_static_frontend_assets(self) -> None:
        code, html = self._get("/")
        self.assertEqual(code, 200)
        self.assertIn("Opalbot Console", html)

        code_css, css = self._get("/index.css")
        self.assertEqual(code_css, 200)
        self.assertIn("--bg-canvas", css)

        code_js, js = self._get("/app.js")
        self.assertEqual(code_js, 200)
        self.assertIn("/api/status", js)

    def test_status_and_control_actions_including_halt_reset_guard(self) -> None:
        # Force halted account state in SQLite
        self.store.save_account_state(
            AccountState(
                equity=Decimal("800"),
                available_balance=Decimal("800"),
                used_margin=Decimal("0"),
                peak_equity=Decimal("1000"),
                day_start_equity=Decimal("900"),
                day_start_date_utc="2026-12-29",
                halted=True,
                halt_reason="MAX_DRAWDOWN_HALT",
                direction_mode=DirectionMode.BOTH,
            )
        )
        code, raw = self._get("/api/status")
        self.assertEqual(code, 200)
        st = json.loads(raw)
        self.assertTrue(st["account"]["halted"])
        self.assertEqual(st["account"]["drawdown_pct"], 20.0)

        # Pause & direction switch
        c1, r1 = self._post_json("/api/control", {"action": "pause"})
        self.assertEqual(c1, 200)
        self.assertTrue(r1["ok"])

        c2, r2 = self._post_json("/api/control", {"action": "set_direction", "direction_mode": "LONG_ONLY"})
        self.assertEqual(c2, 200)
        self.assertTrue(r2["ok"])

        # Wrong confirmation string must be rejected with 400
        c_bad, r_bad = self._post_json("/api/control", {"action": "reset_halt", "confirm": "yes"})
        self.assertEqual(c_bad, 400)
        self.assertFalse(r_bad["ok"])

        # Exact CONFIRM string unlocks halt and resets peak_equity
        c_ok, r_ok = self._post_json("/api/control", {"action": "reset_halt", "confirm": "CONFIRM"})
        self.assertEqual(c_ok, 200)
        self.assertTrue(r_ok["ok"])

        reloaded = self.store.load_account_state()
        assert reloaded is not None
        self.assertFalse(reloaded.halted)
        self.assertTrue(reloaded.paused)
        self.assertEqual(reloaded.direction_mode, DirectionMode.LONG_ONLY)
        self.assertEqual(reloaded.peak_equity, Decimal("800"))

    def test_klines_and_backtest_api_endpoints(self) -> None:
        code_k, raw_k = self._get("/api/klines?symbol=ETHUSDT&interval=1h&limit=40")
        self.assertEqual(code_k, 200)
        kdata = json.loads(raw_k)
        self.assertEqual(kdata["symbol"], "ETHUSDT")
        self.assertEqual(len(kdata["bars"]), 40)

        code_bt, bt = self._post_json(
            "/api/backtest",
            {
                "symbol": "ETHUSDT",
                "days": 30,
                "initial_equity": 10000,
                "risk_per_trade": 0.01,
                "donchian_n": 10,
            },
        )
        self.assertEqual(code_bt, 200)
        self.assertTrue(bt["ok"])
        self.assertEqual(bt["result"]["symbol"], "ETHUSDT")
        self.assertGreater(len(bt["result"]["equity_curve"]), 0)

    # ------------------------------------------------------------------
    # Manual close / flatten-all (local DB settlement, no exchange attached)
    # ------------------------------------------------------------------
    def _seed_account(self, equity: str = "10000", used_margin: str = "0") -> None:
        eq = Decimal(equity)
        um = Decimal(used_margin)
        self.store.save_account_state(
            AccountState(
                equity=eq,
                available_balance=eq - um,
                used_margin=um,
                peak_equity=eq,
                day_start_equity=eq,
                day_start_date_utc="2026-12-29",
                direction_mode=DirectionMode.BOTH,
            )
        )

    def _seed_position(self, sym: str, side: PositionSide, qty: str, entry: str, mark: str, age_ms: int) -> None:
        now_ms = int(time.time() * 1000)
        self.store.save_position(
            Position(
                symbol=sym,
                side=side,
                quantity=Decimal(qty),
                entry_price=Decimal(entry),
                mark_price=Decimal(mark),
                stop_price=Decimal(entry) * (Decimal("1.05") if side == PositionSide.SHORT else Decimal("0.95")),
                entry_time=now_ms - age_ms,
                updated_at=now_ms,
            )
        )

    def _exit_orders(self, sym: str) -> list:
        return [o for o in self.store.list_recent_orders(limit=50) if o.symbol == sym and o.role == OrderRole.EXIT]

    def test_status_exposes_entry_time_and_holding_duration(self) -> None:
        self._seed_account()
        self._seed_position("ETHUSDT", PositionSide.SHORT, "1", "2000", "1900", age_ms=3 * 3_600_000)
        _, raw = self._get("/api/status")
        st = json.loads(raw)
        pos = next(p for p in st["positions"] if p["symbol"] == "ETHUSDT")
        self.assertTrue(pos["is_open"])
        self.assertIsNotNone(pos["entry_time"])
        self.assertGreaterEqual(pos["holding_ms"], 3 * 3_600_000)
        self.assertLess(pos["holding_ms"], 3 * 3_600_000 + 60_000)

    def test_close_position_local_settlement_flattens_and_updates_equity(self) -> None:
        lev = self.cfg.risk.max_symbol_leverage
        margin = Decimal("2000") / lev
        self._seed_account(equity="10000", used_margin=str(margin))
        self._seed_position("ETHUSDT", PositionSide.SHORT, "1", "2000", "1900", age_ms=60_000)

        code, resp = self._post_json("/api/control", {"action": "close_position", "symbol": "ETHUSDT"})
        self.assertEqual(code, 200, resp)
        self.assertTrue(resp["ok"])

        # Position cleared
        pos = self.store.load_positions()["ETHUSDT"]
        self.assertFalse(pos.is_open)
        self.assertEqual(pos.side, PositionSide.FLAT)
        self.assertEqual(pos.quantity, Decimal("0"))

        # Order audit record: EXIT / MARKET / BUY / FILLED at mark price
        exits = self._exit_orders("ETHUSDT")
        self.assertEqual(len(exits), 1)
        o = exits[0]
        self.assertEqual(o.status, OrderStatus.FILLED)
        self.assertEqual(o.side, OrderSide.BUY)
        self.assertEqual(o.order_type, "MARKET")
        self.assertEqual(o.filled_qty, Decimal("1"))
        self.assertEqual(o.avg_price, Decimal("1900"))
        self.assertTrue(o.client_order_id.startswith("op-mc-"))

        # Equity: gross +100, fee 1900*0.0005=0.95 -> net +99.05; margin released
        acct = self.store.load_account_state()
        assert acct is not None
        self.assertEqual(acct.equity, Decimal("10099.05"))
        self.assertEqual(acct.used_margin, Decimal("0"))
        self.assertEqual(acct.available_balance, Decimal("10099.05"))
        self.assertEqual(acct.peak_equity, Decimal("10099.05"))

        # Status API no longer reports it as open
        _, raw = self._get("/api/status")
        st = json.loads(raw)
        self.assertFalse(any(p["is_open"] for p in st["positions"]))

    def test_close_position_rejects_flat_or_missing_symbol(self) -> None:
        self._seed_account()
        c1, r1 = self._post_json("/api/control", {"action": "close_position", "symbol": "ETHUSDT"})
        self.assertEqual(c1, 400)
        self.assertFalse(r1["ok"])
        c2, r2 = self._post_json("/api/control", {"action": "close_position"})
        self.assertEqual(c2, 400)
        self.assertFalse(r2["ok"])
        self.assertEqual(self._exit_orders("ETHUSDT"), [])
        acct = self.store.load_account_state()
        assert acct is not None
        self.assertEqual(acct.equity, Decimal("10000"))

    def test_flatten_all_closes_every_position_and_sums_pnl(self) -> None:
        self._seed_account(equity="10000", used_margin="0")
        # ETH SHORT: +100 gross, fee 0.95  -> +99.05
        self._seed_position("ETHUSDT", PositionSide.SHORT, "1", "2000", "1900", age_ms=120_000)
        # BTC LONG: (49000-50000)*0.01 = -10 gross, fee 0.01*49000*0.0005=0.245 -> -10.245
        self._seed_position("BTCUSDT", PositionSide.LONG, "0.01", "50000", "49000", age_ms=240_000)

        code, resp = self._post_json("/api/control", {"action": "flatten_all"})
        self.assertEqual(code, 200, resp)
        self.assertTrue(resp["ok"])
        self.assertIn("共 2 笔", resp["message"])

        positions = self.store.load_positions()
        self.assertFalse(positions["ETHUSDT"].is_open)
        self.assertFalse(positions["BTCUSDT"].is_open)

        eth_exit = self._exit_orders("ETHUSDT")
        btc_exit = self._exit_orders("BTCUSDT")
        self.assertEqual(len(eth_exit), 1)
        self.assertEqual(len(btc_exit), 1)
        self.assertEqual(eth_exit[0].side, OrderSide.BUY)
        self.assertEqual(btc_exit[0].side, OrderSide.SELL)
        self.assertTrue(all(o.status == OrderStatus.FILLED for o in eth_exit + btc_exit))

        acct = self.store.load_account_state()
        assert acct is not None
        self.assertEqual(acct.equity, Decimal("10000") + Decimal("99.05") - Decimal("10.245"))

        # Second flatten is a harmless no-op
        code2, resp2 = self._post_json("/api/control", {"action": "flatten_all"})
        self.assertEqual(code2, 200)
        self.assertIn("无任何活跃持仓", resp2["message"])
        self.assertEqual(len(self._exit_orders("ETHUSDT")), 1)


class TestWebManualCloseWithPaperExchange(unittest.TestCase):
    """Manual close routed through an attached ExchangeClient (PaperExchangeClient)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self._tmp.name) / "paper.db")
        self.cfg = load_config(None, env={})
        self.exchange = PaperExchangeClient(self.store, initial_equity=Decimal("10000"))
        self.ctx = WebDashboardContext(self.cfg, self.store, data_dir=Path(self._tmp.name), exchange=self.exchange)
        self.server, _ = start_web_server(self.ctx, host="127.0.0.1", port=0)
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.close()
        self._tmp.cleanup()

    def _post_json(self, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"{self.base_url}/api/control",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_close_position_via_exchange_cancels_algo_stop_and_settles(self) -> None:
        now_ms = int(time.time() * 1000)
        algo = asyncio.run(
            self.exchange.place_stop_loss_order(
                "BTCUSDT", "SELL", Decimal("0.01"), Decimal("48000"), TriggerSource.MARK_PRICE, "sl-test-1"
            )
        )
        self.store.save_position(
            Position(
                symbol="BTCUSDT",
                side=PositionSide.LONG,
                quantity=Decimal("0.01"),
                entry_price=Decimal("50000"),
                mark_price=Decimal("50000"),
                stop_order_id=algo["algoId"],
                stop_price=Decimal("48000"),
                entry_time=now_ms - 3_600_000,
                updated_at=now_ms,
            )
        )
        self.exchange.update_mark_price("BTCUSDT", Decimal("51000"))
        self.assertEqual(len(asyncio.run(self.exchange.get_open_algo_orders("BTCUSDT"))), 1)

        code, resp = self._post_json({"action": "close_position", "symbol": "BTCUSDT"})
        self.assertEqual(code, 200, resp)
        self.assertTrue(resp["ok"])

        # Position flat and resting algo stop-loss canceled
        self.assertFalse(self.store.load_positions()["BTCUSDT"].is_open)
        self.assertEqual(asyncio.run(self.exchange.get_open_algo_orders("BTCUSDT")), [])

        # EXIT order audited with exchange order id and simulated fill
        exits = [o for o in self.store.list_recent_orders(limit=20) if o.role == OrderRole.EXIT]
        self.assertEqual(len(exits), 1)
        o = exits[0]
        self.assertEqual(o.status, OrderStatus.FILLED)
        self.assertEqual(o.side, OrderSide.SELL)
        self.assertTrue(str(o.exchange_order_id).startswith("paper-exit"))
        fill_px = Decimal("51000") * (Decimal("1") - Decimal("0.0002"))
        self.assertEqual(o.avg_price, fill_px)
        self.assertEqual(o.filled_qty, Decimal("0.01"))

        # Equity settled by paper simulator: gross - taker fee
        expected_net = (fill_px - Decimal("50000")) * Decimal("0.01") - Decimal("0.01") * fill_px * Decimal("0.0005")
        acct = self.store.load_account_state()
        assert acct is not None
        self.assertEqual(acct.equity, Decimal("10000") + expected_net)

        # Closing again is rejected with 400 (no open position)
        code2, resp2 = self._post_json({"action": "close_position", "symbol": "BTCUSDT"})
        self.assertEqual(code2, 400)
        self.assertFalse(resp2["ok"])


if __name__ == "__main__":
    unittest.main()
