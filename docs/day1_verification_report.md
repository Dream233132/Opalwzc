# Day 1 核验报告：交易对可用性与 Binance 条件单接口规范

> 执行日期：2026-12-28  
> 核验脚本：[`scripts/verify_exchange.py`](../scripts/verify_exchange.py)（纯标准库实现，兼容 Python 3.12+ / Python 3.15）  
> 运行说明：远端云端环境访问正式网 `https://fapi.binance.com` 返回 `HTTP 451`（IP 地域限制），因此本次实时 `exchangeInfo` 数据采自 **Binance Futures Testnet** (`https://testnet.binancefuture.com`)；**请在你的海外 VPS 或本地代理环境下执行 `python scripts/verify_exchange.py` 复核正式网精度与 `minNotional`（测试网与正式网过滤器可能存在差异）**。

---

## 1. 交易对实测核验（Testnet `exchangeInfo` + 官方公告）

- **Server Time**：`2026-12-28 01:01:01 UTC`
- **Total Symbols**：`746`
- **QQQ Matches**：`['QQQUSDT']`

| 指标 | `BTCUSDT` | `ETHUSDT` | `QQQUSDT` |
| :--- | :--- | :--- | :--- |
| **是否存在** | `True` | `True` | `True` |
| **状态 (`status`)** | `TRADING` | `TRADING` | `TRADING` |
| **合约类型 (`contractType`)** | `PERPETUAL` | `PERPETUAL` | **`TRADIFI_PERPETUAL`** |
| **标的类型 (`underlyingType`)** | `COIN` | `COIN` | **`EQUITY` (`['TradFi']`)** |
| **上线时间 (`onboardDate`)** | `2019-09-25 08:00:00 UTC` | `2019-09-25 08:00:00 UTC` | **`2026-04-06 13:30:00 UTC`** |
| **价格步进 (`tickSize`)** | `0.10` | `0.01` | `0.01000` |
| **数量步进 (`stepSize`)** | `0.0001` | `0.001` | `0.01` |
| **最小数量 (`minQty`)** | `0.0001` | `0.001` | `0.01` |
| **最小名义价值 (`minNotional`)** | `50` USDT（Testnet） | `20` USDT（Testnet） | `5` USDT（Testnet） |
| **Testnet 最早 1H K线** | `2019-09-02` | `2019-11-20` | `2026-06-16` |
| **资金费率周期** | `8.0 h` | `8.0 h` | `8.0 h`（官方公告豁免 8.1 缩周期规则） |

### 核验结论与 MVP 决策
1. **`QQQUSDT` 确为当前可交易的 U本位永续合约**（币安 2026-04-02 公告、2026-04-06 13:30 UTC 上线，最高 10x 杠杆，属于 `TRADIFI_PERPETUAL` / `EQUITY` 类别）。
2. **MVP 阶段仍锁定仅做 `BTCUSDT` + `ETHUSDT`**：
   - `QQQUSDT` 上线仅约 **8.5 个月**，不足以支撑多轮牛熊样本外（OOS）回测验收；
   - `QQQUSDT` 保留在扩展清单，待 MVP 稳定后再单独做美股时段/流动性与跨市场相关性评估。
3. **10U 账户现实提示（再次确认）**：按 Testnet `minNotional`（`BTCUSDT=50`、`ETHUSDT=20`），`10 USDT` 本金在 `1%~2%` 单笔风险（`0.10~0.20 USDT`）下将触发“低于最小下单量跳过交易”保护，因此 10U 实盘阶段仅适合链路验证。

---

## 2. Binance Futures（USDⓈ-M）条件单接口官方规范核验

通过 Binance 官方开发者文档与变更日志确认以下 **关键变更（直接影响 Day 12 `exchange/binance.py` 实现）**：

1. **条件单已强制迁移至 Algo Order 接口（关键！）**
   - 自 **2025-12-09** 起，所有条件单类型（`STOP`、`STOP_MARKET`、`TAKE_PROFIT`、`TAKE_PROFIT_MARKET`、`TRAILING_STOP_MARKET`）**必须使用 Algo Order 接口**：
     - 下单：`POST /fapi/v1/algoOrder`
     - 查单：`GET /fapi/v1/algoOrder`（按 `algoId` 或 `clientAlgoId`）
     - 撤单：`DELETE /fapi/v1/algoOrder`
   - 若继续将 `STOP_MARKET` 发往旧接口 `POST /fapi/v1/order`，币安会返回错误码 **`-4120`（`STOP_ORDER_SWITCH_ALGO`）**。
   - 关键参数（`CONDITIONAL`）：`algoType=CONDITIONAL`、`type=STOP_MARKET`、`triggerPrice`、`reduceOnly`（或 `closePosition`）、`workingType`（`MARK_PRICE` / `LAST_PRICE`）、`clientAlgoId`。
2. **Maker（Post-Only）挂单语法区别**
   - Binance USDⓈ-M Futures **没有** Spot 的 `LIMIT_MAKER` 类型；Post-Only 挂单必须使用 **`type=LIMIT` + `timeInForce=GTX`**。
3. **条件单保证金规则**
   - 挂出条件单时**不预占保证金**，触发时才校验可用保证金；若不足会被拒单，因此必须监控账户保证金占用率（已纳入 `FR-3`：`<= 60%`）。
4. **已锁定的默认配置参数**
   - 止损触发价格源：`sl_trigger_source = MARK_PRICE`（避免最新价极端插针误扫）
   - 单日亏损上限：`daily_loss_limit = 0.04`（相对当日 UTC 00:00 净值 `4%`）
   - 熔断后已有持仓默认动作：`halt_position_action = KEEP_SL_AND_HALT`

---

## 3. 你在 PyCharm（Python 3.15）复核正式网的命令

在本地拉取最新代码后，在 PyCharm 终端运行：

```bash
# 复核正式网（需要可访问 Binance 的网络环境）
python scripts/verify_exchange.py

# 若正式网受限，可先跑测试网验证脚本
python scripts/verify_exchange.py --testnet
```

---

## 4. Gate 1 进度

- [x] `scripts/verify_exchange.py` 已编写并实测通过（Testnet）
- [x] `QQQUSDT` 可交易性与历史区间已确认（`TRADIFI_PERPETUAL`，2026-04-06 上线，MVP 暂不纳入）
- [x] Binance 条件单最新官方规范（`POST /fapi/v1/algoOrder` + `GTX`）已确认并记录
- [x] `sl_trigger_source`（`MARK_PRICE`）与 `daily_loss_limit`（`4%`）已锁定
- [x] 正式网 `scripts/verify_exchange.py` 已于 `2026-12-29` 实测复核通过（正式网 `Total Symbols=983`；注意正式网 `BTCUSDT` 的 `stepSize=0.001`、`minQty=0.001`、`minNotional=50`，`ETHUSDT` 的 `stepSize=0.001`、`minQty=0.001`、`minNotional=20`，已同步对齐 `main.py` 回测规则）
