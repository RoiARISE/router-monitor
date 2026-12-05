(() => {
  'use strict';

  const REFRESH_INTERVAL_SEC = 60;
  const PROBE_CARDS = [
    ['icmp_lan', 'LAN Ping'],
    ['icmp_ext_v4', '外部 IPv4 Ping'],
    ['icmp_ext_v6', '外部 IPv6 Ping'],
    ['dns_router', 'ルーター DNS'],
    ['dns_ext', '外部 DNS'],
    ['http_ext', 'HTTP 接続'],
  ];

  let selectedRange = '24h';
  let latestData = null;
  let lastEtag = '';
  let countdown = REFRESH_INTERVAL_SEC;
  let countdownTimer = null;

  function clearChildren(el) {
    while (el && el.firstChild) {
      el.removeChild(el.firstChild);
    }
  }

  function toEpochSec(ts) {
    if (typeof ts === 'number' && Number.isFinite(ts)) return ts;
    if (typeof ts === 'string' && ts) {
      const ms = Date.parse(ts);
      if (Number.isFinite(ms)) return ms / 1000;
    }
    return null;
  }

  function fmtTs(iso) {
    if (!iso) return '--';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString('ja-JP', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    });
  }

  function fmtRelativeAge(ageSeconds) {
    if (typeof ageSeconds !== 'number' || !Number.isFinite(ageSeconds)) return '--';
    if (ageSeconds < 60) return `${Math.max(0, Math.round(ageSeconds))}秒前`;
    const mins = Math.floor(ageSeconds / 60);
    if (mins < 60) return `${mins}分前`;
    const hours = Math.floor(mins / 60);
    const remMins = mins % 60;
    if (hours < 24) return remMins > 0 ? `${hours}時間${remMins}分前` : `${hours}時間前`;
    const days = Math.floor(hours / 24);
    return `${days}日前`;
  }

  function fmtDuration(sec) {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) return '--';
    const s = Math.round(sec);
    if (s < 60) return `${s}秒`;
    const m = Math.floor(s / 60);
    const rs = s % 60;
    if (m < 60) return rs > 0 ? `${m}分${rs}秒` : `${m}分`;
    const h = Math.floor(m / 60);
    const rm = m % 60;
    return rm > 0 ? `${h}時間${rm}分` : `${h}時間`;
  }

  function fmtRtt(val) {
    if (typeof val !== 'number' || !Number.isFinite(val)) return '--';
    return val >= 100 ? `${Math.round(val)} ms` : `${val.toFixed(1)} ms`;
  }

  function fmtPct(val) {
    if (typeof val !== 'number' || !Number.isFinite(val)) return '--';
    return `${val.toFixed(1)}%`;
  }

  function fmtAxisTime(tsSec, spanSec) {
    const d = new Date(tsSec * 1000);
    if (Number.isNaN(d.getTime())) return '';
    if (spanSec > 36 * 3600) {
      return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:00`;
    }
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }

  function setBanner(id, text) {
    const el = document.getElementById(id);
    if (!el) return;
    if (!text) {
      el.textContent = '';
      el.classList.remove('visible');
    } else {
      el.textContent = text;
      el.classList.add('visible');
    }
  }

  function makeCard(label, value, sub, cls = '', valueText = false) {
    const card = document.createElement('div');
    card.className = 'card';

    const lblEl = document.createElement('div');
    lblEl.className = 'card-label';
    lblEl.textContent = label;

    const valEl = document.createElement('div');
    valEl.className = `card-value ${valueText ? 'card-value-text ' : ''}${cls}`.trim();
    valEl.textContent = String(value);

    const subEl = document.createElement('div');
    subEl.className = 'card-sub';
    subEl.textContent = String(sub);

    card.appendChild(lblEl);
    card.appendChild(valEl);
    card.appendChild(subEl);
    return card;
  }

  function renderHeaderStatus(data) {
    const dot = document.getElementById('status-dot');
    const pill = document.getElementById('monitor-pill');
    const updatedEl = document.getElementById('last-updated');

    const status = (data && data.status) || {};
    const stale = Boolean(data && data.stale);
    const ageSeconds = typeof data.age_seconds === 'number' ? data.age_seconds : null;

    if (updatedEl) {
      const ageTxt = ageSeconds !== null ? ` (${fmtRelativeAge(ageSeconds)})` : '';
      updatedEl.textContent = `最終更新: ${fmtTs(data.generated_at)}${ageTxt}`;
    }

    if (stale) {
      const mins = ageSeconds !== null ? Math.max(1, Math.round(ageSeconds / 60)) : 0;
      setBanner(
        'stale-banner',
        `最終更新から ${mins}分 経過しています。自宅回線がオフライン、または送信停止中の可能性があります。`
      );
      if (dot) dot.className = 'dot error';
      if (pill) {
        pill.textContent = '更新停止 / オフライン疑い';
        pill.className = 'monitor-pill error';
      }
      return;
    }

    setBanner('stale-banner', '');
    const routerOk = status.router_ok !== false;
    const extOk = status.external_ok !== false;
    const state = String(status.monitor_state || 'ok').toLowerCase();

    if (!routerOk || !extOk || state === 'down' || state === 'error' || state === 'rebooting' || state === 'offline') {
      if (dot) dot.className = 'dot error';
      if (pill) {
        pill.textContent =
          state === 'rebooting' ? 'ルーター再起動中' : state === 'offline' ? '監視停止中' : '回線異常検知';
        pill.className = 'monitor-pill error';
      }
    } else if (status.stability_level === 'warn' || state === 'warn' || state === 'degraded') {
      if (dot) dot.className = 'dot warn';
      if (pill) {
        pill.textContent = '注意（品質低下）';
        pill.className = 'monitor-pill warn';
      }
    } else {
      if (dot) dot.className = 'dot';
      if (pill) {
        pill.textContent = '正常稼働中';
        pill.className = 'monitor-pill';
      }
    }
  }

  function renderSummary(data) {
    const cardsEl = document.getElementById('summary-cards');
    const dateEl = document.getElementById('summary-date');
    if (!cardsEl) return;

    const st = (data && data.status) || {};
    if (dateEl) {
      dateEl.textContent = st.today_date ? `集計日: ${st.today_date}` : '';
    }

    clearChildren(cardsEl);

    const stateMap = {
      ok: '正常',
      normal: '正常',
      running: '正常監視中',
      warn: '注意',
      degraded: '品質低下',
      down: '障害発生中',
      rebooting: '再起動中',
      cooldown: '復旧待機中',
      offline: '監視停止',
    };
    const rawState = String(st.monitor_state || 'unknown').toLowerCase();
    const stateLabel = stateMap[rawState] || String(st.monitor_state || '不明');
    const stateCls =
      st.router_ok === false ||
      st.external_ok === false ||
      rawState === 'down' ||
      rawState === 'rebooting' ||
      rawState === 'offline'
        ? 'red'
        : rawState === 'warn' || rawState === 'degraded'
        ? 'orange'
        : 'green';
    const routerTxt = st.router_ok === false ? '異常' : '正常';
    const extTxt = st.external_ok === false ? '異常' : '正常';

    cardsEl.appendChild(
      makeCard('監視ステータス', stateLabel, `ルーター: ${routerTxt} / 外部回線: ${extTxt}`, stateCls, true)
    );

    const rate = typeof st.today_success_rate === 'number' ? st.today_success_rate : null;
    const rateVal = rate !== null ? `${rate.toFixed(2)}%` : '--';
    const rateCls =
      st.stability_level === 'good' || (rate !== null && rate >= 99.5)
        ? 'green'
        : st.stability_level === 'warn' || (rate !== null && rate >= 95)
        ? 'orange'
        : rate !== null
        ? 'red'
        : 'muted';
    const stabSub = st.stability_label ? `評価: ${st.stability_label}` : '本日の疎通成功率';
    cardsEl.appendChild(makeCard('今日の通信安定性', rateVal, stabSub, rateCls));

    const cycles = typeof st.today_cycles === 'number' ? st.today_cycles.toLocaleString('ja-JP') : '--';
    const rFail = typeof st.today_router_failures === 'number' ? st.today_router_failures : 0;
    const eFail = typeof st.today_external_failures === 'number' ? st.today_external_failures : 0;
    cardsEl.appendChild(
      makeCard('今日の監視回数', cycles, `ルーター異常: ${rFail}回 / 外部異常: ${eFail}回`, 'accent')
    );

    const todayRb = typeof st.today_reboots === 'number' ? st.today_reboots : 0;
    const monthRb = typeof st.month_reboots === 'number' ? st.month_reboots : 0;
    const totalRb = typeof st.total_reboots === 'number' ? st.total_reboots : 0;
    const rbCls = todayRb > 0 ? 'orange' : 'green';
    cardsEl.appendChild(
      makeCard('再起動回数 (今日 / 今月 / 累計)', `${todayRb} / ${monthRb} / ${totalRb}`, '自動リカバリ実行回数', rbCls)
    );
  }

  function renderQuality(data) {
    const emptyEl = document.getElementById('quality-empty');
    const cardsEl = document.getElementById('quality-cards');
    const barsEl = document.getElementById('quality-bars');
    const pillEl = document.getElementById('quality-status-pill');
    if (!cardsEl || !barsEl) return;

    const quality = (data && data.quality) || {};
    const available = Boolean(quality.available);

    if (!available) {
      if (emptyEl) emptyEl.classList.remove('hidden');
      cardsEl.classList.add('hidden');
      barsEl.classList.add('hidden');
      clearChildren(cardsEl);
      clearChildren(barsEl);
      if (pillEl) {
        pillEl.textContent = 'データなし';
        pillEl.className = 'count-pill';
      }
      return;
    }

    if (emptyEl) emptyEl.classList.add('hidden');
    cardsEl.classList.remove('hidden');

    const latest = quality.latest || {};
    let badCount = 0;
    clearChildren(cardsEl);

    for (const [key, label] of PROBE_CARDS) {
      const sample = latest[key];
      if (!sample) {
        cardsEl.appendChild(makeCard(label, '--', '計測データなし', 'muted'));
        continue;
      }
      const ok = sample.ok !== false;
      if (!ok) badCount += 1;
      const val = ok ? fmtRtt(sample.latency_ms) : '異常';
      const cls = !ok ? 'red' : typeof sample.loss_pct === 'number' && sample.loss_pct > 0 ? 'orange' : 'green';
      const parts = [];
      if (typeof sample.loss_pct === 'number') parts.push(`ロス ${fmtPct(sample.loss_pct)}`);
      if (typeof sample.jitter_ms === 'number') parts.push(`ジッター ${fmtRtt(sample.jitter_ms)}`);
      const sub = parts.length ? parts.join(' / ') : ok ? '疎通正常' : '応答なし';
      cardsEl.appendChild(makeCard(label, val, sub, cls));
    }

    if (pillEl) {
      if (badCount > 0) {
        pillEl.textContent = `異常 ${badCount}件`;
        pillEl.className = 'count-pill count-pill-bad';
      } else {
        pillEl.textContent = 'すべて正常';
        pillEl.className = 'count-pill count-pill-ok';
      }
    }

    clearChildren(barsEl);
    const barsRaw = quality.status_bars_24h || {};
    const seriesMap = barsRaw.series || barsRaw;
    const barRows = PROBE_CARDS.filter(([key]) => Array.isArray(seriesMap[key]) && seriesMap[key].length > 0);
    if (!barRows.length) {
      barsEl.classList.add('hidden');
      return;
    }
    barsEl.classList.remove('hidden');

    const legendBar = document.createElement('div');
    legendBar.className = 'qbar-legend-bar';
    const legendTitle = document.createElement('span');
    legendTitle.textContent = '直近24時間ステータス（30分刻み・48スロット）';
    const legendList = document.createElement('div');
    legendList.className = 'qbar-legend';
    for (const [st, txt] of [
      ['ok', '正常'],
      ['warn', '劣化・遅延'],
      ['down', '不通・異常'],
      ['none', 'データなし'],
    ]) {
      const item = document.createElement('span');
      item.className = 'qbar-legend-item';
      const sw = document.createElement('span');
      sw.className = `qbar-swatch status-${st}`;
      item.appendChild(sw);
      item.appendChild(document.createTextNode(txt));
      legendList.appendChild(item);
    }
    legendBar.appendChild(legendTitle);
    legendBar.appendChild(legendList);
    barsEl.appendChild(legendBar);

    for (const [key, label] of barRows) {
      const slots = seriesMap[key];
      const row = document.createElement('div');
      row.className = 'qbar-row';

      const lbl = document.createElement('div');
      lbl.className = 'qbar-label';
      lbl.textContent = label;

      const track = document.createElement('div');
      track.className = 'qbar-track';

      for (const s of slots) {
        const slot = document.createElement('div');
        const st = s && typeof s.status === 'string' ? s.status : 'none';
        const safeSt = st === 'ok' || st === 'warn' || st === 'down' ? st : 'none';
        slot.className = `qbar-slot status-${safeSt}`;
        const tsIso = s && s.slot_start_iso
          ? s.slot_start_iso
          : s && typeof s.ts === 'string'
          ? s.ts
          : s && typeof s.ts === 'number'
          ? new Date(s.ts * 1000).toISOString()
          : null;
        const tLabel = tsIso ? fmtTs(tsIso) : '--';
        const latLabel = s && typeof s.avg_latency_ms === 'number' ? fmtRtt(s.avg_latency_ms) : '-';
        const lossLabel = s && typeof s.avg_loss_pct === 'number' ? fmtPct(s.avg_loss_pct) : '-';
        const cnt = s && typeof s.samples === 'number' ? s.samples : 0;
        slot.title = `${label} | ${tLabel} | 件数:${cnt} | 平均:${latLabel} | ロス:${lossLabel}`;
        track.appendChild(slot);
      }

      row.appendChild(lbl);
      row.appendChild(track);
      barsEl.appendChild(row);
    }

    const axisRow = document.createElement('div');
    axisRow.className = 'qbar-axis-row';
    const spacer = document.createElement('div');
    spacer.className = 'qbar-axis-spacer';
    const axis = document.createElement('div');
    axis.className = 'qbar-axis';
    for (const labelTxt of ['24時間前', '18時間前', '12時間前', '6時間前', '現在']) {
      const sp = document.createElement('span');
      sp.textContent = labelTxt;
      axis.appendChild(sp);
    }
    axisRow.appendChild(spacer);
    axisRow.appendChild(axis);
    barsEl.appendChild(axisRow);
  }

  function buildPolylinePath(points, valueKey, xMin, xMax, yMin, yMax, width, height, pad) {
    if (!Array.isArray(points) || !points.length) return '';
    const innerW = Math.max(1, width - pad.left - pad.right);
    const innerH = Math.max(1, height - pad.top - pad.bottom);
    const xSpan = Math.max(1, xMax - xMin);
    const ySpan = Math.max(1e-6, yMax - yMin);

    let d = '';
    let drawing = false;
    for (const p of points) {
      const ts = p ? toEpochSec(p.ts) : null;
      const val = p && typeof p[valueKey] === 'number' && Number.isFinite(p[valueKey]) ? p[valueKey] : null;
      if (ts === null || val === null) {
        drawing = false;
        continue;
      }
      const x = pad.left + ((ts - xMin) / xSpan) * innerW;
      const clampedVal = Math.max(yMin, Math.min(yMax, val));
      const y = pad.top + innerH - ((clampedVal - yMin) / ySpan) * innerH;
      const cmd = drawing ? 'L' : 'M';
      d += `${cmd}${x.toFixed(1)},${y.toFixed(1)} `;
      drawing = true;
    }
    return d.trim();
  }

  function findNearestPoint(points, targetTs, valueKey) {
    let best = null;
    let bestDist = Infinity;
    for (const p of points) {
      const ts = p ? toEpochSec(p.ts) : null;
      if (ts === null) continue;
      if (typeof p[valueKey] !== 'number' || !Number.isFinite(p[valueKey])) continue;
      const dist = Math.abs(ts - targetTs);
      if (dist < bestDist) {
        bestDist = dist;
        best = { ...p, ts };
      }
    }
    return best;
  }

  function renderSvgChart(container, readoutEl, seriesList, options = {}) {
    if (!container) return;
    clearChildren(container);

    const defaultHint = 'グラフ上にカーソルを合わせると詳細を表示します';
    if (readoutEl) {
      readoutEl.textContent = defaultHint;
      readoutEl.classList.remove('active');
    }

    const width = 600;
    const height = 190;
    const pad = { top: 12, right: 14, bottom: 28, left: 44 };
    const valueKey = options.valueKey || 'latency_ms';
    const unit = options.unit || 'ms';
    const reboots = Array.isArray(options.reboots) ? options.reboots : [];

    const allTs = [];
    const allVals = [];
    for (const s of seriesList) {
      for (const p of s.points || []) {
        const ts = p ? toEpochSec(p.ts) : null;
        if (ts !== null) allTs.push(ts);
        if (p && typeof p[valueKey] === 'number' && Number.isFinite(p[valueKey])) {
          allVals.push(p[valueKey]);
        }
      }
    }

    if (!allTs.length || !allVals.length) {
      const empty = document.createElement('div');
      empty.className = 'chart-empty';
      empty.textContent = 'データなし';
      container.appendChild(empty);
      return;
    }

    let xMin = Math.min(...allTs);
    let xMax = Math.max(...allTs);
    if (xMax <= xMin) xMax = xMin + 60;
    const xSpan = xMax - xMin;

    const yMin = typeof options.yMin === 'number' ? options.yMin : 0;
    let yMax = typeof options.yMax === 'number' ? options.yMax : Math.max(...allVals) * 1.15;
    if (yMax <= yMin) yMax = yMin + 10;

    const svgNS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(svgNS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.setAttribute('class', 'chart-svg');

    const innerW = width - pad.left - pad.right;
    const innerH = height - pad.top - pad.bottom;

    for (const frac of [0, 0.5, 1]) {
      const y = pad.top + innerH * (1 - frac);
      const line = document.createElementNS(svgNS, 'line');
      line.setAttribute('x1', String(pad.left));
      line.setAttribute('y1', y.toFixed(1));
      line.setAttribute('x2', String(width - pad.right));
      line.setAttribute('y2', y.toFixed(1));
      line.setAttribute('class', 'chart-grid-line');
      svg.appendChild(line);

      const lbl = document.createElementNS(svgNS, 'text');
      lbl.setAttribute('x', String(pad.left - 6));
      lbl.setAttribute('y', (y + 3).toFixed(1));
      lbl.setAttribute('text-anchor', 'end');
      lbl.setAttribute('class', 'chart-axis-text');
      const v = yMin + (yMax - yMin) * frac;
      lbl.textContent = v >= 100 ? String(Math.round(v)) : v.toFixed(1);
      svg.appendChild(lbl);
    }

    const tickFracs = xSpan > 36 * 3600 ? [0, 0.5, 1] : [0, 0.25, 0.5, 0.75, 1];
    let prevTickText = '';
    for (const frac of tickFracs) {
      const x = pad.left + innerW * frac;
      if (frac > 0 && frac < 1) {
        const vline = document.createElementNS(svgNS, 'line');
        vline.setAttribute('x1', x.toFixed(1));
        vline.setAttribute('y1', String(pad.top));
        vline.setAttribute('x2', x.toFixed(1));
        vline.setAttribute('y2', String(height - pad.bottom));
        vline.setAttribute('class', 'chart-vgrid-line');
        svg.appendChild(vline);
      }
      const tickText = fmtAxisTime(xMin + xSpan * frac, xSpan);
      if (!tickText || tickText === prevTickText) continue;
      prevTickText = tickText;
      const tLbl = document.createElementNS(svgNS, 'text');
      tLbl.setAttribute('x', x.toFixed(1));
      tLbl.setAttribute('y', String(height - 8));
      tLbl.setAttribute('text-anchor', frac === 0 ? 'start' : frac === 1 ? 'end' : 'middle');
      tLbl.setAttribute('class', 'chart-axis-text');
      tLbl.textContent = tickText;
      svg.appendChild(tLbl);
    }

    for (const rb of reboots) {
      if (!rb || typeof rb.ts !== 'number') continue;
      if (rb.ts < xMin || rb.ts > xMax) continue;
      const rx = pad.left + ((rb.ts - xMin) / xSpan) * innerW;
      const rline = document.createElementNS(svgNS, 'line');
      rline.setAttribute('x1', rx.toFixed(1));
      rline.setAttribute('y1', String(pad.top));
      rline.setAttribute('x2', rx.toFixed(1));
      rline.setAttribute('y2', String(height - pad.bottom));
      rline.setAttribute('class', 'chart-reboot-line');
      const rtitle = document.createElementNS(svgNS, 'title');
      rtitle.textContent = rb.reason ? `再起動: ${fmtTs(rb.ts_iso)} (${rb.reason})` : `再起動: ${fmtTs(rb.ts_iso)}`;
      rline.appendChild(rtitle);
      svg.appendChild(rline);
    }

    for (const s of seriesList) {
      const d = buildPolylinePath(s.points || [], valueKey, xMin, xMax, yMin, yMax, width, height, pad);
      if (!d) continue;
      const path = document.createElementNS(svgNS, 'path');
      path.setAttribute('d', d);
      path.setAttribute('class', `chart-line ${s.cssClass || ''}`);
      svg.appendChild(path);
    }

    const hoverLine = document.createElementNS(svgNS, 'line');
    hoverLine.setAttribute('x1', String(pad.left));
    hoverLine.setAttribute('y1', String(pad.top));
    hoverLine.setAttribute('x2', String(pad.left));
    hoverLine.setAttribute('y2', String(height - pad.bottom));
    hoverLine.setAttribute('class', 'chart-hover-line hidden');
    svg.appendChild(hoverLine);

    const hoverDots = seriesList.map((s) => {
      const dot = document.createElementNS(svgNS, 'circle');
      dot.setAttribute('r', '3.2');
      dot.setAttribute('cx', String(pad.left));
      dot.setAttribute('cy', String(pad.top));
      dot.setAttribute('class', `chart-hover-dot ${s.dotClass || ''} hidden`);
      svg.appendChild(dot);
      return dot;
    });

    const hitArea = document.createElementNS(svgNS, 'rect');
    hitArea.setAttribute('x', String(pad.left));
    hitArea.setAttribute('y', String(pad.top));
    hitArea.setAttribute('width', String(innerW));
    hitArea.setAttribute('height', String(innerH));
    hitArea.setAttribute('class', 'chart-hit-area');
    svg.appendChild(hitArea);

    function updateHover(clientX) {
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const svgX = ((clientX - rect.left) / rect.width) * width;
      const clampedX = Math.max(pad.left, Math.min(width - pad.right, svgX));
      const targetTs = xMin + ((clampedX - pad.left) / innerW) * xSpan;

      hoverLine.setAttribute('x1', clampedX.toFixed(1));
      hoverLine.setAttribute('x2', clampedX.toFixed(1));
      hoverLine.classList.remove('hidden');

      const ySpan = Math.max(1e-6, yMax - yMin);
      const parts = [];
      let displayTs = targetTs;

      seriesList.forEach((s, idx) => {
        const dot = hoverDots[idx];
        const pt = findNearestPoint(s.points || [], targetTs, valueKey);
        if (!pt) {
          dot.classList.add('hidden');
          return;
        }
        displayTs = pt.ts;
        const px = pad.left + ((pt.ts - xMin) / xSpan) * innerW;
        const clampedVal = Math.max(yMin, Math.min(yMax, pt[valueKey]));
        const py = pad.top + innerH - ((clampedVal - yMin) / ySpan) * innerH;
        dot.setAttribute('cx', px.toFixed(1));
        dot.setAttribute('cy', py.toFixed(1));
        dot.classList.remove('hidden');
        const valStr = unit === '%' ? fmtPct(pt[valueKey]) : fmtRtt(pt[valueKey]);
        parts.push(`${s.label}: ${valStr}`);
      });

      if (readoutEl) {
        if (parts.length) {
          readoutEl.textContent = `${fmtTs(new Date(displayTs * 1000).toISOString())} | ${parts.join(' / ')}`;
          readoutEl.classList.add('active');
        } else {
          readoutEl.textContent = defaultHint;
          readoutEl.classList.remove('active');
        }
      }
    }

    function clearHover() {
      hoverLine.classList.add('hidden');
      for (const dot of hoverDots) dot.classList.add('hidden');
      if (readoutEl) {
        readoutEl.textContent = defaultHint;
        readoutEl.classList.remove('active');
      }
    }

    hitArea.addEventListener('mousemove', (e) => updateHover(e.clientX));
    hitArea.addEventListener('mouseleave', clearHover);
    hitArea.addEventListener(
      'touchmove',
      (e) => {
        if (e.touches && e.touches.length) updateHover(e.touches[0].clientX);
      },
      { passive: true }
    );
    hitArea.addEventListener('touchend', clearHover);

    container.appendChild(svg);
  }

  function renderCharts(data) {
    const quality = (data && data.quality) || {};
    const tsRoot = quality.timeseries || {};
    const rangeObj = tsRoot[selectedRange] || {};
    const series = rangeObj.series || rangeObj;

    const rebootsRaw = (data && data.history && Array.isArray(data.history.recent_reboots))
      ? data.history.recent_reboots
      : [];
    const reboots = rebootsRaw
      .map((rb) => {
        const ms = Date.parse(rb.ts_iso);
        return Number.isFinite(ms) ? { ts: ms / 1000, ts_iso: rb.ts_iso, reason: rb.reason_label || rb.reason_code } : null;
      })
      .filter(Boolean);

    const pingSeries = [
      { label: 'LAN Ping', cssClass: 'series-router', dotClass: 'dot-router', points: series.icmp_lan || [] },
      { label: '外部 IPv4', cssClass: 'series-v4', dotClass: 'dot-v4', points: series.icmp_ext_v4 || [] },
      { label: '外部 IPv6', cssClass: 'series-v6', dotClass: 'dot-v6', points: series.icmp_ext_v6 || [] },
    ];

    renderSvgChart(
      document.getElementById('chart-rtt'),
      document.getElementById('readout-rtt'),
      pingSeries,
      { valueKey: 'latency_ms', unit: 'ms', reboots }
    );

    renderSvgChart(
      document.getElementById('chart-loss'),
      document.getElementById('readout-loss'),
      pingSeries,
      { valueKey: 'loss_pct', unit: '%', yMin: 0, yMax: 100 }
    );

    renderSvgChart(
      document.getElementById('chart-jitter'),
      document.getElementById('readout-jitter'),
      pingSeries,
      { valueKey: 'jitter_ms', unit: 'ms' }
    );

    const dnsHttpSeries = [
      { label: 'ルーター DNS', cssClass: 'series-dns-router', dotClass: 'dot-dns-router', points: series.dns_router || [] },
      { label: '外部 DNS', cssClass: 'series-dns-ext', dotClass: 'dot-dns-ext', points: series.dns_ext || [] },
      { label: 'HTTP', cssClass: 'series-http', dotClass: 'dot-http', points: series.http_ext || [] },
    ];

    renderSvgChart(
      document.getElementById('chart-dns-http'),
      document.getElementById('readout-dns-http'),
      dnsHttpSeries,
      { valueKey: 'latency_ms', unit: 'ms' }
    );
  }

  function createTd(text, label, cls = '') {
    const td = document.createElement('td');
    if (cls) td.className = cls;
    if (label) td.setAttribute('data-label', label);
    td.textContent = text;
    return td;
  }

  function createBadgeTd(text, badgeCls, label) {
    const td = document.createElement('td');
    if (label) td.setAttribute('data-label', label);
    const span = document.createElement('span');
    span.className = `badge ${badgeCls}`;
    span.textContent = text;
    td.appendChild(span);
    return td;
  }

  function renderIncidents(data) {
    const tbody = document.getElementById('incidents-tbody');
    const countEl = document.getElementById('incidents-count');
    if (!tbody) return;

    const list = (data && data.history && Array.isArray(data.history.recent_incidents))
      ? data.history.recent_incidents
      : [];

    if (countEl) countEl.textContent = String(list.length);
    clearChildren(tbody);

    if (!list.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.className = 'empty';
      td.colSpan = 6;
      td.textContent = '直近の障害・品質イベントはありません';
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    for (const inc of list) {
      const tr = document.createElement('tr');
      tr.appendChild(createTd(fmtTs(inc.started_at), '発生', 'ts-cell'));
      tr.appendChild(createTd(inc.ended_at ? fmtTs(inc.ended_at) : '継続中', '復旧', 'ts-cell'));
      tr.appendChild(createTd(fmtDuration(inc.duration_seconds), '継続'));
      tr.appendChild(createTd(String(inc.label || inc.kind || '--'), '種別'));

      const sev = String(inc.severity || 'info').toLowerCase();
      const sevCls = sev === 'critical' || sev === 'high' || sev === 'down'
        ? 'badge-red'
        : sev === 'warn' || sev === 'warning' || sev === 'medium'
        ? 'badge-orange'
        : 'badge-blue';
      tr.appendChild(createBadgeTd(String(inc.severity || 'info'), sevCls, '重要度'));

      const st = String(inc.status || 'resolved').toLowerCase();
      const stLabel = st === 'open' || st === 'active' ? '発生中' : '復旧済';
      const stCls = st === 'open' || st === 'active' ? 'badge-red' : 'badge-green';
      tr.appendChild(createBadgeTd(stLabel, stCls, '状態'));

      tbody.appendChild(tr);
    }
  }

  function renderReboots(data) {
    const tbody = document.getElementById('reboots-tbody');
    const countEl = document.getElementById('reboots-count');
    if (!tbody) return;

    const list = (data && data.history && Array.isArray(data.history.recent_reboots))
      ? data.history.recent_reboots
      : [];

    if (countEl) countEl.textContent = String(list.length);
    clearChildren(tbody);

    if (!list.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.className = 'empty';
      td.colSpan = 2;
      td.textContent = '直近の再起動履歴はありません';
      tr.appendChild(td);
      tbody.appendChild(tr);
      return;
    }

    for (const rb of list) {
      const tr = document.createElement('tr');
      tr.appendChild(createTd(fmtTs(rb.ts_iso), '日時', 'ts-cell'));
      tr.appendChild(createBadgeTd(String(rb.reason_label || rb.reason_code || '不明'), 'badge-blue', '理由'));
      tbody.appendChild(tr);
    }
  }

  function renderAll(data) {
    latestData = data;
    renderHeaderStatus(data);
    renderSummary(data);
    renderQuality(data);
    renderCharts(data);
    renderIncidents(data);
    renderReboots(data);
  }

  async function fetchStatus(force = false) {
    const btn = document.getElementById('btn-refresh');
    if (btn) btn.disabled = true;

    try {
      const headers = { Accept: 'application/json' };
      if (!force && lastEtag) {
        headers['If-None-Match'] = lastEtag;
      }

      const res = await fetch('/api/public/status', { headers });
      if (res.status === 304 && latestData) {
        setBanner('error-banner', '');
        renderHeaderStatus(latestData);
        return;
      }

      if (!res.ok) {
        let msg = `ステータス取得に失敗しました (HTTP ${res.status})`;
        try {
          const errJson = await res.json();
          if (res.status === 503 || (errJson && errJson.available === false)) {
            msg = '公開ステータスデータがまだ送信されていません。初回データ受信までお待ちください。';
          }
        } catch {
          // ignore JSON parse error
        }
        setBanner('error-banner', msg);
        const dot = document.getElementById('status-dot');
        const pill = document.getElementById('monitor-pill');
        if (dot) dot.className = 'dot error';
        if (pill) {
          pill.textContent = 'データ未受信';
          pill.className = 'monitor-pill error';
        }
        return;
      }

      const etag = res.headers.get('ETag');
      if (etag) lastEtag = etag;
      const data = await res.json();
      setBanner('error-banner', '');
      renderAll(data);
    } catch {
      setBanner('error-banner', 'ステータスAPIへの接続に失敗しました。しばらくしてから再試行してください。');
    } finally {
      if (btn) btn.disabled = false;
      countdown = REFRESH_INTERVAL_SEC;
      const cdEl = document.getElementById('refresh-countdown');
      if (cdEl) cdEl.textContent = String(countdown);
    }
  }

  function startCountdown() {
    if (countdownTimer) clearInterval(countdownTimer);
    countdownTimer = setInterval(() => {
      countdown -= 1;
      if (countdown <= 0) {
        countdown = REFRESH_INTERVAL_SEC;
        fetchStatus(false);
      }
      const cdEl = document.getElementById('refresh-countdown');
      if (cdEl) cdEl.textContent = String(countdown);
    }, 1000);
  }

  function init() {
    const refreshBtn = document.getElementById('btn-refresh');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => {
        fetchStatus(true);
      });
    }

    const rangeButtons = document.querySelectorAll('#section-charts .seg-btn[data-range]');
    rangeButtons.forEach((btn) => {
      btn.addEventListener('click', () => {
        const range = btn.getAttribute('data-range');
        if (!range || range === selectedRange) return;
        selectedRange = range;
        rangeButtons.forEach((b) => b.classList.toggle('active', b === btn));
        if (latestData) renderCharts(latestData);
      });
    });

    fetchStatus(true);
    startCountdown();
  }

  document.addEventListener('DOMContentLoaded', init);
})();
