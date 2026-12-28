# 功能实现细化与接口设计说明书（v1.0）

> 对应需求文档：[策略选型与需求草案 v1.5](./strategy_and_requirements.md)  
> 适用范围：MVP 阶段（`BTCUSDT`、`ETHUSDT`；`QQQUSDT` 待 Day 1 接口核验后决定是否纳入）  
> 目标：消除实现歧义，确保 `BACKTEST` / `PAPER` / `TESTNET` / `LIVE` 共用同一套策略、风控与状态机逻辑。

---

## 1. 推荐项目目录结构

```text
Opalwzc/
├── config/
│   ├── config.yaml            # 策略、风控、标的、执行参数（不含密钥）
│   └── config.example.yaml
├── docs/
│   ├── strategy_and_requirements.md
│   ├── implementation_spec.md
│   └── development_plan.md
├── scripts/
│   ├── verify_exchange.py     # Day 1：核验 exchangeInfo、QQQUSDT 与条件单契约
│   └── download_klines.py     # 下载历史 1H/4H K 线与资金费率
├── src/
│   └── opalbot/
│       ├── __init__.py
│       ├── main.py            # 进程入口与模式分发
│       ├── config.py          # Pydantic 配置校验与环境变量加载
│       ├── models.py          # 核心数据结构（Bar/Signal/Order/Position 等）
│       ├── storage.py         # SQLite 持久化（订单/持仓/净值峰值/熔断锁）
│       ├── market_data.py     # REST 历史数据 + WS 实时订阅 + 断线补齐
│       ├── exchange/
│       │   ├── base.py        # ExchangeClient 抽象接口
│       │   ├── binance.py     # Binance Futures REST/WS 实现
│       │   └── paper.py       # PAPER 本地模拟撮合器
│       ├── indicators.py      # EMA / Donchian / ATR(Wilder) 纯函数
│       ├── strategy.py        # 4H EMA + 1H Donchian + Chandelier 策略引擎
│       ├── risk.py            # 单笔/账户级风控、HWM 熔断、单日亏损限制
│       ├── execution.py       # 订单生命周期、超时撤单、部分成交、止损兜底
│       ├── reconciler.py      # 启动/重连对账
│       ├── backtest.py        # 含费用/滑点/资金费率/保守撮合顺序的回测器
│       └── notifier.py        # Telegram Bot 推送与管理指令
├── tests/
│   ├── test_indicators.py
│   ├── test_strategy.py
│   ├── test_risk.py
│   ├── test_backtest.py
│   └── test_execution.py
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── pyproject.toml
└── README.md
```

---

## 2. 核心数据结构（`models.py`）

统一使用 `dataclass` 或 `pydantic.BaseModel`，所有时间戳统一为 **UTC 毫秒整数（`int`）**，所有价格与数量在下单计算阶段建议使用 `Decimal`（避免浮点精度误差导致 Binance 拒单）。

| 模型 | 关键字段 | 说明 |
| :--- | :--- | :--- |
| `SymbolRule` | `symbol`, `status`, `contract_type`, `base_asset`, `quote_asset`, `step_size`, `tick_size`, `min_qty`, `min_notional`, `max_leverage`, `onboard_date` | 启动时从 `exchangeInfo` 动态解析 |
| `Bar` | `symbol`, `interval` (`1h`/`4h`), `open_time`, `close_time`, `open`, `high`, `low`, `close`, `volume`, `is_closed` | 仅 `is_closed=True` 允许驱动策略 |
| `DirectionMode` | `BOTH` / `LONG_ONLY` / `SHORT_ONLY` | 全局默认 + 分标的覆盖 |
| `TradingMode` | `BACKTEST` / `PAPER` / `TESTNET` / `LIVE` | 默认 `PAPER` |
| `Signal` | `symbol`, `bar_close_time`, `action` (`ENTER_LONG`/`ENTER_SHORT`/`EXIT`/`UPDATE_SL`/`HOLD`), `ref_price`, `atr`, `proposed_sl`, `reason` | 由 `StrategyEngine.on_bar()` 输出 |
| `RiskDecision` | `approved: bool`, `quantity: Decimal`, `notional: Decimal`, `leverage: Decimal`, `estimated_risk: Decimal`, `reject_reason: str | None` | 风控拦截必须写明原因码 |
| `OrderIntent` | `client_order_id`, `symbol`, `side` (`BUY`/`SELL`), `order_type` (`LIMIT`/`MARKET`), `quantity`, `price`, `reduce_only`, `timeout_sec`, `max_slippage_bps` | 唯一 `newClientOrderId` 保障幂等 |
| `Position` | `symbol`, `side` (`LONG`/`SHORT`/`FLAT`), `quantity`, `entry_price`, `mark_price`, `unrealized_pnl`, `liquidation_price`, `stop_order_id`, `stop_price`, `highest_close`, `lowest_close` | 单向持仓语义下每标的最多一条活跃记录 |
| `AccountState` | `equity`, `available_balance`, `used_margin`, `peak_equity`, `day_start_equity`, `day_start_date_utc`, `halted: bool`, `halt_reason: str | None` | 持久化于 SQLite，重启不丢失 |

---

## 3. 各模块功能实现细化与内部接口

### 3.1 配置与安全模块（`config.py`）

**实现要求：**
- 所有非敏感参数放 `config/config.yaml`，密钥放 `.env`（严禁进 Git）。
- `TRADING_MODE` 默认 `PAPER`；当 `TRADING_MODE=LIVE` 时启动强制校验：
  1. `LIVE_CONFIRM=true` 必须显式为真；
  2. `BINANCE_LIVE_API_KEY` 与 `BINANCE_LIVE_API_SECRET` 非空且不得与 Testnet 密钥变量同名复用；
  3. 否则进程启动直接抛错退出（Fail Fast）。

**关键配置项（`config.yaml`）：**
```yaml
trading_mode: PAPER          # BACKTEST | PAPER | TESTNET | LIVE
direction_mode: BOTH         # BOTH | LONG_ONLY | SHORT_ONLY
symbols:
  BTCUSDT:
    enabled: true
    direction_override: null # null | BOTH | LONG_ONLY | SHORT_ONLY
    ema_fast: 50
    ema_slow: 200
    donchian_n: 20
    atr_n: 14
    k_init: 2.0
    k_trail: 3.0
  ETHUSDT:
    enabled: true
    direction_override: null
    ema_fast: 50
    ema_slow: 200
    donchian_n: 20
    atr_n: 14
    k_init: 2.0
    k_trail: 3.0

risk:
  risk_per_trade: 0.015             # 1% ~ 2%
  max_symbol_leverage: 5.0
  max_total_leverage: 5.0           # 账户总名义敞口上限
  max_margin_usage_ratio: 0.60      # 总保证金占用上限
  max_portfolio_open_risk: 0.05     # 多仓位同时止损合计亏损上限
  max_same_direction_positions: 2   # 高相关标的同向并发限制
  max_drawdown_halt: 0.20           # 相对 HWM 最大回撤停机线
  daily_loss_limit: 0.04            # 相对 UTC 00:00 净值的单日亏损上限
  halt_position_action: KEEP_SL_AND_HALT  # KEEP_SL_AND_HALT | FLATTEN_ALL

execution:
  entry_order_type: LIMIT_MAKER     # LIMIT_MAKER | MARKET
  order_timeout_sec: 120
  fallback_to_market: false         # 超时是否允许在滑点内转市价
  max_slippage_bps: 12
  sl_trigger_source: MARK_PRICE     # MARK_PRICE | LAST_PRICE
  sl_retry_count: 3
  sl_fail_flatten: true             # 止损创建持续失败时是否尝试市价平仓兜底
  exit_on_trend_flip: false
  sl_update_min_ticks: 1            # 移动止损更新防抖
```

---

### 3.2 行情与数据模块（`market_data.py`）

**实现要求：**
- 启动时拉取 `exchangeInfo` 构造 `dict[str, SymbolRule]`，过滤并校验交易对状态为 `TRADING`。
- 预热历史 K 线：至少拉取 `max(ema_slow + 50, donchian_n + 50)` 根已收盘 `4H` 和 `1H` K 线。
- WebSocket 订阅实时 K 线（`1h`、`4h`）、标记价格（Mark Price）、User Data Stream（`TESTNET`/`LIVE`）。
- **断线补齐**：记录每个 `(symbol, interval)` 最新已收盘 `close_time`；重连后通过 REST 拉取 `(last_close_time, now]` 缺失 K 线，去重排序后按时间顺序补投给策略引擎（补齐历史期间**仅更新指标状态，不补发历史过时开仓单**）。

**内部接口：**
```python
class MarketDataService(Protocol):
    async def load_exchange_rules(self, symbols: list[str]) -> dict[str, SymbolRule]: ...
    async def fetch_historical_klines(
        self, symbol: str, interval: str, start_ms: int, end_ms: int
    ) -> list[Bar]: ...
    async def fetch_funding_rates(
        self, symbol: str, start_ms: int, end_ms: int
    ) -> list[tuple[int, Decimal]]: ...
    async def start_streams(self, on_bar: Callable[[Bar], Awaitable[None]]) -> None: ...
```

---

### 3.3 指标与策略引擎（`indicators.py`、`strategy.py`）

**实现要求：**
- **纯函数无副作用**：`ema(series, period)`、`atr_wilder(high, low, close, period)`、`donchian_prev(high, low, period)`（**强制 `shift(1)`，不含当前 K 线**）。
- **幂等防重**：维护 `last_processed_1h_close: dict[str, int]`，同一 `close_time` 只处理一次。
- **4H 趋势过滤**：
  - `LONG_TREND`：`EMA(50) > EMA(200)` 且 `Close_4H > EMA(50)`
  - `SHORT_TREND`：`EMA(50) < EMA(200)` 且 `Close_4H < EMA(50)`
  - `NEUTRAL`：其余状态
- **1H 入场触发**：
  - 空仓 + `LONG_TREND` + 方向开关允许做多 + `Close_1H > HH(20)` → `ENTER_LONG`
  - 空仓 + `SHORT_TREND` + 方向开关允许做空 + `Close_1H < LL(20)` → `ENTER_SHORT`
- **移动止损（Chandelier Exit，每根 `1H` 收盘计算）**：
  - 多头：`new_sl = max(current_sl, highest_close_since_entry - k_trail * ATR(14))`
  - 空头：`new_sl = min(current_sl, lowest_close_since_entry + k_trail * ATR(14))`
  - 仅当 `abs(new_sl - current_sl) >= tick_size * sl_update_min_ticks` 时输出 `UPDATE_SL`。
- **方向切换**：调用 `set_direction_mode(mode, symbol=None)` 持久化至 SQLite 并推送 Telegram 确认；已有反向持仓保持原止损/移动止损保护，不强行反手。

**内部接口：**
```python
class StrategyEngine:
    def update_4h_bar(self, bar: Bar) -> None: ...
    def on_1h_bar(
        self, bar: Bar, position: Position, direction_mode: DirectionMode
    ) -> Signal: ...
```

---

### 3.4 风控模块（`risk.py`）

**校验流水线（任一不通过即返回 `RiskDecision(approved=False, reject_reason=...)`）：**
1. `HALTED_CHECK`：`account.halted == True` → 拒绝开仓。
2. `DAILY_LOSS_CHECK`：当日 UTC 亏损 `>= daily_loss_limit` → 拒绝开仓。
3. `SYMBOL_COOLDOWN_CHECK`：该标的因止损创建失败或撤单异常被锁定 → 拒绝开仓。
4. `CORRELATION_CHECK`：同方向已有持仓数 `>= max_same_direction_positions` → 拒绝开仓。
5. `ATR_RISK_SIZING`：
   - `sl_dist = abs(entry_price - proposed_sl)`（若 `<= 0` 直接拒绝）
   - `risk_budget = equity * risk_per_trade`
   - `qty_risk = risk_budget / sl_dist`
6. `LEVERAGE_AND_MARGIN_CAP`：
   - 截断至单币种 `max_symbol_leverage * equity / entry_price`
   - 截断至账户剩余总名义敞口 `(max_total_leverage * equity - total_open_notional) / entry_price`
   - 截断至账户剩余保证金预算
   - 截断至组合剩余止损风险预算 `max_portfolio_open_risk * equity - existing_open_risk`
7. `EXCHANGE_PRECISION_CHECK`：
   - 按 `step_size` **向下取整**（`ROUND_DOWN`）
   - 校验 `qty >= min_qty` 且 `qty * entry_price >= min_notional`
   - 校验最终 `qty * sl_dist <= risk_budget * 1.01`（容忍极小舍入）

**熔断逻辑（`check_account_breakers()`）：**
- 每次净值更新时维护 `peak_equity = max(peak_equity, equity)`；
- 若 `(peak_equity - equity) / peak_equity >= max_drawdown_halt`：
  - 写入 SQLite `halted = True`、`halt_reason = "MAX_DRAWDOWN_20%"`、`halt_time`；
  - 触发撤掉全部未成交开仓挂单；
  - 根据 `halt_position_action` 保留止损或执行全平；
  - 发送 Telegram 紧急告警；
  - **人工复位**：仅允许通过 CLI 命令或授权 Telegram `/reset_halt CONFIRM` 手动清除锁。

---

### 3.5 执行与订单状态机（`execution.py`、`exchange/base.py`）

**订单状态机：**
`CREATED -> SUBMITTED -> PARTIALLY_FILLED -> FILLED`  
`SUBMITTED -> CANCELING -> CANCELED / FILLED / EXPIRED`  
`CREATED / SUBMITTED -> REJECTED / ERROR`

**关键处理逻辑：**
1. **幂等 `client_order_id`**：格式建议 `op-{symbol_short}-{bar_ts}-{seq}`（长度须符合 Binance 限制），提交前先落库 `CREATED`。
2. **挂单超时**：异步任务等待 `order_timeout_sec`；未完全成交则发撤单并**查单确认最终成交量 `filled_qty`**。
3. **部分成交立即保护**：只要 `filled_qty > 0`，无论订单是否全部成交，立刻为 `filled_qty` 挂/调整交易所侧止损单。
4. **止损单创建失败兜底**：
   - 指数退避重试 `sl_retry_count` 次；
   - 全部失败后标记该标的 `locked = True`（禁止开新仓），发送最高级别 Telegram 告警；
   - 若 `sl_fail_flatten=True`，立即尝试只减仓市价平仓消除裸仓并告警结果。
5. **替换移动止损单顺序**：先创建新止损单（或按 Binance 当前支持的方式原子修改）→ 确认成功后撤销旧止损单，尽量减少无保护窗口。

**交易所抽象接口（`exchange/base.py`）：**
```python
class ExchangeClient(Protocol):
    async def get_exchange_info(self, symbols: list[str]) -> dict[str, SymbolRule]: ...
    async def get_account_state(self) -> AccountState: ...
    async def get_positions(self) -> list[Position]: ...
    async def get_open_orders(self, symbol: str | None = None) -> list[dict]: ...
    async def set_leverage_and_margin_type(self, symbol: str, leverage: int, isolated: bool = True) -> None: ...
    async def place_entry_order(self, intent: OrderIntent) -> dict: ...
    async def place_stop_loss_order(self, symbol: str, side: str, quantity: Decimal, stop_price: Decimal, trigger_source: str, client_order_id: str) -> dict: ...
    async def cancel_order(self, symbol: str, order_id: str | None = None, client_order_id: str | None = None) -> dict: ...
    async def query_order(self, symbol: str, order_id: str | None = None, client_order_id: str | None = None) -> dict: ...
```

---

### 3.6 重启对账模块（`reconciler.py`）

启动与每次 WS 重连恢复后必须执行：
1. 从 SQLite 读取本地 `AccountState`（含 `peak_equity`、`halted` 锁）与本地记录的挂单/持仓；
2. 从交易所拉取真实持仓、活跃普通挂单、活跃条件单；
3. **差异处置**：
   - 交易所有持仓但本地无记录 → 以交易所为准接管持仓，并检查是否已有止损单，若无则立即告警并按规则补挂或人工介入；
   - 本地有持仓但交易所为空 → 标记本地持仓已平，记录可能为离线期间止损成交，更新收益并告警；
   - 存在孤立挂单 → 告警并按配置清理或保留；
4. 对账完成前**禁止策略引擎产生新开仓**。

---

### 3.7 回测引擎（`backtest.py`）

**必须满足的撮合规则：**
- 数据按 UTC 时间戳严格对齐；
- 信号在 `1H` 收盘产生，按**下一根 `1H` K 线 `open` + 滑点**成交；
- 资金费率按真实历史结算时间点（`funding_time`）落入持仓区间时扣算 `± position_notional * funding_rate`；
- **保守 K 线内顺序**：同一根 `1H` K 线内若 `low <= sl_price <= high`（或跳空越过 `sl_price`），先按 `sl_price`（跳空按 `open`）+ 止损滑点触发平仓，**不得**假设先创出新高再抬高移动止损逃过止损；
- 输出 JSON/Markdown 报告：年化收益、夏普、最大回撤（HWM）、卡玛、胜率、盈亏比、交易笔数、最大连亏、手续费与资金费率明细、分样本内/验证/样本外对比。

---

### 3.8 Telegram 通知与管理指令（`notifier.py`）

**安全约束**：仅响应配置项 `TELEGRAM_ADMIN_CHAT_ID` 白名单内的消息，其他 chat_id 一律忽略。

**推送模板前缀**：`[PAPER]` / `[TESTNET]` / `[LIVE]` + 当前 `direction_mode`。

**支持指令：**
| 指令 | 作用 |
| :--- | :--- |
| `/status` | 查询模式、方向开关、净值、HWM 回撤、当日盈亏、当前持仓与锁定状态 |
| `/dir <BOTH\|LONG_ONLY\|SHORT_ONLY> [SYMBOL]` | 动态切换全局或单标的做多/做空模式 |
| `/pause` / `/resume` | 手动急停开新仓 / 恢复开新仓（不解除 HWM 熔断锁） |
| `/flatten <SYMBOL\|ALL>` | 手动市价平仓（需附 `CONFIRM` 二次确认） |
| `/reset_halt CONFIRM` | 人工解除 20% HWM 熔断锁 |

---

### 3.9 SQLite 持久化表设计（`storage.py`）

- `account_state`：单例行，保存 `peak_equity`, `day_start_equity`, `day_start_date_utc`, `halted`, `halt_reason`, `halt_time`, `paused`, `direction_mode`。
- `symbol_state`：`symbol`, `direction_override`, `locked`, `lock_reason`, `last_1h_close_time`, `last_4h_close_time`。
- `orders`：`client_order_id` (PK), `exchange_order_id`, `symbol`, `role` (`ENTRY`/`SL`/`EXIT`), `side`, `type`, `status`, `req_qty`, `filled_qty`, `avg_price`, `stop_price`, `raw_json`, `created_at`, `updated_at`。
- `positions`：`symbol` (PK), `side`, `quantity`, `entry_price`, `stop_order_id`, `stop_price`, `highest_close`, `lowest_close`, `updated_at`。
- `equity_snapshots`：`ts`, `equity`, `peak_equity`, `drawdown`, `mode`。

---

## 4. 外部接口说明

### 4.1 Binance Futures（USDT-M）接口清单

> **重要提示**：以下是需求与开发阶段需对接的接口类别。由于交易所可能调整路径或参数语义（尤其是**条件单/Algo 订单接口**及 **`QQQUSDT` 等新标的产品属性**），**在 Day 1 必须对照当前 Binance Futures 官方 API 文档逐一核验**并在代码中集中封装在 `exchange/binance.py`，禁止散落硬编码。

| 用途 | 类别 | 说明与核验要点 |
| :--- | :--- | :--- |
| 交易规则与标的核验 | REST Public | 拉取 `exchangeInfo`：核验 `BTCUSDT` / `ETHUSDT` / `QQQUSDT` 的 `status`、`contractType`、`filters`（`LOT_SIZE`、`PRICE_FILTER`、`MIN_NOTIONAL`）与上线时间 |
| 历史 K 线 | REST Public | 拉取 `1h`、`4h` K 线，确认单次返回条数上限与分页参数 |
| 历史资金费率 | REST Public | 拉取结算时间戳与费率，确认结算周期（如 8H 或标的特殊周期） |
| 账户 / 持仓 / 挂单 | REST Signed | 对账与风控校验所需真实净值、保证金、持仓、活跃订单 |
| 设置杠杆与逐仓 | REST Signed | 启动时对启用标的设置逐仓与 `<= 5x` 杠杆 |
| 入场限价 / 市价单 | REST Signed | 传 `newClientOrderId`；确认 `POST_ONLY`（GTX）与撤查单参数 |
| **止损条件单（重点核验）** | REST Signed | **Day 1 核验重点**：确认当前官方文档中条件止损单对应的端点路径、订单类型（如 `STOP_MARKET` 或迁移后的 Algo Order 接口）、`reduceOnly` / `closePosition` / `workingType`（`MARK_PRICE` vs `LAST_PRICE`）允许的参数组合 |
| 实时 K 线 / 标记价 | WebSocket Public | 仅消费 `is_closed=True` K 线事件；关注断线重连与心跳 |
| 订单与持仓推送 | WebSocket User Data | `listenKey` 创建/续期/关闭，实时监听成交与强平事件 |

### 4.2 Telegram Bot API

- `POST https://api.telegram.org/bot<TOKEN>/sendMessage`：发送告警与日报（需处理限流 `429` 与失败重试）。
- `GET https://api.telegram.org/bot<TOKEN>/getUpdates`（Long Polling）：MVP 阶段无需公网 HTTPS 域名即可接收管理指令，必须校验 `chat.id == TELEGRAM_ADMIN_CHAT_ID`。
