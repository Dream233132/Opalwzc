# 14 天 MVP 逐日开发任务计划（v1.0）

> 对应文档：[需求草案 v1.5](./strategy_and_requirements.md) ｜ [实现与接口设计说明](./implementation_spec.md)  
> 节奏假设：每天投入 **2~4 小时**，按“**核验 → 回测验收 → PAPER 模拟 → TESTNET 联调**”严格推进。  
> **红线原则**：前一个 Gate（门禁）未通过，不进入下一阶段开发/联调；本计划结束节点为 **`TESTNET` 全链路联调完成**，实盘仍须另行评估。

---

## 阶段总览与门禁（Gates）

| 阶段 | 天数 | 核心目标 | 准出门禁（Gate） |
| :--- | :--- | :--- | :--- |
| **阶段一：接口核验与工程初始化** | Day 1 ~ Day 2 | 确认官方接口与标的可交易性，搭建项目骨架 | **Gate 1**：`QQQUSDT` 可用性明确，条件单接口契约核实，配置加载可用 |
| **阶段二：指标、策略与回测验收** | Day 3 ~ Day 6 | 完整实现唯一策略与保守回测，完成 OOS 检验 | **Gate 2**：样本外扣费后正期望、最大回撤可控且参数稳健 |
| **阶段三：风控、`PAPER` 模拟与告警** | Day 7 ~ Day 11 | 实现账户级风控、状态机、本地模拟撮合、TG、Docker | **Gate 3**：`PAPER` 连续稳定运行无异常，重启不丢锁与状态 |
| **阶段四：`TESTNET` 联调与收尾** | Day 12 ~ Day 14 | 真实调用测试网闭环验证成交、止损与对账 | **Gate 4**：完整订单生命周期与故障恢复演练通过 |

---

## 逐日任务明细

### Day 1：官方接口核验与事实确认（Gate 1 前置）
- **任务**：
  1. 编写 `scripts/verify_exchange.py`，调用 Binance Futures `exchangeInfo` 接口，输出 `BTCUSDT`、`ETHUSDT`、`QQQUSDT` 的 `status`、`contractType`、`stepSize`、`tickSize`、`minQty`、`minNotional` 与 `onboardDate`；
  2. 对照当前 Binance Futures 官方 API 文档，核实条件单（止损单）端点路径、`STOP_MARKET` / `reduceOnly` / `workingType` 等参数组合约束（如有迁移至 Algo Order 接口则记录新规范）；
  3. 确定 `sl_trigger_source`（默认 `MARK_PRICE`）与 `daily_loss_limit`（默认 `4%`）。
- **产出**：`scripts/verify_exchange.py`、核验结果记录（更新至 `docs/strategy_and_requirements.md`）。
- **验收标准**：明确给出 `QQQUSDT` 是否纳入 MVP（不满足则锁定仅 `BTCUSDT` + `ETHUSDT`），并确认条件单最新官方契约。

### Day 2：Python 工程骨架、配置与数据模型
- **任务**：
  1. 初始化 `pyproject.toml`（固定依赖版本）、`src/opalbot/` 包结构、`.env.example`、`config/config.example.yaml`；
  2. 实现 `config.py`（Pydantic 校验、`TRADING_MODE=LIVE` 强制二次确认与独立密钥校验）；
  3. 实现 `models.py`（统一 UTC 毫秒时间戳与 `Decimal` 精度模型）；
  4. 初始化 `pytest` 与结构化日志配置。
- **产出**：`pyproject.toml`、`config.py`、`models.py`、`config/config.example.yaml`、`.env.example`。
- **验收标准**：缺省启动默认 `PAPER`；设置 `TRADING_MODE=LIVE` 但缺 `LIVE_CONFIRM=true` 或实盘密钥时启动立即报错退出。**通过 Gate 1。**

### Day 3：历史数据下载与本地缓存
- **任务**：
  1. 编写 `scripts/download_klines.py`，拉取 `BTCUSDT`、`ETHUSDT`（及 Day 1 通过的标的）过去 2~3 年 `1h`、`4h` 历史 K 线及历史资金费率；
  2. 实现数据清洗校验：检查时间戳连续性、缺失 Bar、重复行与异常零成交量；
  3. 保存为 Parquet/CSV 至 `data/`（加入 `.gitignore`）。
- **产出**：`scripts/download_klines.py`、本地已校验数据集。
- **验收标准**：数据集无重复时间戳、缺口明确记录且资金费率时间戳准确覆盖目标区间。

### Day 4：纯函数指标库与唯一策略引擎
- **任务**：
  1. 实现 `indicators.py`：`ema`、`atr_wilder`、`donchian_prev`（强制 `shift(1)`，严禁自包含当前触发 Bar）；
  2. 实现 `strategy.py`：`4H EMA(50/200)` 趋势过滤、`1H Donchian(20)` 收盘突破、Chandelier 棘轮移动止损、方向开关（`BOTH`/`LONG_ONLY`/`SHORT_ONLY`）、幂等 `last_processed_1h_close` 防重。
- **产出**：`indicators.py`、`strategy.py`、`tests/test_indicators.py`、`tests/test_strategy.py`。
- **验收标准**：单元测试覆盖无未来函数断言、移动止损只向有利方向移动断言、反向切换不强行反手、同一 K 线不重复触发。

### Day 5：保守回测引擎实现
- **任务**：
  1. 实现 `backtest.py`：复用 `strategy.py`，按 `next_open + 滑点` 撮合入场；
  2. 按真实历史资金费率时间戳扣算持仓资金费用；
  3. 严格执行保守 K 线内顺序（同根 K 线先判断止损触发，后更新有利极值/移动止损）；
  4. 输出完整评估报告（年化收益、夏普、HWM 最大回撤、卡玛、胜率、盈亏比、费用与资金费率占比、交易明细）。
- **产出**：`backtest.py`、`tests/test_backtest.py`。
- **验收标准**：单测构造“同根 K 线同时触及止损与新高”用例，验证回测引擎**先触发止损**；确认手续费与资金费率扣减精确。

### Day 6：样本外回测与参数稳健性验收（Gate 2）
- **任务**：
  1. 按时间顺序切分训练区间（In-Sample）/ 验证区间（Validation）/ 样本外测试区间（Out-of-Sample）；
  2. 跑通 `BTCUSDT` 与 `ETHUSDT` 基准回测；
  3. 做小范围参数平原敏感性检查（如 EMA/Donchian/ATR 倍数 ±20%）；
  4. 评估并记录结果（若未达标，回到规则评估或调整过滤，严禁盲目拟合）。
- **产出**：`docs/backtest_report.md`（回测与敏感性报告）。
- **验收标准**：**Gate 2** — OOS 区间扣除全部手续费/滑点/资金费率后表现合理、参数平原无断崖式失效、HWM 回撤在可控范围内。

### Day 7：SQLite 持久化与账户级风控引擎
- **任务**：
  1. 实现 `storage.py`（建表：`account_state`、`symbol_state`、`orders`、`positions`、`equity_snapshots`）；
  2. 实现 `risk.py`：单笔 `1%~2%` ATR 定仓、单币种 `<= 5x`、账户总名义敞口上限、总保证金占用上限（`60%`）、组合止损风险上限（`4%~6%`）、同向持仓数限制、`MIN_NOTIONAL`/`stepSize` 向下取整与跳过；
  3. 实现 HWM `20%` 最大回撤熔断（写持久化锁 + 禁止自动解锁）与单日亏损上限。
- **产出**：`storage.py`、`risk.py`、`tests/test_risk.py`。
- **验收标准**：单测覆盖：10U 账户因 `MIN_NOTIONAL` 跳过下单、三标的叠加被总敞口上限截断、净值创新高后 `peak_equity` 上移再跌 20% 触发熔断、重启后熔断锁仍生效。

### Day 8：交易所抽象接口与 `PAPER` 本地模拟撮合器
- **任务**：
  1. 定义 `exchange/base.py` 的 `ExchangeClient` 协议；
  2. 实现 `exchange/paper.py`：接收实时行情与标记价，模拟限价/市价成交、手续费、滑点、止损触发与虚拟账户净值更新，状态落盘 SQLite。
- **产出**：`exchange/base.py`、`exchange/paper.py`。
- **验收标准**：`PAPER` 模式完整跑通“开仓 → 止损 → 移动止损 → 平仓 → 净值更新”，重启进程后虚拟持仓与净值峰值完整恢复。

### Day 9：实时行情流与断线补齐
- **任务**：
  1. 实现 `market_data.py`：REST 历史预热 + WebSocket 实时订阅 `1h`/`4h` K 线与标记价；
  2. 实现心跳监控、指数退避重连与断线期间缺失 K 线 REST 补齐（补齐期间仅更新指标，不补发历史过时开仓单）。
- **产出**：`market_data.py`。
- **验收标准**：模拟断开 WS 数分钟后自动重连，能准确补齐缺失 Bar 并继续在下一根 `1H` 收盘正常触发。

### Day 10：执行引擎、订单状态机与 Telegram Bot
- **任务**：
  1. 实现 `execution.py`：幂等 `client_order_id`、挂单超时撤单、滑点上限检查、部分成交立即补挂止损、止损创建失败重试+锁标的+可选兜底平仓；
  2. 实现 `notifier.py`：Telegram Long Polling，消息标题强制带 `[PAPER]`/`[TESTNET]`/`[LIVE]` 与方向模式，仅响应 `TELEGRAM_ADMIN_CHAT_ID`，支持 `/status`、`/dir`、`/pause`、`/resume`、`/flatten`、`/reset_halt CONFIRM`。
- **产出**：`execution.py`、`notifier.py`、`tests/test_execution.py`。
- **验收标准**：单测覆盖部分成交补止损、超时撤单查单确认、止损创建连续失败触发锁标的+告警；Telegram 白名单外消息被忽略。

### Day 11：`main.py` 集成、Docker 容器化与 `PAPER` 冒烟运行（Gate 3）
- **任务**：
  1. 完成 `main.py` 事件循环串联与优雅退出（SIGINT/SIGTERM）；
  2. 编写 `Dockerfile` 与 `docker-compose.yml`（挂载 `data/`、`logs/`、`config/`，配置 `restart: unless-stopped`）；
  3. 启动 `TRADING_MODE=PAPER` 持续运行至少 24~48 小时观察。
- **产出**：`main.py`、`Dockerfile`、`docker-compose.yml`。
- **验收标准**：**Gate 3** — 容器稳定运行无内存泄漏与未捕获异常；Telegram 推送正常；`/status` 与 `/dir` 指令生效；重启容器后状态与熔断锁完整保留。

### Day 12：`BinanceFuturesClient` 实现与重启对账模块
- **任务**：
  1. 按 Day 1 核实后的官方 API 规范实现 `exchange/binance.py`（REST 签名、限频退避、`set_leverage_and_margin_type`、入场单、条件止损单、撤查单、User Data Stream `listenKey` 续期）；
  2. 实现 `reconciler.py`：启动/重连后强制以交易所真实持仓与挂单校准本地状态，发现无止损裸仓立即告警处置。
- **产出**：`exchange/binance.py`、`reconciler.py`。
- **验收标准**：在 Testnet 跑通 API 签名、逐仓/杠杆设置与只读对账，无权限或参数报错。

### Day 13：`TESTNET` 全链路闭环联调
- **任务**：
  1. 在 Binance Futures Testnet 使用充足模拟本金验证完整闭环：开仓 → 交易所侧挂止损 → 移动止损替换（先建后撤） → 止损触发/手动平仓；
  2. 演练异常场景：人为制造挂单超时、部分成交、止损参数错误（验证锁定标的与告警）、容器强制重启（验证对账）。
- **产出**：Testnet 联调记录与问题修复提交。
- **验收标准**：上述正常与异常演练全部通过，Telegram 告警准确且无重复下单或遗留裸仓。

### Day 14：收尾审查、文档同步与上线前检查单（Gate 4）
- **任务**：
  1. 复核 `.gitignore` 与仓库历史，确认无任何 API Key / Telegram Token 泄露；
  2. 整理 VPS 部署步骤、运维手册与回滚/急停指引（`docs/deployment_runbook.md`）；
  3. 复盘 Testnet 联调日志与 `PAPER` 运行差异，形成后续是否进入 10U 实盘链路测试的评估结论。
- **产出**：`docs/deployment_runbook.md`、Release tag（如 `v0.1.0-testnet`）。
- **验收标准**：**Gate 4** — 所有单元测试通过、Docker 镜像一键启动、`TESTNET` 连续稳定运行无未解缺陷。
