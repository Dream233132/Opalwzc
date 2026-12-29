"""CLI entrypoint for opalbot supporting config check, BACKTEST, PAPER, TESTNET, and LIVE."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from decimal import Decimal
from pathlib import Path

from opalbot.backtest import BacktestEngine
from opalbot.config import ConfigError, load_config
from opalbot.exchange.binance import BinanceFuturesClient
from opalbot.exchange.paper import PaperExchangeClient
from opalbot.market_data import load_bars_csv, load_funding_csv
from opalbot.models import SymbolRule, TradingMode
from opalbot.notifier import TelegramNotifier
from opalbot.reconciler import Reconciler
from opalbot.risk import RiskManager
from opalbot.storage import StateStore

LOG = logging.getLogger("opalbot")


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    )


def run_backtest_cli(config_path: str | None, data_dir: str, equity: str) -> int:
    cfg = load_config(config_path, mode_override="BACKTEST")
    init_eq = Decimal(equity)
    ddir = Path(data_dir)
    for sym in cfg.enabled_symbols():
        p1 = ddir / f"{sym}_1h.csv"
        p4 = ddir / f"{sym}_4h.csv"
        pf = ddir / f"{sym}_funding.csv"
        if not p1.exists() or not p4.exists():
            LOG.error("Missing CSV data for %s in %s (run scripts/download_klines.py first)", sym, ddir)
            return 1
        bars_1h = load_bars_csv(p1, sym, "1h")
        bars_4h = load_bars_csv(p4, sym, "4h")
        funding = load_funding_csv(pf, sym)
        rule = SymbolRule(
            symbol=sym,
            status="TRADING",
            contract_type="PERPETUAL",
            base_asset=sym.replace("USDT", ""),
            quote_asset="USDT",
            step_size=Decimal("0.0001") if sym == "BTCUSDT" else Decimal("0.001"),
            tick_size=Decimal("0.10") if sym == "BTCUSDT" else Decimal("0.01"),
            min_qty=Decimal("0.0001") if sym == "BTCUSDT" else Decimal("0.001"),
            min_notional=Decimal("50") if sym == "BTCUSDT" else Decimal("20"),
            max_leverage=cfg.risk.max_symbol_leverage,
        )
        res = BacktestEngine(cfg, rule, initial_equity=init_eq).run(bars_1h, bars_4h, funding)
        print(
            f"[{sym}] trades={res.trade_count} return={res.total_return:.2%} "
            f"ann={res.annualized_return:.2%} sharpe={res.sharpe_ratio:.2f} "
            f"maxDD={res.max_drawdown:.2%} win={res.win_rate:.1%} "
            f"pf={res.profit_factor:.2f} fees={res.total_fees:.2f} funding={res.total_funding_pnl:.2f} "
            f"halted={res.halted}"
        )
    return 0


async def run_service(config_path: str | None, mode_override: str | None, once_check: bool) -> int:
    cfg = load_config(config_path, mode_override=mode_override)
    setup_logging(cfg.log_level)
    store = StateStore(cfg.db_path)
    risk = RiskManager(cfg.risk)

    def _dir_getter():
        st = store.load_account_state()
        return st.direction_mode if st else cfg.direction_mode

    notifier = TelegramNotifier(
        bot_token=cfg.telegram_bot_token,
        admin_chat_id=cfg.telegram_admin_chat_id,
        trading_mode=cfg.trading_mode,
        direction_mode_getter=_dir_getter,
    )

    if cfg.trading_mode == TradingMode.PAPER:
        exchange = PaperExchangeClient(store, initial_equity=cfg.paper_initial_equity)
    elif cfg.trading_mode == TradingMode.TESTNET:
        exchange = BinanceFuturesClient(cfg.binance_api_key, cfg.binance_api_secret, testnet=True)
    elif cfg.trading_mode == TradingMode.LIVE:
        exchange = BinanceFuturesClient(cfg.binance_api_key, cfg.binance_api_secret, testnet=False)
    else:
        LOG.info("Use --backtest for BACKTEST mode.")
        return 1

    LOG.info("Starting opalbot mode=%s symbols=%s", cfg.trading_mode.value, cfg.enabled_symbols())
    if once_check:
        st = await exchange.get_account_state() if cfg.trading_mode == TradingMode.PAPER else None
        if st:
            risk.update_hwm_and_check_breakers(st)
            store.save_account_state(st)
            LOG.info("PAPER check OK: equity=%s peak=%s halted=%s", st.equity, st.peak_equity, st.halted)
        else:
            LOG.info("Config & safety check OK for mode=%s", cfg.trading_mode.value)
        store.close()
        return 0

    reconciler = Reconciler(exchange, store, notify=lambda m: (LOG.warning(m), notifier.send(m)))
    await reconciler.reconcile()
    notifier.send(f"Bot started. symbols={cfg.enabled_symbols()}")
    try:
        while True:
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        pass
    finally:
        store.close()
    return 0


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Opalbot Binance Futures trading bot")
    parser.add_argument("--config", default=None, help="Path to config.json or config.yaml")
    parser.add_argument("--mode", default=None, help="Override TRADING_MODE")
    parser.add_argument("--once-check", action="store_true", help="Run config/safety/state check and exit")
    parser.add_argument("--backtest", action="store_true", help="Run historical backtest on CSV data")
    parser.add_argument("--data-dir", default="data", help="Directory containing CSV klines/funding")
    parser.add_argument("--equity", default="10000", help="Initial equity for backtest")
    args = parser.parse_args(argv)

    try:
        if args.backtest:
            return run_backtest_cli(args.config, args.data_dir, args.equity)
        return asyncio.run(run_service(args.config, args.mode, args.once_check))
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(cli_main())
