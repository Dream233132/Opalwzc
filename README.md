# Opalwzc

币安（Binance）USDⓈ-M 永续合约中低频自动化交易机器人（MVP v0.1.0，**纯 Python 标准库核心，兼容 Python 3.12 ~ 3.15**）。

- **MVP 标的**：`BTCUSDT`、`ETHUSDT`（`QQQUSDT` 已确认上线于 `2026-04-06`，为 `TRADIFI_PERPETUAL`，历史仅约 8.5 个月，暂留作二期扩展）
- **默认模式**：`PAPER`（本地模拟撮合 + SQLite 持久化）；支持切换 `BACKTEST` / `PAPER` / `TESTNET` / `LIVE`（`LIVE` 须 `LIVE_CONFIRM=true` + 独立实盘密钥）
- **多空切换**：`BOTH` / `LONG_ONLY` / `SHORT_ONLY`（全局默认 + 分标的覆盖）
- **官方接口对齐**：条件止损单使用 **`POST /fapi/v1/algoOrder`**（2025-12-09 后官方强制规范）；Post-Only Maker 使用 **`LIMIT + GTX`**

## 快速启动

```bash
# 运行全部单元测试（20/20 零依赖）
PYTHONPATH=src python -m unittest discover -s tests -v

# 配置与安全检查（默认 PAPER）
PYTHONPATH=src python -m opalbot.main --config config/config.example.json --once-check

# 复核正式网 exchangeInfo（需可访问 fapi.binance.com 的网络）
python scripts/verify_exchange.py

# 下载历史数据并运行保守回测
python scripts/download_klines.py --symbols BTCUSDT ETHUSDT --days 365 --out-dir data
PYTHONPATH=src python -m opalbot.main --config config/config.example.json --backtest --data-dir data --equity 10000

# 启动内置 Web 监控与回测控制台（零第三方依赖，默认监听 127.0.0.1:8080）
PYTHONPATH=src python -m opalbot.main --config config/config.example.json --web --web-port 8080
```

## 文档导航

- [策略选型与需求草案 v1.5](./docs/strategy_and_requirements.md)
- [功能实现细化与接口设计说明 v1.0](./docs/implementation_spec.md)
- [14 天 MVP 逐日开发任务计划 v1.0](./docs/development_plan.md)
- [Day 1 核验报告](./docs/day1_verification_report.md)
- [Gate 2 历史回测与参数稳健性验收报告](./docs/backtest_report.md)
- [部署、测试与运维手册（Runbook）](./docs/deployment_runbook.md)