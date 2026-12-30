/* Opalbot Web Console Frontend Logic (Vanilla JS, Zero Dependencies) */
(() => {
  'use strict';

  const state = {
    activeView: 'view-monitor',
    klineSymbol: 'BTCUSDT',
    klineInterval: '1h',
    klineBars: [],
    klineHoverIdx: -1,
    btCurve: [],
    btHoverIdx: -1,
    statusData: null,
    serverClockOffsetMs: 0,
    pendingCloseSym: null,
    pendingFlattenAll: false,
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg) {
    const el = $('toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.remove('show'), 3200);
  }

  function fmtTs(ms) {
    if (!ms) return '--';
    const d = new Date(ms);
    return d.toISOString().replace('T', ' ').slice(0, 16);
  }

  function fmtDuration(ms, withSeconds = false) {
    if (ms === null || ms === undefined || ms < 0) return '--';
    const totalSec = Math.floor(ms / 1000);
    const days = Math.floor(totalSec / 86400);
    const hours = Math.floor((totalSec % 86400) / 3600);
    const mins = Math.floor((totalSec % 3600) / 60);
    const secs = totalSec % 60;
    if (days > 0) return `${days}天 ${String(hours).padStart(2, '0')}h ${String(mins).padStart(2, '0')}m`;
    if (withSeconds) return `${String(hours).padStart(2, '0')}h ${String(mins).padStart(2, '0')}m ${String(secs).padStart(2, '0')}s`;
    return `${hours}h ${String(mins).padStart(2, '0')}m`;
  }

  function fmtNum(n, digits = 2) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return '--';
    return Number(n).toLocaleString('en-US', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  async function apiGet(path) {
    const res = await fetch(path, { headers: { Accept: 'application/json' } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  async function apiPost(path, body) {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  /* Navigation & Theme */
  document.querySelectorAll('.nav-tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.nav-tab').forEach((b) => b.classList.remove('active'));
      document.querySelectorAll('.view-panel').forEach((p) => p.classList.remove('active'));
      btn.classList.add('active');
      const target = btn.dataset.target;
      state.activeView = target;
      $(target).classList.add('active');
      if (target === 'view-monitor') drawKlinesCanvas();
      if (target === 'view-backtest') drawBacktestCanvas();
      if (target === 'view-sizer') computeSizer();
    });
  });

  $('btn-toggle-theme').addEventListener('click', () => {
    const cur = document.documentElement.getAttribute('data-theme');
    document.documentElement.setAttribute('data-theme', cur === 'light' ? 'dark' : 'light');
    drawKlinesCanvas();
    drawBacktestCanvas();
  });

  /* Status, Positions & Orders Sync */
  async function refreshAll() {
    try {
      const [status, ordersResp] = await Promise.all([
        apiGet('/api/status'),
        apiGet('/api/orders?limit=25'),
      ]);
      state.statusData = status;
      if (status.server_time_ms) {
        state.serverClockOffsetMs = status.server_time_ms - Date.now();
      }
      renderStatus(status);
      renderOrders(ordersResp.orders || []);
      $('last-sync-label').textContent = `UTC ${fmtTs(status.server_time_ms).slice(11)}`;
    } catch (err) {
      $('last-sync-label').textContent = `连接异常: ${err.message}`;
    }
  }

  function renderStatus(data) {
    const acc = data.account;
    const lim = data.risk_limits;

    const modeBadge = $('badge-trading-mode');
    modeBadge.textContent = data.trading_mode;
    modeBadge.className = `mode-tag ${data.trading_mode.toLowerCase()}`;

    const runBadge = $('badge-run-state');
    if (acc.halted) {
      runBadge.textContent = 'HALTED';
      runBadge.className = 'badge badge-short';
    } else if (acc.paused) {
      runBadge.textContent = 'PAUSED';
      runBadge.className = 'badge badge-neutral';
    } else {
      runBadge.textContent = 'RUNNING';
      runBadge.className = 'badge badge-long';
    }

    const banner = $('halt-alert-banner');
    if (acc.halted) {
      banner.classList.add('visible');
      $('halt-reason-text').textContent = acc.halt_reason || 'MAX_DRAWDOWN_HALT';
    } else {
      banner.classList.remove('visible');
    }

    $('kpi-equity').textContent = fmtNum(acc.equity, 2);
    $('kpi-avail').textContent = `可用: ${fmtNum(acc.available_balance, 2)} | 保证金: ${fmtNum(acc.used_margin, 2)}`;
    $('kpi-dd-limit').textContent = `${lim.max_drawdown_halt_pct}%`;
    $('kpi-peak').textContent = `Peak: ${fmtNum(acc.peak_equity, 2)}`;
    $('kpi-drawdown').textContent = `${fmtNum(acc.drawdown_pct, 2)}%`;

    const ddRatio = Math.min(100, (acc.drawdown_pct / lim.max_drawdown_halt_pct) * 100);
    const ddMeter = $('meter-drawdown');
    ddMeter.style.width = `${ddRatio}%`;
    ddMeter.className = `meter-fill ${ddRatio >= 85 ? 'danger' : ddRatio >= 55 ? 'warn' : ''}`;

    $('kpi-daily-limit').textContent = `${lim.daily_loss_limit_pct}%`;
    $('kpi-day-date').textContent = acc.day_start_date_utc || '--';
    $('kpi-daily-loss').textContent = `${fmtNum(acc.daily_loss_pct, 2)}%`;
    const dlRatio = Math.min(100, (acc.daily_loss_pct / lim.daily_loss_limit_pct) * 100);
    const dlMeter = $('meter-daily-loss');
    dlMeter.style.width = `${dlRatio}%`;
    dlMeter.className = `meter-fill ${dlRatio >= 85 ? 'danger' : dlRatio >= 55 ? 'warn' : ''}`;

    $('kpi-direction').textContent = acc.direction_mode;
    $('kpi-open-notional').textContent = `${fmtNum(acc.total_open_notional, 2)} U`;
    $('kpi-open-risk').textContent = `在途止损风险: ${fmtNum(acc.total_open_risk, 2)} USDT`;

    document.querySelectorAll('#ctrl-global-dir .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.dir === acc.direction_mode);
    });

    const symBox = $('symbols-status-list');
    symBox.innerHTML = '';
    (data.symbols || []).forEach((s) => {
      const div = document.createElement('div');
      div.className = 'symbol-row';
      const lockHtml = s.locked
        ? `<button class="btn btn-danger" style="padding:3px 8px;font-size:11px;" data-unlock="${s.symbol}">解锁 (${s.lock_reason || 'LOCKED'})</button>`
        : `<span class="badge badge-long">正常</span>`;
      div.innerHTML = `
        <div>
          <div class="mono" style="font-weight:600;">${s.symbol}</div>
          <div class="text-muted" style="font-size:11px;">方向: ${s.effective_direction} · DC(${s.donchian_n}) · EMA(${s.ema_fast}/${s.ema_slow})</div>
        </div>
        <div>${lockHtml}</div>
      `;
      symBox.appendChild(div);
    });

    symBox.querySelectorAll('[data-unlock]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        try {
          const r = await apiPost('/api/control', { action: 'unlock_symbol', symbol: btn.dataset.unlock });
          showToast(r.message);
          refreshAll();
        } catch (e) {
          showToast(e.message);
        }
      });
    });

    const openPos = (data.positions || []).filter((p) => p.is_open);
    const flattenBtn = $('btn-ctrl-flatten-all');
    if (flattenBtn) {
      flattenBtn.style.display = openPos.length ? 'inline-flex' : 'none';
    }

    const ptbody = $('tbody-positions');
    if (!openPos.length) {
      ptbody.innerHTML = '<tr><td colspan="10" class="text-muted">当前无活跃持仓（空仓等待突破信号）</td></tr>';
    } else {
      const nowServerMs = Date.now() + state.serverClockOffsetMs;
      ptbody.innerHTML = openPos
        .map((p) => {
          const durMs = p.entry_time ? Math.max(0, nowServerMs - p.entry_time) : (p.holding_ms || 0);
          const upnl = Number(p.unrealized_pnl || 0);
          const isConfirming = state.pendingCloseSym === p.symbol;
          return `
          <tr>
            <td class="mono" style="font-weight:600;">${p.symbol}</td>
            <td><span class="badge ${p.side === 'LONG' ? 'badge-long' : 'badge-short'}">${p.side}</span></td>
            <td class="mono">${p.quantity}</td>
            <td class="mono">${fmtNum(p.entry_price, 2)}</td>
            <td class="mono">${fmtNum(p.mark_price, 2)}</td>
            <td class="mono text-muted">${p.entry_time ? fmtTs(p.entry_time) : '--'}</td>
            <td class="mono" data-entry-ts="${p.entry_time || ''}">${p.entry_time ? fmtDuration(durMs, true) : '--'}</td>
            <td class="mono text-warn">${p.stop_price ? fmtNum(p.stop_price, 2) : '未挂出!'}</td>
            <td class="mono ${upnl >= 0 ? 'text-long' : 'text-short'}" style="font-weight:600;">${upnl >= 0 ? '+' : ''}${fmtNum(upnl, 2)} U</td>
            <td>
              <button class="btn ${isConfirming ? 'btn-danger' : 'btn-warn'}" style="padding:4px 10px;font-size:12px;" data-close-sym="${p.symbol}" type="button">
                ${isConfirming ? '确认市价平仓?' : '手动平仓'}
              </button>
            </td>
          </tr>`;
        })
        .join('');

      ptbody.querySelectorAll('[data-close-sym]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const sym = btn.dataset.closeSym;
          if (state.pendingCloseSym !== sym) {
            state.pendingCloseSym = sym;
            renderStatus(state.statusData);
            clearTimeout(renderStatus._closeConfirmTimer);
            renderStatus._closeConfirmTimer = setTimeout(() => {
              state.pendingCloseSym = null;
              if (state.statusData) renderStatus(state.statusData);
            }, 4000);
            return;
          }
          state.pendingCloseSym = null;
          btn.disabled = true;
          btn.textContent = '平仓中...';
          try {
            const r = await apiPost('/api/control', { action: 'close_position', symbol: sym });
            showToast(r.message);
            refreshAll();
          } catch (e) {
            showToast(e.message);
            refreshAll();
          }
        });
      });
    }
  }

  function tickHoldingDurations() {
    const nowServerMs = Date.now() + state.serverClockOffsetMs;
    document.querySelectorAll('#tbody-positions [data-entry-ts]').forEach((cell) => {
      const ts = Number(cell.dataset.entryTs);
      if (ts > 0) {
        cell.textContent = fmtDuration(Math.max(0, nowServerMs - ts), true);
      }
    });
  }

  function renderOrders(orders) {
    const tbody = $('tbody-orders');
    if (!orders.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="text-muted">SQLite 尚无历史委托记录</td></tr>';
      return;
    }
    tbody.innerHTML = orders
      .map(
        (o) => `
        <tr>
          <td class="mono text-muted">${fmtTs(o.created_at).slice(5)}</td>
          <td class="mono">${o.symbol}</td>
          <td class="mono">${o.role} · <span class="${o.side === 'BUY' ? 'text-long' : 'text-short'}">${o.side}</span></td>
          <td><span class="badge badge-neutral">${o.status}</span></td>
          <td class="mono">${o.filled_qty} / ${o.req_qty}</td>
          <td class="mono">${o.avg_price > 0 ? fmtNum(o.avg_price, 2) : '--'}</td>
        </tr>`
      )
      .join('');
  }

  /* Control Actions */
  $('btn-refresh-now').addEventListener('click', () => {
    refreshAll();
    loadKlines();
  });

  $('btn-ctrl-flatten-all').addEventListener('click', async () => {
    const btn = $('btn-ctrl-flatten-all');
    if (!state.pendingFlattenAll) {
      state.pendingFlattenAll = true;
      btn.textContent = '再次点击确认全平';
      clearTimeout(refreshAll._flattenTimer);
      refreshAll._flattenTimer = setTimeout(() => {
        state.pendingFlattenAll = false;
        btn.textContent = '一键全部平仓 (/flatten)';
      }, 4000);
      return;
    }
    state.pendingFlattenAll = false;
    btn.disabled = true;
    btn.textContent = '全平执行中...';
    try {
      const r = await apiPost('/api/control', { action: 'flatten_all' });
      showToast(r.message);
      refreshAll();
    } catch (e) {
      showToast(e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = '一键全部平仓 (/flatten)';
    }
  });

  $('btn-ctrl-pause').addEventListener('click', async () => {
    try {
      const r = await apiPost('/api/control', { action: 'pause' });
      showToast(r.message);
      refreshAll();
    } catch (e) {
      showToast(e.message);
    }
  });

  $('btn-ctrl-resume').addEventListener('click', async () => {
    try {
      const r = await apiPost('/api/control', { action: 'resume' });
      showToast(r.message);
      refreshAll();
    } catch (e) {
      showToast(e.message);
    }
  });

  document.querySelectorAll('#ctrl-global-dir .seg-btn').forEach((btn) => {
    btn.addEventListener('click', async () => {
      try {
        const r = await apiPost('/api/control', {
          action: 'set_direction',
          direction_mode: btn.dataset.dir,
        });
        showToast(r.message);
        refreshAll();
      } catch (e) {
        showToast(e.message);
      }
    });
  });

  $('btn-ctrl-reset-halt').addEventListener('click', async () => {
    const val = $('input-reset-confirm').value.trim();
    try {
      const r = await apiPost('/api/control', { action: 'reset_halt', confirm: val });
      $('input-reset-confirm').value = '';
      showToast(r.message);
      refreshAll();
    } catch (e) {
      showToast(e.message);
    }
  });

  /* Candlestick + Donchian Canvas Chart */
  async function loadKlines() {
    try {
      const data = await apiGet(
        `/api/klines?symbol=${state.klineSymbol}&interval=${state.klineInterval}&limit=96`
      );
      state.klineBars = data.bars || [];
      $('kline-source-badge').textContent = `${data.symbol} · ${data.interval.toUpperCase()} · DC(${data.donchian_n}) · ${data.source}`;
      drawKlinesCanvas();
    } catch (err) {
      $('kline-source-badge').textContent = `行情加载失败: ${err.message}`;
    }
  }

  document.querySelectorAll('#kline-symbol-group .seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#kline-symbol-group .seg-btn').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      state.klineSymbol = btn.dataset.symbol;
      loadKlines();
    });
  });

  document.querySelectorAll('#kline-interval-group .seg-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#kline-interval-group .seg-btn').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      state.klineInterval = btn.dataset.interval;
      loadKlines();
    });
  });

  function getCssColor(varName) {
    return getComputedStyle(document.documentElement).getPropertyValue(varName).trim();
  }

  function prepCanvas(canvas) {
    const rect = canvas.parentElement.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(260, rect.width);
    const h = Math.max(220, rect.height);
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, w, h };
  }

  function drawKlinesCanvas() {
    const canvas = $('canvas-klines');
    if (!canvas || state.activeView !== 'view-monitor') return;
    const { ctx, w, h } = prepCanvas(canvas);
    ctx.clearRect(0, 0, w, h);

    const bars = state.klineBars;
    if (!bars.length) return;

    const pad = { top: 14, right: 64, bottom: 26, left: 10 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    let minP = Infinity;
    let maxP = -Infinity;
    bars.forEach((b) => {
      minP = Math.min(minP, b.low, b.dc_low ?? b.low);
      maxP = Math.max(maxP, b.high, b.dc_high ?? b.high);
    });
    const span = Math.max(maxP - minP, 1e-6);
    minP -= span * 0.04;
    maxP += span * 0.04;

    const yOf = (p) => pad.top + ((maxP - p) / (maxP - minP)) * plotH;
    const stepX = plotW / bars.length;

    const borderCol = getCssColor('--border-hairline') || '#2a2f3a';
    const mutedCol = getCssColor('--text-muted') || '#7a8291';
    const longCol = getCssColor('--status-long') || '#24b47e';
    const shortCol = getCssColor('--status-short') || '#e54861';
    const tealCol = getCssColor('--accent-teal') || '#1aa3b8';
    const amberCol = getCssColor('--accent-amber') || '#f5a623';

    ctx.strokeStyle = borderCol;
    ctx.lineWidth = 1;
    ctx.font = '11px JetBrains Mono, monospace';
    ctx.fillStyle = mutedCol;
    for (let i = 0; i <= 4; i++) {
      const val = maxP - ((maxP - minP) * i) / 4;
      const y = Math.round(yOf(val)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText(fmtNum(val, val > 1000 ? 0 : 2), w - pad.right + 6, y + 4);
    }

    // Donchian upper & lower bands
    const drawBand = (key, color) => {
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      let started = false;
      bars.forEach((b, i) => {
        if (b[key] === null || b[key] === undefined) return;
        const x = pad.left + i * stepX + stepX * 0.5;
        const y = yOf(b[key]);
        if (!started) {
          ctx.moveTo(x, y);
          started = true;
        } else {
          ctx.lineTo(x, y);
        }
      });
      ctx.stroke();
    };
    drawBand('dc_high', tealCol);
    drawBand('dc_low', amberCol);

    // Candlesticks
    const bodyW = Math.max(2, stepX * 0.62);
    bars.forEach((b, i) => {
      const cx = pad.left + i * stepX + stepX * 0.5;
      const isUp = b.close >= b.open;
      const col = isUp ? longCol : shortCol;
      ctx.strokeStyle = col;
      ctx.fillStyle = col;
      ctx.lineWidth = 1;

      ctx.beginPath();
      ctx.moveTo(cx, yOf(b.high));
      ctx.lineTo(cx, yOf(b.low));
      ctx.stroke();

      const yOpen = yOf(b.open);
      const yClose = yOf(b.close);
      const top = Math.min(yOpen, yClose);
      const bh = Math.max(1.5, Math.abs(yClose - yOpen));
      ctx.fillRect(cx - bodyW / 2, top, bodyW, bh);
    });

    // Time axis labels
    [0, Math.floor(bars.length / 2), bars.length - 1].forEach((idx) => {
      if (!bars[idx]) return;
      const x = pad.left + idx * stepX;
      ctx.fillStyle = mutedCol;
      ctx.fillText(fmtTs(bars[idx].open_time).slice(5, 16), Math.min(x, w - pad.right - 75), h - 6);
    });

    if (state.klineHoverIdx >= 0 && state.klineHoverIdx < bars.length) {
      const hb = bars[state.klineHoverIdx];
      const hx = Math.round(pad.left + state.klineHoverIdx * stepX + stepX * 0.5) + 0.5;
      ctx.strokeStyle = mutedCol;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, pad.top);
      ctx.lineTo(hx, h - pad.bottom);
      ctx.stroke();
      ctx.setLineDash([]);
      $('kline-hover-readout').textContent =
        `${fmtTs(hb.open_time)} UTC | O:${fmtNum(hb.open)} H:${fmtNum(hb.high)} L:${fmtNum(hb.low)} C:${fmtNum(hb.close)} | ` +
        `DC上轨:${hb.dc_high ? fmtNum(hb.dc_high) : '--'} DC下轨:${hb.dc_low ? fmtNum(hb.dc_low) : '--'}`;
    }
  }

  $('canvas-klines').addEventListener('mousemove', (ev) => {
    const bars = state.klineBars;
    if (!bars.length) return;
    const rect = ev.target.getBoundingClientRect();
    const plotW = rect.width - 74;
    const relX = ev.clientX - rect.left - 10;
    const idx = Math.floor((relX / plotW) * bars.length);
    if (idx >= 0 && idx < bars.length) {
      state.klineHoverIdx = idx;
      drawKlinesCanvas();
    }
  });

  /* Backtest Runner & Dual Equity/Drawdown Chart */
  async function executeBacktest() {
    const btn = $('btn-run-backtest');
    btn.disabled = true;
    btn.textContent = '计算中...';
    try {
      const payload = {
        symbol: $('bt-symbol').value,
        days: Number($('bt-days').value),
        direction_mode: $('bt-direction').value,
        initial_equity: Number($('bt-equity').value),
        risk_per_trade: Number($('bt-risk').value),
        donchian_n: Number($('bt-donchian').value),
        k_init: Number($('bt-k-init').value),
        k_trail: Number($('bt-k-trail').value),
        max_drawdown_halt: Number($('bt-dd-halt').value),
      };
      const resp = await apiPost('/api/backtest', payload);
      const r = resp.result;
      state.btCurve = r.equity_curve || [];

      const retEl = $('bt-res-return');
      retEl.textContent = `${fmtNum(r.final_equity, 2)} U (${r.total_return_pct >= 0 ? '+' : ''}${r.total_return_pct}%)`;
      retEl.className = `kpi-value ${r.total_return_pct >= 0 ? 'text-long' : 'text-short'}`;
      $('bt-res-ann').textContent = `年化收益: ${r.annualized_return_pct >= 0 ? '+' : ''}${r.annualized_return_pct}% | 毛利: ${fmtNum(r.gross_pnl, 2)} U`;
      $('bt-res-sharpe').textContent = `${fmtNum(r.sharpe_ratio, 2)}`;
      $('bt-res-calmar').textContent = `Calmar: ${fmtNum(r.calmar_ratio, 2)} | 最大连亏: ${r.max_consecutive_losses} 笔`;
      $('bt-res-dd').textContent = `${fmtNum(r.max_drawdown_pct, 2)}%`;
      $('bt-res-halt').textContent = r.halted ? '触发 20% HWM 熔断停机' : '全程未触发熔断';
      $('bt-res-trades').textContent = `${r.trade_count} 笔 · 胜率 ${r.win_rate_pct}% · PF ${r.profit_factor}`;
      $('bt-res-fees').textContent = `手续费: ${fmtNum(r.total_fees, 2)} U | 资金费: ${fmtNum(r.total_funding_pnl, 2)} U`;

      const tbody = $('tbody-bt-trades');
      const trades = (r.trades || []).slice().reverse();
      if (!trades.length) {
        tbody.innerHTML = '<tr><td colspan="11" class="text-muted">该区间无触发成交</td></tr>';
      } else {
        tbody.innerHTML = trades
          .map(
            (t) => `
            <tr>
              <td class="mono text-muted">${fmtTs(t.entry_time)}</td>
              <td class="mono text-muted">${fmtTs(t.exit_time)}</td>
              <td class="mono">${fmtDuration(t.holding_ms ?? (t.exit_time - t.entry_time))}</td>
              <td><span class="badge ${t.side === 'LONG' ? 'badge-long' : 'badge-short'}">${t.side}</span></td>
              <td class="mono">${fmtNum(t.entry_price, 2)}</td>
              <td class="mono">${fmtNum(t.exit_price, 2)}</td>
              <td class="mono">${t.quantity}</td>
              <td class="mono">${fmtNum(t.gross_pnl, 2)}</td>
              <td class="mono text-muted">-${fmtNum(t.fees, 2)}</td>
              <td class="mono">${fmtNum(t.funding_pnl, 2)}</td>
              <td class="mono ${t.net_pnl >= 0 ? 'text-long' : 'text-short'}" style="font-weight:600;">${t.net_pnl >= 0 ? '+' : ''}${fmtNum(t.net_pnl, 2)}</td>
            </tr>`
          )
          .join('');
      }
      drawBacktestCanvas();
      showToast(`${r.symbol} ${r.days}天保守回测完成`);
    } catch (err) {
      showToast(`回测失败: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = '运行保守回测';
    }
  }

  $('btn-run-backtest').addEventListener('click', executeBacktest);

  function drawBacktestCanvas() {
    const canvas = $('canvas-backtest');
    if (!canvas || state.activeView !== 'view-backtest') return;
    const { ctx, w, h } = prepCanvas(canvas);
    ctx.clearRect(0, 0, w, h);

    const pts = state.btCurve;
    if (!pts.length) return;

    const pad = { top: 14, right: 66, bottom: 26, left: 12 };
    const plotW = w - pad.left - pad.right;
    const eqH = (h - pad.top - pad.bottom) * 0.68;
    const ddTop = pad.top + eqH + 12;
    const ddH = h - ddTop - pad.bottom;

    let minEq = Infinity;
    let maxEq = -Infinity;
    let maxDd = 5;
    pts.forEach((p) => {
      minEq = Math.min(minEq, p.equity);
      maxEq = Math.max(maxEq, p.equity);
      maxDd = Math.max(maxDd, p.drawdown_pct);
    });
    const eqSpan = Math.max(maxEq - minEq, 1);
    minEq -= eqSpan * 0.06;
    maxEq += eqSpan * 0.06;

    const xOf = (i) => pad.left + (i / Math.max(1, pts.length - 1)) * plotW;
    const yEq = (v) => pad.top + ((maxEq - v) / (maxEq - minEq)) * eqH;
    const yDd = (d) => ddTop + (d / maxDd) * ddH;

    const borderCol = getCssColor('--border-hairline') || '#2a2f3a';
    const mutedCol = getCssColor('--text-muted') || '#7a8291';
    const tealCol = getCssColor('--accent-teal') || '#1aa3b8';
    const shortCol = getCssColor('--status-short') || '#e54861';

    ctx.strokeStyle = borderCol;
    ctx.fillStyle = mutedCol;
    ctx.font = '11px JetBrains Mono, monospace';
    for (let i = 0; i <= 3; i++) {
      const val = maxEq - ((maxEq - minEq) * i) / 3;
      const y = Math.round(yEq(val)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText(fmtNum(val, 0), w - pad.right + 6, y + 4);
    }

    // Equity line
    ctx.strokeStyle = tealCol;
    ctx.lineWidth = 2;
    ctx.beginPath();
    pts.forEach((p, i) => {
      const x = xOf(i);
      const y = yEq(p.equity);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // Underwater drawdown area
    ctx.fillStyle = 'rgba(229, 72, 97, 0.18)';
    ctx.strokeStyle = shortCol;
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.moveTo(xOf(0), ddTop);
    pts.forEach((p, i) => ctx.lineTo(xOf(i), yDd(p.drawdown_pct)));
    ctx.lineTo(xOf(pts.length - 1), ddTop);
    ctx.closePath();
    ctx.fill();

    ctx.beginPath();
    pts.forEach((p, i) => {
      if (i === 0) ctx.moveTo(xOf(i), yDd(p.drawdown_pct));
      else ctx.lineTo(xOf(i), yDd(p.drawdown_pct));
    });
    ctx.stroke();
    ctx.fillStyle = mutedCol;
    ctx.fillText(`-${fmtNum(maxDd, 1)}%`, w - pad.right + 6, ddTop + ddH);
  }

  /* ATR Position Sizer Calculator */
  function computeSizer() {
    const sym = $('sz-symbol').value;
    const eq = Number($('sz-equity').value) || 0;
    const riskPct = (Number($('sz-risk-pct').value) || 0) / 100;
    const px = Number($('sz-price').value) || 1;
    const atr = Number($('sz-atr').value) || 1;
    const kInit = Number($('sz-k-init').value) || 2;

    const minNotional = sym === 'BTCUSDT' ? 50 : 20;
    const stepSize = 0.001;
    const maxLev = 5.0;

    const riskBudget = eq * riskPct;
    const slDist = atr * kInit;
    const qtyByRisk = slDist > 0 ? riskBudget / slDist : 0;
    const qtyByLev = (eq * maxLev) / px;
    const rawQty = Math.min(qtyByRisk, qtyByLev);
    const roundedQty = Math.floor(rawQty / stepSize) * stepSize;
    const notional = roundedQty * px;
    const effLev = eq > 0 ? notional / eq : 0;
    const estLoss = roundedQty * slDist;

    let approved = true;
    let rejectReason = '';
    if (roundedQty < stepSize) {
      approved = false;
      rejectReason = `BELOW_MIN_QTY: 向下取整后数量 ${roundedQty.toFixed(4)} 小于最小步进 ${stepSize}`;
    } else if (notional < minNotional) {
      approved = false;
      rejectReason = `BELOW_MIN_NOTIONAL: 名义价值 ${fmtNum(notional, 2)} USDT 低于币安正式网门槛 ${minNotional} USDT`;
    }

    $('sz-output-box').innerHTML = `
      <div style="margin-bottom:12px;">
        <span class="badge ${approved ? 'badge-long' : 'badge-short'}" style="font-size:13px;padding:4px 10px;">
          ${approved ? 'APPROVED · 允许下单' : 'SKIPPED · 风控拦截跳过'}
        </span>
      </div>
      ${!approved ? `<div class="text-short mono" style="font-size:12px;margin-bottom:12px;">${rejectReason}</div>` : ''}
      <div class="symbol-row"><span>单笔最大允许亏损预算</span><strong class="mono">${fmtNum(riskBudget, 2)} USDT</strong></div>
      <div class="symbol-row"><span>初始止损价差 (${kInit} × ATR)</span><strong class="mono">${fmtNum(slDist, 2)} USDT</strong></div>
      <div class="symbol-row"><span>stepSize(0.001) 向下取整数量</span><strong class="mono">${roundedQty.toFixed(3)} ${sym.replace('USDT', '')}</strong></div>
      <div class="symbol-row"><span>头寸名义价值 (Notional)</span><strong class="mono">${fmtNum(notional, 2)} USDT</strong></div>
      <div class="symbol-row"><span>实际有效杠杆 (上限 5.0x)</span><strong class="mono">${fmtNum(effLev, 2)}x</strong></div>
      <div class="symbol-row"><span>触发止损预计亏损 (未含滑点)</span><strong class="mono">${fmtNum(estLoss, 2)} USDT</strong></div>
    `;
  }

  ['sz-symbol', 'sz-equity', 'sz-risk-pct', 'sz-price', 'sz-atr', 'sz-k-init'].forEach((id) => {
    $(id).addEventListener('input', () => {
      if (id === 'sz-symbol') {
        if ($('sz-symbol').value === 'BTCUSDT') {
          $('sz-price').value = 48670;
          $('sz-atr').value = 380;
        } else {
          $('sz-price').value = 1560;
          $('sz-atr').value = 18;
        }
      }
      computeSizer();
    });
  });

  window.addEventListener('resize', () => {
    drawKlinesCanvas();
    drawBacktestCanvas();
  });

  // Initial load
  refreshAll();
  loadKlines();
  computeSizer();
  setInterval(tickHoldingDurations, 1000);
  setInterval(refreshAll, 10000);
})();
