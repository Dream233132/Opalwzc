"""Configuration loading and fail-fast LIVE mode safety validation."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from opalbot.models import DirectionMode, HaltPositionAction, TradingMode, TriggerSource


class ConfigError(ValueError):
    """Raised when configuration or LIVE safety checks fail."""


@dataclass(frozen=True)
class SymbolConfig:
    symbol: str
    enabled: bool = True
    direction_override: DirectionMode | None = None
    ema_fast: int = 60
    ema_slow: int = 240
    donchian_n: int = 72
    atr_n: int = 14
    k_init: Decimal = Decimal("2.0")
    k_trail: Decimal = Decimal("3.6")


@dataclass(frozen=True)
class RiskConfig:
    risk_per_trade: Decimal = Decimal("0.005")
    max_symbol_leverage: Decimal = Decimal("5.0")
    max_total_leverage: Decimal = Decimal("5.0")
    max_margin_usage_ratio: Decimal = Decimal("0.60")
    max_portfolio_open_risk: Decimal = Decimal("0.05")
    max_same_direction_positions: int = 2
    max_drawdown_halt: Decimal = Decimal("0.20")
    daily_loss_limit: Decimal = Decimal("0.04")
    halt_position_action: HaltPositionAction = HaltPositionAction.KEEP_SL_AND_HALT


@dataclass(frozen=True)
class ExecutionConfig:
    entry_order_type: str = "LIMIT_MAKER"  # LIMIT_MAKER | MARKET
    order_timeout_sec: int = 120
    fallback_to_market: bool = False
    max_slippage_bps: int = 12
    sl_trigger_source: TriggerSource = TriggerSource.MARK_PRICE
    sl_retry_count: int = 3
    sl_fail_flatten: bool = True
    exit_on_trend_flip: bool = False
    sl_update_min_ticks: int = 1


@dataclass(frozen=True)
class AppConfig:
    trading_mode: TradingMode = TradingMode.PAPER
    direction_mode: DirectionMode = DirectionMode.BOTH
    db_path: str = "data/opalbot.db"
    log_level: str = "INFO"
    paper_initial_equity: Decimal = Decimal("10.0")
    symbols: dict[str, SymbolConfig] = field(default_factory=dict)
    risk: RiskConfig = field(default_factory=RiskConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    # Secrets loaded strictly from environment variables (never config files)
    live_confirm: bool = False
    binance_api_key: str = ""
    binance_api_secret: str = ""
    telegram_bot_token: str = ""
    telegram_admin_chat_id: str = ""

    def effective_direction(self, symbol: str, runtime_global: DirectionMode | None = None) -> DirectionMode:
        sym_cfg = self.symbols.get(symbol)
        if sym_cfg and sym_cfg.direction_override is not None:
            return sym_cfg.direction_override
        return runtime_global or self.direction_mode

    def enabled_symbols(self) -> list[str]:
        return [s for s, cfg in self.symbols.items() if cfg.enabled]


def _parse_bool(value: str | bool | None) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _read_config_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        return json.loads(text)
    if suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ConfigError(
                f"PyYAML is required to read {path}. Install with `pip install PyYAML` or use a .json config."
            ) from exc
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict):
            raise ConfigError(f"Config file {path} must contain a mapping at top level.")
        return data
    raise ConfigError(f"Unsupported config format: {path.suffix} (use .json or .yaml)")


def validate_runtime_safety(cfg: AppConfig, env: Mapping[str, str]) -> None:
    """Fail-fast validation before allowing TESTNET or LIVE startup."""
    if cfg.risk.risk_per_trade <= 0 or cfg.risk.risk_per_trade > Decimal("0.10"):
        raise ConfigError(f"risk_per_trade must be in (0, 0.10], got {cfg.risk.risk_per_trade}")
    if cfg.risk.max_drawdown_halt <= 0 or cfg.risk.max_drawdown_halt >= Decimal("1"):
        raise ConfigError(f"max_drawdown_halt must be in (0, 1), got {cfg.risk.max_drawdown_halt}")
    if cfg.risk.daily_loss_limit <= 0 or cfg.risk.daily_loss_limit >= Decimal("1"):
        raise ConfigError(f"daily_loss_limit must be in (0, 1), got {cfg.risk.daily_loss_limit}")
    if cfg.execution.entry_order_type not in ("LIMIT_MAKER", "MARKET"):
        raise ConfigError(f"Unsupported entry_order_type: {cfg.execution.entry_order_type}")

    if cfg.trading_mode == TradingMode.LIVE:
        if not cfg.live_confirm:
            raise ConfigError("LIVE mode blocked: LIVE_CONFIRM=true is required.")
        live_key = env.get("BINANCE_LIVE_API_KEY", "").strip()
        live_secret = env.get("BINANCE_LIVE_API_SECRET", "").strip()
        test_key = env.get("BINANCE_TESTNET_API_KEY", "").strip()
        if not live_key or not live_secret:
            raise ConfigError(
                "LIVE mode blocked: BINANCE_LIVE_API_KEY and BINANCE_LIVE_API_SECRET must be set."
            )
        if test_key and live_key == test_key:
            raise ConfigError(
                "LIVE mode blocked: BINANCE_LIVE_API_KEY must be distinct from BINANCE_TESTNET_API_KEY."
            )
    elif cfg.trading_mode == TradingMode.TESTNET:
        if not cfg.binance_api_key or not cfg.binance_api_secret:
            raise ConfigError(
                "TESTNET mode blocked: BINANCE_TESTNET_API_KEY and BINANCE_TESTNET_API_SECRET must be set."
            )


def load_config(
    config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    mode_override: str | None = None,
) -> AppConfig:
    env_map = env if env is not None else os.environ
    raw: dict[str, Any] = {}
    if config_path is not None:
        p = Path(config_path)
        if not p.exists():
            raise ConfigError(f"Config file not found: {p}")
        raw = _read_config_file(p)

    # Mode precedence: explicit CLI override > env TRADING_MODE > config file > default PAPER
    mode_str = (
        mode_override
        or env_map.get("TRADING_MODE")
        or raw.get("trading_mode")
        or TradingMode.PAPER.value
    )
    try:
        trading_mode = TradingMode(str(mode_str).strip().upper())
    except ValueError as exc:
        raise ConfigError(f"Invalid TRADING_MODE: {mode_str}") from exc

    try:
        direction_mode = DirectionMode(str(raw.get("direction_mode", "BOTH")).strip().upper())
    except ValueError as exc:
        raise ConfigError(f"Invalid direction_mode: {raw.get('direction_mode')}") from exc

    symbols_raw = raw.get("symbols") or {
        "BTCUSDT": {"enabled": True},
        "ETHUSDT": {"enabled": True},
    }
    symbols: dict[str, SymbolConfig] = {}
    for sym, sc in symbols_raw.items():
        override_raw = sc.get("direction_override")
        override = DirectionMode(str(override_raw).upper()) if override_raw else None
        symbols[sym.upper()] = SymbolConfig(
            symbol=sym.upper(),
            enabled=bool(sc.get("enabled", True)),
            direction_override=override,
            ema_fast=int(sc.get("ema_fast", 60)),
            ema_slow=int(sc.get("ema_slow", 240)),
            donchian_n=int(sc.get("donchian_n", 72)),
            atr_n=int(sc.get("atr_n", 14)),
            k_init=Decimal(str(sc.get("k_init", "2.0"))),
            k_trail=Decimal(str(sc.get("k_trail", "3.6"))),
        )

    risk_raw = raw.get("risk") or {}
    risk = RiskConfig(
        risk_per_trade=Decimal(str(risk_raw.get("risk_per_trade", "0.005"))),
        max_symbol_leverage=Decimal(str(risk_raw.get("max_symbol_leverage", "5.0"))),
        max_total_leverage=Decimal(str(risk_raw.get("max_total_leverage", "5.0"))),
        max_margin_usage_ratio=Decimal(str(risk_raw.get("max_margin_usage_ratio", "0.60"))),
        max_portfolio_open_risk=Decimal(str(risk_raw.get("max_portfolio_open_risk", "0.05"))),
        max_same_direction_positions=int(risk_raw.get("max_same_direction_positions", 2)),
        max_drawdown_halt=Decimal(str(risk_raw.get("max_drawdown_halt", "0.20"))),
        daily_loss_limit=Decimal(str(risk_raw.get("daily_loss_limit", "0.04"))),
        halt_position_action=HaltPositionAction(
            str(risk_raw.get("halt_position_action", "KEEP_SL_AND_HALT")).upper()
        ),
    )

    exec_raw = raw.get("execution") or {}
    execution = ExecutionConfig(
        entry_order_type=str(exec_raw.get("entry_order_type", "LIMIT_MAKER")).upper(),
        order_timeout_sec=int(exec_raw.get("order_timeout_sec", 120)),
        fallback_to_market=_parse_bool(exec_raw.get("fallback_to_market", False)),
        max_slippage_bps=int(exec_raw.get("max_slippage_bps", 12)),
        sl_trigger_source=TriggerSource(str(exec_raw.get("sl_trigger_source", "MARK_PRICE")).upper()),
        sl_retry_count=int(exec_raw.get("sl_retry_count", 3)),
        sl_fail_flatten=_parse_bool(exec_raw.get("sl_fail_flatten", True)),
        exit_on_trend_flip=_parse_bool(exec_raw.get("exit_on_trend_flip", False)),
        sl_update_min_ticks=int(exec_raw.get("sl_update_min_ticks", 1)),
    )

    if trading_mode == TradingMode.LIVE:
        api_key = env_map.get("BINANCE_LIVE_API_KEY", "").strip()
        api_secret = env_map.get("BINANCE_LIVE_API_SECRET", "").strip()
    elif trading_mode == TradingMode.TESTNET:
        api_key = env_map.get("BINANCE_TESTNET_API_KEY", "").strip()
        api_secret = env_map.get("BINANCE_TESTNET_API_SECRET", "").strip()
    else:
        api_key = ""
        api_secret = ""

    cfg = AppConfig(
        trading_mode=trading_mode,
        direction_mode=direction_mode,
        db_path=str(raw.get("db_path", "data/opalbot.db")),
        log_level=str(raw.get("log_level", "INFO")).upper(),
        paper_initial_equity=Decimal(str(raw.get("paper_initial_equity", "10.0"))),
        symbols=symbols,
        risk=risk,
        execution=execution,
        live_confirm=_parse_bool(env_map.get("LIVE_CONFIRM")),
        binance_api_key=api_key,
        binance_api_secret=api_secret,
        telegram_bot_token=env_map.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_admin_chat_id=env_map.get("TELEGRAM_ADMIN_CHAT_ID", "").strip(),
    )
    validate_runtime_safety(cfg, env_map)
    return cfg
