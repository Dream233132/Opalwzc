# Opalwzc

币安（Binance）U本位永续合约中低频自动化交易机器人项目（**需求草案与设计阶段**）。

- MVP 标的：`BTCUSDT`、`ETHUSDT`（`QQQUSDT` 待 Day 1 通过 Binance 官方接口核验可交易性与历史数据后再决定是否纳入）
- 推进路径：官方接口核验 → BTC/ETH 回测与验收 → `PAPER` 模拟运行 → `TESTNET` 联调 → 极小资金实盘评估

## 文档导航

- [策略选型与需求草案 v1.5](./docs/strategy_and_requirements.md) — 业务目标、唯一策略规则、风控口径与验收标准
- [功能实现细化与接口设计说明 v1.0](./docs/implementation_spec.md) — 目录结构、数据模型、模块接口、SQLite 表、外部 API 清单
- [14 天 MVP 逐日开发任务计划 v1.0](./docs/development_plan.md) — 每日任务、产出物、验收标准与门禁（Gates）
- [Day 1 核验报告](./docs/day1_verification_report.md) — 交易对 `exchangeInfo` 实测（Testnet）与 Binance Algo Order 条件单规范