# 部署、测试与运维手册（Runbook）

> 适用版本：`v0.1.0`（MVP：`BTCUSDT`、`ETHUSDT`；默认 `PAPER` 模式）

---

## 1. 本地 PyCharm（Python 3.15）快速上手

本仓库核心代码采用 **Python 纯标准库实现**（零编译依赖），兼容 Python 3.12 ~ 3.15。

```bash
git pull origin main

# 1) 运行全部单元测试（无需额外安装依赖）
PYTHONPATH=src python -m unittest discover -s tests -v

# 2) 复核正式网 exchangeInfo（需可访问 fapi.binance.com 的网络）
python scripts/verify_exchange.py

# 3) 配置与安全检查（默认 PAPER）
PYTHONPATH=src python -m opalbot.main --config config/config.example.json --once-check
```

---

## 2. 历史数据下载与回测（Gate 2）

```bash
# 下载正式网（或加 --testnet 使用测试网）最近 365 天 1H/4H K线与资金费率
python scripts/download_klines.py --symbols BTCUSDT ETHUSDT --days 365 --out-dir data

# 执行保守回测（含 VIP0 手续费、滑点、资金费率、同根 K 线先止损后更新极值）
PYTHONPATH=src python -m opalbot.main \
  --config config/config.example.json \
  --backtest --data-dir data --equity 10000
```

---

## 3. 切换运行模式与防误触保护

1. **复制环境变量模板**：
   ```bash
   cp .env.example .env
   ```
2. **默认 `PAPER`**：无需填写 Binance API Key，仅在本地 SQLite (`data/opalbot.db`) 模拟撮合与记账。
3. **`TESTNET` 联调**：
   - 设置 `TRADING_MODE=TESTNET`
   - 填写 `BINANCE_TESTNET_API_KEY` 与 `BINANCE_TESTNET_API_SECRET`
4. **`LIVE` 实盘（高危，需双重确认）**：
   - 设置 `TRADING_MODE=LIVE`
   - 显式设置 `LIVE_CONFIRM=true`
   - 填写**独立**的 `BINANCE_LIVE_API_KEY` 与 `BINANCE_LIVE_API_SECRET`（严禁开启提现权限、务必绑定 VPS 固定 IP 白名单）
   - 若复用 Testnet 密钥或未设 `LIVE_CONFIRM=true`，程序启动会**直接报错退出**。

---

## 4. Docker + 海外 VPS 部署（推荐新加坡 / 东京）

```bash
# 在 VPS 上拉取代码并配置 .env / config/
git clone https://github.com/Dream233132/Opalwzc.git
cd Opalwzc
cp .env.example .env
mkdir -p data logs

# 启动容器（后台运行，异常自动重启）
docker compose up -d --build

# 查看日志
docker compose logs -f opalbot
```

---

## 5. 急停与熔断人工复位流程

- **暂停新开仓**：Telegram 发送 `/pause`（恢复 `/resume`）。
- **HWM 20% 回撤熔断**：触发后 `halted=1` 会**持久化在 `data/opalbot.db`**，容器重启不会自动解除。
  - 先检查交易所真实持仓与挂单，确认风险原因；
  - 确认无误后通过授权 Telegram 账号发送 `/reset_halt CONFIRM`（或在代码中调用 `RiskManager.reset_halt(state, "CONFIRM")`）方可解除。
- **重要提醒**：`STOP_MARKET` 等条件单已按 2025-12-09 后 Binance 官方规范走 **`POST /fapi/v1/algoOrder`** 接口；Post-Only 挂单走 **`LIMIT + GTX`**。
