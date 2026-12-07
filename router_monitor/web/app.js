(() => {
  'use strict';

  const VALID_MODES = new Set(['important', 'notable', 'all']);
  const VALID_LIMITS = new Set([30, 50, 100, 200]);
  const SKIP_KEYS = new Set(['timestamp', 'event']);

  const DEFAULT_REBOOT_REASON = {
    short: 'ルーター無応答(従来)',
    badge: 'badge-gray',
  };

  let BADGE = {};
  let EVENT_LABELS = {};
  let REBOOT_REASONS = { reasons: {}, default: DEFAULT_REBOOT_REASON };
  let refreshIntervalSeconds = 30;
  let defaultMaxEventsScan = 50000;
  let stabilityThresholds = { good: 99.5, warn: 95.0 };

  function applyMeta(meta) {
    if (!meta || typeof meta !== 'object') return;
    if (meta.event_badges && typeof meta.event_badges === 'object') {
      BADGE = meta.event_badges;
    }
    if (meta.event_labels && typeof meta.event_labels === 'object') {
      EVENT_LABELS = meta.event_labels;
    }
    if (meta.reboot_reasons && typeof meta.reboot_reasons === 'object') {
      REBOOT_REASONS = {
        reasons: (meta.reboot_reasons.reasons && typeof meta.reboot_reasons.reasons === 'object')
          ? meta.reboot_reasons.reasons
          : {},
        default: (meta.reboot_reasons.default && typeof meta.reboot_reasons.default === 'object')
          ? meta.reboot_reasons.default
          : DEFAULT_REBOOT_REASON,
      };
    }
    if (typeof meta.refresh_interval_seconds === 'number' && Number.isFinite(meta.refresh_interval_seconds)) {
      refreshIntervalSeconds = Math.max(5, Math.min(300, Math.round(meta.refresh_interval_seconds)));
    }
    if (typeof meta.max_events_scan === 'number' && Number.isFinite(meta.max_events_scan) && meta.max_events_scan > 0) {
      defaultMaxEventsScan = Math.round(meta.max_events_scan);
    }
    if (meta.stability_thresholds && typeof meta.stability_thresholds === 'object') {
      const { good, warn } = meta.stability_thresholds;
      if (typeof good === 'number' && Number.isFinite(good)) stabilityThresholds.good = good;
      if (typeof warn === 'number' && Number.isFinite(warn)) stabilityThresholds.warn = warn;
    }
  }

  function loadEmbeddedMeta() {
    const el = document.getElementById('dashboard-meta');
    if (!el || !el.textContent) return false;
    try {
      const parsed = JSON.parse(el.textContent);
      applyMeta(parsed);
      return true;
    } catch {
      return false;
    }
  }

  async function fetchMetaFallback() {
    try {
      const res = await fetch('/api/meta', { headers: { Accept: 'application/json' } });
      if (!res.ok) return false;
      const meta = await res.json();
      applyMeta(meta);
      populateEventTypeSelect();
      syncEventControls();
      return true;
    } catch {
      return false;
    }
  }

  function readPref(key, fallback) {
    try {
      const v = localStorage.getItem(key);
      return v !== null ? v : fallback;
    } catch {
      return fallback;
    }
  }

  function writePref(key, val) {
    try {
      localStorage.setItem(key, String(val));
    } catch {
      // localStorage 無効時は無視
    }
  }

  function localTodayIso() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, '0');
    const d = String(now.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }

  function resolveLocalTzLabel(dateObj) {
    try {
      const parts = new Intl.DateTimeFormat(undefined, { timeZoneName: 'short' }).formatToParts(dateObj);
      const tzPart = parts.find(p => p.type === 'timeZoneName');
      if (tzPart && tzPart.value) return tzPart.value;
    } catch {
      // Intl 非対応時はオフセット表記へフォールバック
    }
    const offsetMin = -dateObj.getTimezoneOffset();
    const sign = offsetMin >= 0 ? '+' : '-';
    const absMin = Math.abs(offsetMin);
    const hh = String(Math.floor(absMin / 60)).padStart(2, '0');
    const mm = String(absMin % 60).padStart(2, '0');
    return `UTC${sign}${hh}:${mm}`;
  }

  const storedMode = readPref('rm_event_mode', 'important');
  const storedLimit = parseInt(readPref('rm_event_limit', '50'), 10);

  let eventMode = VALID_MODES.has(storedMode) ? storedMode : 'important';
  let eventLimit = VALID_LIMITS.has(storedLimit) ? storedLimit : 50;
  let eventTypeFilter = '';
  let eventSearchQuery = '';
  let selectedDate = '';
  let rebootsExpanded = false;
  let autoRefreshPaused = false;
  let countdown = 30;
  let countdownTimer;
  let eventsReqSeq = 0;
  let searchDebounceTimer;

  let lastRebootTotal = null;
  let rebootsLoadedOnce = false;
  let latestMonitorAlive = null;
  let lastMonitorPill = { text: '確認中...', cls: 'monitor-pill muted' };
  const activeErrors = new Map();

  const fetchCache = {
    summary:         { url: '', etag: '', body: '', data: null },
    events:          { url: '', etag: '', body: '', data: null },
    reboots:         { url: '', etag: '', body: '', data: null },
    qualityOverview: { url: '', etag: '', body: '', data: null },
    incidents:       { url: '', etag: '', body: '', data: null },
    wanIp:           { url: '', etag: '', body: '', data: null },
  };
  const timeseriesCache = new Map();
  const VALID_RANGES = new Set(['1h', '6h', '24h', '7d', '30d']);
  let selectedChartRange = '24h';
  let lastRenderedChartRange = '';
  let chartsReqSeq = 0;
  let chartsController = null;
  let lastCardsHtml = '';
  let lastEventsBodyHtml = '';
  let lastRebootsBodyHtml = '';

  function escapeHtml(unsafe) {
    return String(unsafe)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  function fmtTs(ts) {
    if (typeof ts !== 'string' || !ts.trim()) return '--';
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) {
      return ts.replace('T', ' ').slice(0, 19);
    }
    const y = d.getFullYear();
    const mo = String(d.getMonth() + 1).padStart(2, '0');
    const da = String(d.getDate()).padStart(2, '0');
    const hh = String(d.getHours()).padStart(2, '0');
    const mi = String(d.getMinutes()).padStart(2, '0');
    const ss = String(d.getSeconds()).padStart(2, '0');
    const tz = resolveLocalTzLabel(d);
    return `${y}-${mo}-${da} ${hh}:${mi}:${ss} ${tz}`;
  }

  function fmtAge(ageSeconds) {
    if (typeof ageSeconds !== 'number' || !Number.isFinite(ageSeconds)) return '--';
    const s = Math.max(0, Math.round(ageSeconds));
    if (s < 60) return `${s}秒前`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    if (m < 60) return `${m}分${rem}秒前`;
    const h = Math.floor(m / 60);
    return `${h}時間${m % 60}分前`;
  }

  function fmtRtt(val) {
    if (typeof val !== 'number' || !Number.isFinite(val)) return '-';
    return `${val.toFixed(1)}ms`;
  }

  function eventLabel(evName) {
    if (typeof evName !== 'string' || !evName) return '';
    return Object.hasOwn(EVENT_LABELS, evName) ? EVENT_LABELS[evName] : evName;
  }

  function eventBadgeClass(e) {
    const evName = typeof e.event === 'string' ? e.event : '';
    if (evName === 'ping_cycle') {
      if (e.router_ok === false) return 'badge-red';
      if (e.external_ok === false) return 'badge-orange';
      return 'badge-gray';
    }
    return Object.hasOwn(BADGE, evName) ? BADGE[evName] : 'badge-gray';
  }

  function fmtReason(reason) {
    const reasons = REBOOT_REASONS && REBOOT_REASONS.reasons;
    const meta = (typeof reason === 'string' && reasons && Object.hasOwn(reasons, reason))
      ? reasons[reason]
      : REBOOT_REASONS.default;
    return `<span class="badge ${escapeHtml(meta.badge)}">${escapeHtml(meta.short)}</span>`;
  }

  function fmtVal(k, v) {
    if (k.endsWith('_ping_ms') || k.endsWith('_rtt_ms')) {
      return v === null || v === undefined ? '-' : `${v}ms`;
    }
    return v;
  }

  function kvValueClass(k, v) {
    if (v === false || k === 'error') return 'kv-bad';
    if (v === true && (k === 'router_ok' || k === 'external_ok' || k === 'bt_powered')) {
      return 'kv-ok';
    }
    if (typeof v === 'string' && (k.endsWith('_state') || k === 'nm_connectivity')) {
      const upper = v.toUpperCase();
      if (upper.includes('DOWN') || upper.includes('FAILED') || upper.includes('LIMITED') || upper.includes('NONE')) {
        return 'kv-warn';
      }
    }
    return '';
  }

  function fmtKV(entry) {
    const pairs = Object.entries(entry)
      .filter(([k]) => !SKIP_KEYS.has(k))
      .map(([k, v]) => {
        const cls = kvValueClass(k, v);
        const clsAttr = cls ? ` class="${cls}"` : '';
        return `<span class="kv">${escapeHtml(k)}=<span${clsAttr}>${escapeHtml(fmtVal(k, v))}</span></span>`;
      })
      .join('');
    return pairs ? `<div class="detail-kv">${pairs}</div>` : '';
  }

  function setEndpointError(source, message) {
    if (message) {
      activeErrors.set(source, message);
    } else {
      activeErrors.delete(source);
    }
    renderErrorAndStatusIndicator();
  }

  function computeMonitorPill(monitor) {
    const mon = (monitor && typeof monitor === 'object') ? monitor : {};
    if (mon.alive) {
      const rttInfo = `LAN ${fmtRtt(mon.router_rtt_ms)} / 外部 ${fmtRtt(mon.external_rtt_ms)}`;
      return { text: `監視稼働中 (${rttInfo})`, cls: 'monitor-pill' };
    }
    if (mon.last_ping_at) {
      return { text: `監視遅延・停止 (${fmtAge(mon.age_seconds)})`, cls: 'monitor-pill error' };
    }
    return { text: '監視未受信', cls: 'monitor-pill warn' };
  }

  function computeStabilityCard(summary, dayLabel = '今日') {
    const r = (summary && typeof summary === 'object') ? summary : {};
    const reboot = r.reboot || { total: 0, month: 0, today: 0 };
    const ping = r.ping || r.ping_today || { total_cycles: 0, router_false: 0, external_false: 0 };
    const rf = ping.router_false || 0;
    const ef = ping.external_false || 0;
    const totalCycles = ping.total_cycles || 0;

    const stabilityObj = (r.stability && typeof r.stability === 'object') ? r.stability : null;
    let level = typeof r.stability_level === 'string'
      ? r.stability_level
      : (stabilityObj && typeof stabilityObj.level === 'string' ? stabilityObj.level : null);
    let label = typeof r.stability_label === 'string'
      ? r.stability_label
      : (stabilityObj && typeof stabilityObj.label === 'string' ? stabilityObj.label : '');
    const successRate = (stabilityObj && typeof stabilityObj.success_rate === 'number')
      ? stabilityObj.success_rate
      : (totalCycles > 0 ? Math.round((totalCycles - Math.max(rf, ef)) / totalCycles * 10000) / 100 : null);

    if (!level) {
      if (totalCycles === 0 || successRate === null) {
        level = 'none';
        label = '監視記録なし';
      } else if (successRate < stabilityThresholds.warn) {
        level = 'bad';
        label = '不安定';
      } else if (successRate >= stabilityThresholds.good && (reboot.today || 0) === 0) {
        level = 'good';
        label = '安定';
      } else {
        level = 'warn';
        label = '不安定あり';
      }
    }

    const rateText = typeof successRate === 'number' ? ` (${successRate.toFixed(1)}%)` : '';
    let card;
    if (level === 'none' || totalCycles === 0) {
      card = {
        label: `${dayLabel}の通信安定性`,
        value: label || '監視記録なし',
        valueText: true,
        sub: '対象日の監視サイクル 0回',
        cls: 'muted',
      };
    } else if (level === 'good') {
      card = {
        label: `${dayLabel}の通信安定性`,
        value: '✅',
        valueText: false,
        sub: `${label || '安定'}${rateText} / ルーター失敗 ${rf}回 / 外部 ${ef}回`,
        cls: 'green',
      };
    } else if (level === 'bad') {
      card = {
        label: `${dayLabel}の通信安定性`,
        value: '🚨',
        valueText: false,
        sub: `${label || '不安定'}${rateText} / ルーター失敗 ${rf}回 / 外部 ${ef}回`,
        cls: 'red',
      };
    } else {
      card = {
        label: `${dayLabel}の通信安定性`,
        value: '⚠️',
        valueText: false,
        sub: `${label || '不安定あり'}${rateText} / ルーター失敗 ${rf}回 / 外部 ${ef}回`,
        cls: 'orange',
      };
    }

    return { level, label, successRate, card };
  }

  function computeErrorAndIndicatorState({
    errors = activeErrors,
    monitorPill = lastMonitorPill,
    monitorAlive = latestMonitorAlive,
    paused = autoRefreshPaused,
  } = {}) {
    const errList = errors instanceof Map ? Array.from(errors.values()) : Object.values(errors || {});
    const hasError = errList.length > 0;
    const monitorStale = monitorAlive === false;
    return {
      hasError,
      errorBannerVisible: hasError,
      errorBannerText: hasError
        ? `⚠️ データ取得エラー（前回の正常データを保持中）: ${errList.join(' / ')}`
        : '',
      dotError: hasError || monitorStale,
      dotPaused: !hasError && !monitorStale && Boolean(paused),
      pillText: hasError ? '通信エラー' : monitorPill.text,
      pillCls: hasError ? 'monitor-pill error' : monitorPill.cls,
    };
  }

  function renderErrorAndStatusIndicator() {
    const state = computeErrorAndIndicatorState();
    if (typeof document === 'undefined') return state;

    const errEl = document.getElementById('error-banner');
    const dot = document.getElementById('status-dot');
    const pill = document.getElementById('monitor-pill');

    if (errEl) {
      errEl.textContent = state.errorBannerText;
      errEl.classList.toggle('visible', state.errorBannerVisible);
    }

    if (dot) {
      dot.classList.toggle('error', state.dotError);
      dot.classList.toggle('paused', state.dotPaused);
    }

    if (pill) {
      pill.textContent = state.pillText;
      pill.className = state.pillCls;
    }
    return state;
  }

  async function fetchJsonWithEtag(cacheSlot, url, options = {}) {
    const headers = { Accept: 'application/json' };
    if (cacheSlot.url === url && cacheSlot.etag) {
      headers['If-None-Match'] = cacheSlot.etag;
    }

    const fetchOpts = options.signal ? { headers, signal: options.signal } : { headers };
    const res = await fetch(url, fetchOpts);
    if (res.status === 304) {
      return {
        notModified: true,
        sameBody: true,
        res,
        data: cacheSlot.data !== undefined ? cacheSlot.data : null,
        rawText: cacheSlot.body,
      };
    }
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const errObj = await res.json();
        if (errObj && errObj.error) detail = `HTTP ${res.status} (${errObj.error})`;
      } catch {
        // 非 JSON エラーボディ時はステータスコードのみ表示
      }
      throw new Error(detail);
    }

    const rawText = await res.text();
    const data = JSON.parse(rawText);
    const etag = res.headers.get('ETag') || '';
    const sameBody = cacheSlot.url === url && cacheSlot.body === rawText;

    cacheSlot.url = url;
    cacheSlot.etag = etag;
    cacheSlot.body = rawText;
    cacheSlot.data = data;

    return { notModified: false, sameBody, res, data, rawText };
  }

  function populateEventTypeSelect() {
    const sel = document.getElementById('events-type');
    if (!sel) return;
    const options = ['<option value="">すべての種別</option>'];
    for (const evName of Object.keys(EVENT_LABELS)) {
      const label = eventLabel(evName);
      options.push(
        `<option value="${escapeHtml(evName)}">${escapeHtml(label)} (${escapeHtml(evName)})</option>`
      );
    }
    sel.innerHTML = options.join('');
  }

  function syncEventControls() {
    document.querySelectorAll('.seg-btn[data-mode]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.mode === eventMode);
    });
    const sel = document.getElementById('events-limit');
    if (sel) sel.value = String(eventLimit);
    const typeSel = document.getElementById('events-type');
    if (typeSel) typeSel.value = eventTypeFilter;
  }

  // ── サマリーカード ────────────────────────────────────────
  let lastSummaryData = null;

  function computeEffectiveAgeSeconds(monitor) {
    if (!monitor || !monitor.last_ping_at) return monitor ? monitor.age_seconds : null;
    const parsed = Date.parse(monitor.last_ping_at);
    if (!Number.isFinite(parsed)) return monitor.age_seconds;
    return Math.max(0, (Date.now() - parsed) / 1000);
  }

  async function loadSummary() {
    const url = selectedDate
      ? `/api/summary?date=${encodeURIComponent(selectedDate)}`
      : '/api/summary';

    let result;
    try {
      result = await fetchJsonWithEtag(fetchCache.summary, url);
      setEndpointError('summary', null);
    } catch (err) {
      setEndpointError('summary', `サマリー取得失敗: ${err.message || '通信エラー'}`);
      return null;
    }

    let r;
    if (result.notModified) {
      if (!lastSummaryData) {
        return { notModified: true };
      }
      r = lastSummaryData;
    } else {
      r = result.data;
      if (!r || typeof r !== 'object') {
        setEndpointError('summary', 'サマリー応答形式が不正です');
        return null;
      }
      lastSummaryData = r;
    }

    const lastUpdEl = document.getElementById('last-updated');
    if (lastUpdEl) lastUpdEl.textContent = fmtTs(r.last_updated);

    const dateInput = document.getElementById('summary-date');
    if (dateInput && !selectedDate && typeof r.date === 'string') {
      dateInput.value = r.date;
    }

    const reboot = r.reboot || { total: 0, month: 0, today: 0 };
    const ping = r.ping || r.ping_today || { total_cycles: 0, router_false: 0, external_false: 0 };
    const rawMonitor = r.monitor || { alive: false, last_ping_at: null };
    const intervalSec = r.interval_seconds || 30;
    const effectiveAge = result.notModified
      ? computeEffectiveAgeSeconds(rawMonitor)
      : rawMonitor.age_seconds;
    const monitor = {
      ...rawMonitor,
      age_seconds: effectiveAge,
      alive: rawMonitor.last_ping_at && effectiveAge !== null && effectiveAge !== undefined
        ? effectiveAge <= Math.max(intervalSec * 3, 60)
        : Boolean(rawMonitor.alive),
    };
    const totalCycles = ping.total_cycles || 0;
    const isToday = !selectedDate || selectedDate === localTodayIso();
    const dayLabel = isToday ? '今日' : r.date || selectedDate;

    latestMonitorAlive = Boolean(monitor.alive);

    // ヘッダーの監視稼働バッジ & 警告バナー更新
    const monBanner = document.getElementById('monitor-banner');
    lastMonitorPill = computeMonitorPill(monitor);

    if (monBanner) {
      if (!monitor.alive) {
        monBanner.textContent = monitor.last_ping_at
          ? `⚠️ 監視プロセスが停止または遅延しています（最終 ping: ${fmtTs(monitor.last_ping_at)} / ${fmtAge(monitor.age_seconds)}）`
          : '⚠️ 監視ログに ping_cycle の記録がありません（監視プロセス未起動の可能性があります）';
        monBanner.classList.add('visible');
      } else {
        monBanner.textContent = '';
        monBanner.classList.remove('visible');
      }
    }
    renderErrorAndStatusIndicator();

    const stateSummary = (monitor.router_state || monitor.upstream_state)
      ? `ルーター: ${monitor.router_state ?? '-'} / 外部: ${monitor.upstream_state ?? '-'}`
      : (monitor.router_ok === null || monitor.router_ok === undefined
        ? '最新状態なし'
        : `ルーター: ${monitor.router_ok ? 'OK' : 'NG'} / 外部: ${monitor.external_ok ? 'OK' : 'NG'}`);

    const monitorCard = {
      label: '監視ステータス',
      value: monitor.alive ? '稼働中' : (monitor.last_ping_at ? '遅延 / 停止' : '監視記録なし'),
      valueText: true,
      sub: monitor.last_ping_at
        ? `${fmtAge(monitor.age_seconds)} (${stateSummary}) / RTT ${fmtRtt(monitor.router_rtt_ms)}・${fmtRtt(monitor.external_rtt_ms)}`
        : '最新の ping 記録がありません',
      cls: monitor.alive ? 'green' : (monitor.last_ping_at ? 'red' : 'muted'),
    };

    const { card: stabilityCard } = computeStabilityCard(r, dayLabel);

    const cards = [
      monitorCard,
      {
        label: '累計再起動回数',
        value: reboot.total,
        valueText: false,
        sub: `${isToday ? '今月' : '選択月'} ${reboot.month}回`,
        cls: reboot.total === 0 ? 'green' : 'orange',
      },
      {
        label: `${dayLabel}の再起動回数`,
        value: reboot.today,
        valueText: false,
        sub: isToday ? '本日' : dayLabel,
        cls: reboot.today === 0 ? 'green' : 'red',
      },
      stabilityCard,
      {
        label: `${dayLabel}の監視回数`,
        value: totalCycles,
        valueText: false,
        sub: `${(totalCycles * intervalSec / 3600).toFixed(1)} 時間分`,
        cls: totalCycles === 0 ? 'muted' : 'accent',
      },
    ];

    const cardsHtml = cards.map(c => `
      <div class="card">
        <div class="card-label">${escapeHtml(c.label)}</div>
        <div class="card-value ${c.valueText ? 'card-value-text ' : ''}${escapeHtml(c.cls)}">${escapeHtml(c.value)}</div>
        <div class="card-sub">${escapeHtml(c.sub)}</div>
      </div>
    `).join('');

    if (cardsHtml !== lastCardsHtml) {
      const cardsEl = document.getElementById('cards');
      if (cardsEl) cardsEl.innerHTML = cardsHtml;
      lastCardsHtml = cardsHtml;
    }

    return r;
  }

  // ── イベントテーブル ──────────────────────────────────────
  async function loadEvents() {
    const reqId = ++eventsReqSeq;
    const params = new URLSearchParams({
      limit: String(eventLimit),
      mode: eventMode,
    });
    if (eventTypeFilter) params.set('event', eventTypeFilter);
    if (eventSearchQuery) params.set('q', eventSearchQuery);

    const url = `/api/events?${params.toString()}`;
    let result;
    try {
      result = await fetchJsonWithEtag(fetchCache.events, url);
      if (reqId !== eventsReqSeq) return;
      setEndpointError('events', null);
    } catch (err) {
      if (reqId !== eventsReqSeq) return;
      setEndpointError('events', `イベント取得失敗: ${err.message || '通信エラー'}`);
      return;
    }

    const noticeEl = document.getElementById('events-truncated-notice');
    if (noticeEl && result.res) {
      const truncated = result.res.headers.get('X-Events-Truncated') === 'true';
      const maxScanRaw = parseInt(result.res.headers.get('X-Events-Max-Scan') || String(defaultMaxEventsScan), 10);
      if (truncated) {
        const scanLabel = Number.isFinite(maxScanRaw)
          ? maxScanRaw.toLocaleString()
          : defaultMaxEventsScan.toLocaleString();
        noticeEl.textContent = `ℹ️ 最新 ${scanLabel} 行まで走査しました（これより古い一部イベントは省略されています）`;
        noticeEl.classList.add('visible');
      } else {
        noticeEl.textContent = '';
        noticeEl.classList.remove('visible');
      }
    }

    if (result.notModified || result.sameBody) return;

    const events = result.data;
    if (!Array.isArray(events)) {
      setEndpointError('events', 'イベント応答形式が不正です');
      return;
    }

    const body = document.getElementById('events-body');
    const countEl = document.getElementById('events-count');
    if (countEl) countEl.textContent = `${events.length}件`;

    const nextHtml = !events.length
      ? '<tr><td colspan="3" class="empty">イベントなし</td></tr>'
      : events.map(e => {
          const isPingOk = e.event === 'ping_cycle' && e.router_ok !== false && e.external_ok !== false;
          const evName = typeof e.event === 'string' ? e.event : '';
          const label = eventLabel(evName);
          const titleText = label && label !== evName ? `${label} (${evName})` : evName;
          const rawTs = typeof e.timestamp === 'string' ? e.timestamp : '';
          return `
          <tr class="${isPingOk ? 'ping-ok' : ''}">
            <td class="ts-cell" title="${escapeHtml(rawTs)}">${escapeHtml(fmtTs(e.timestamp))}</td>
            <td><span class="badge ${escapeHtml(eventBadgeClass(e))}" title="${escapeHtml(titleText)}">${escapeHtml(label || evName)}</span></td>
            <td>${fmtKV(e)}</td>
          </tr>`;
        }).join('');

    if (body && nextHtml !== lastEventsBodyHtml) {
      body.innerHTML = nextHtml;
      lastEventsBodyHtml = nextHtml;
    }
  }

  // ── 再起動テーブル ────────────────────────────────────────
  async function loadReboots() {
    const url = '/api/reboots?limit=200';
    let result;
    try {
      result = await fetchJsonWithEtag(fetchCache.reboots, url);
      setEndpointError('reboots', null);
    } catch (err) {
      setEndpointError('reboots', `再起動履歴取得失敗: ${err.message || '通信エラー'}`);
      return false;
    }

    rebootsLoadedOnce = true;
    if (result.notModified || result.sameBody) return true;

    const reboots = result.data;
    if (!Array.isArray(reboots)) {
      setEndpointError('reboots', '再起動履歴の応答形式が不正です');
      return false;
    }

    const body = document.getElementById('reboots-body');
    const countEl = document.getElementById('reboots-count');
    const expandBtn = document.getElementById('toggle-reboots-expand');

    if (countEl) countEl.textContent = `${reboots.length}件`;
    if (expandBtn) {
      expandBtn.classList.toggle('hidden', reboots.length <= 5);
    }

    const nextHtml = !reboots.length
      ? '<tr><td colspan="4" class="empty">再起動記録なし</td></tr>'
      : reboots.map(r => {
          const rawTs = typeof r.timestamp === 'string' ? r.timestamp : '';
          return `
          <tr>
            <td class="ts-cell" data-label="日時" title="${escapeHtml(rawTs)}">${escapeHtml(fmtTs(r.timestamp))}</td>
            <td data-label="試行">${escapeHtml(r.attempt ?? '-')} 回目</td>
            <td data-label="OFF時間">${escapeHtml(r.off_duration_seconds ?? '-')} 秒</td>
            <td data-label="理由">${fmtReason(r.reason)}</td>
          </tr>`;
        }).join('');

    if (body && nextHtml !== lastRebootsBodyHtml) {
      body.innerHTML = nextHtml;
      lastRebootsBodyHtml = nextHtml;
    }
    return true;
  }

  // ── 品質監視・グラフ・インシデント・WAN IP ──────────────────
  const PROBE_BAR_LABELS = [
    ['icmp_router', 'ルーター ICMP'],
    ['icmp_v4', '外部 IPv4'],
    ['icmp_v6', '外部 IPv6'],
    ['dns_router', 'ルーター DNS'],
    ['dns_ext', '外部 DNS'],
    ['http', 'HTTP/HTTPS'],
  ];

  const INCIDENT_KIND_LABELS = Object.assign(Object.create(null), {
    router_lan_quality: 'ルーター LAN 品質劣化',
    external_v4_quality: '外部 IPv4 品質劣化',
    external_v6_quality: '外部 IPv6 品質劣化',
    ipv4_only_down: 'IPv4 片系不通',
    ipv6_only_down: 'IPv6 片系不通',
    dns_router_fail: 'ルーター DNS 異常',
    dns_ext_fail: '外部 DNS 異常',
    http_fail: 'HTTP 到達性異常',
  });

  function getIncidentKindLabel(kind) {
    const raw = String(kind || '-');
    return Object.prototype.hasOwnProperty.call(INCIDENT_KIND_LABELS, raw)
      ? INCIDENT_KIND_LABELS[raw]
      : raw;
  }

  function fmtIncidentPeak(kind, peakValue) {
    if (typeof peakValue !== 'number' || !Number.isFinite(peakValue)) return '-';
    const raw = String(kind || '');
    if (raw === 'ipv4_only_down' || raw === 'ipv6_only_down') {
      return `${peakValue.toFixed(1)}%`;
    }
    if (raw === 'dns_router_fail' || raw === 'dns_ext_fail' || raw === 'http_fail') {
      return `${peakValue.toFixed(1)}ms`;
    }
    return peakValue.toFixed(1);
  }

  function fmtAxisTime(tsSec, spanSec) {
    if (typeof tsSec !== 'number' || !Number.isFinite(tsSec)) return '';
    const d = new Date(tsSec * 1000);
    if (Number.isNaN(d.getTime())) return '';
    const pad2 = n => String(n).padStart(2, '0');
    if (spanSec > 5 * 86400) {
      return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())}`;
    }
    if (spanSec > 36 * 3600) {
      return `${pad2(d.getMonth() + 1)}/${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
    }
    return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  }

  function findNearestPoint(points, valueKey, targetTs, maxGapSec) {
    if (!Array.isArray(points) || !points.length) return null;
    let best = null;
    let bestDist = Infinity;
    for (const p of points) {
      if (!p || typeof p.ts !== 'number') continue;
      const val = p[valueKey];
      if (typeof val !== 'number' || !Number.isFinite(val)) continue;
      const dist = Math.abs(p.ts - targetTs);
      if (dist < bestDist) {
        bestDist = dist;
        best = p;
      }
    }
    if (best && typeof maxGapSec === 'number' && bestDist > maxGapSec) {
      return null;
    }
    return best;
  }

  function fmtPct(val) {
    if (typeof val !== 'number' || !Number.isFinite(val)) return '-';
    return `${val.toFixed(1)}%`;
  }

  function clearChildren(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function buildQualityCardsData(overview) {
    const latest = (overview && overview.latest && typeof overview.latest === 'object') ? overview.latest : {};
    const wan = (overview && overview.wan_ip && typeof overview.wan_ip === 'object') ? overview.wan_ip : {};

    function icmpCard(label, sample) {
      if (!sample) {
        return { label, value: 'データなし', valueText: true, sub: '未計測', cls: 'muted' };
      }
      const ok = Boolean(sample.ok);
      const loss = typeof sample.loss_pct === 'number' ? sample.loss_pct : null;
      const jit = typeof sample.jitter_ms === 'number' ? sample.jitter_ms : null;
      const cls = !ok ? 'red' : (loss !== null && loss > 0 ? 'orange' : 'green');
      const val = ok ? fmtRtt(sample.latency_ms) : '不通';
      const subParts = [];
      if (loss !== null) subParts.push(`ロス ${fmtPct(loss)}`);
      if (jit !== null) subParts.push(`ジッター ${fmtRtt(jit)}`);
      return {
        label,
        value: val,
        valueText: !ok || val === '-',
        sub: subParts.length ? subParts.join(' / ') : (sample.target || '-'),
        cls,
      };
    }

    function svcCard(label, sample) {
      if (!sample) {
        return { label, value: 'データなし', valueText: true, sub: '未計測', cls: 'muted' };
      }
      const ok = Boolean(sample.ok);
      const val = ok ? fmtRtt(sample.latency_ms) : '異常';
      const sub = sample.status_code
        ? `HTTP ${sample.status_code} (${sample.target || '-'})`
        : (sample.error ? String(sample.error) : (sample.target || '-'));
      return {
        label,
        value: val,
        valueText: !ok || val === '-',
        sub,
        cls: ok ? 'green' : 'red',
      };
    }

    const v4Ip = wan.v4 && wan.v4.ip_address ? wan.v4.ip_address : null;
    const v6Ip = wan.v6 && wan.v6.ip_address ? wan.v6.ip_address : null;
    const wanVal = v4Ip || v6Ip || '未取得';
    const wanSub = (v4Ip && v6Ip)
      ? `IPv6: ${v6Ip}`
      : (v4Ip ? 'IPv4 グローバル' : (v6Ip ? 'IPv6 グローバル' : 'WAN IP 履歴なし'));

    return [
      icmpCard('ルーター LAN', latest.icmp_router),
      icmpCard('外部 IPv4', latest.icmp_v4),
      icmpCard('外部 IPv6', latest.icmp_v6),
      svcCard('ルーター DNS', latest.dns_router),
      svcCard('外部 DNS', latest.dns_ext),
      svcCard('HTTP 到達性', latest.http),
      {
        label: 'WAN グローバル IP',
        value: wanVal,
        valueText: true,
        sub: wanSub,
        cls: (v4Ip || v6Ip) ? 'accent' : 'muted',
        wide: true,
      },
    ];
  }

  function renderQualityOverview(overview) {
    const emptyEl = document.getElementById('quality-empty');
    const cardsEl = document.getElementById('quality-cards');
    const barsEl = document.getElementById('quality-bars');
    const pillEl = document.getElementById('quality-status-pill');
    if (!cardsEl || !barsEl) return;

    const available = Boolean(overview && overview.available);
    const cardsData = available ? buildQualityCardsData(overview) : [];
    const degradedCards = cardsData.filter(c => c.cls === 'red' || c.cls === 'orange').length;
    if (pillEl) {
      const openCount = (overview && Array.isArray(overview.open_incidents)) ? overview.open_incidents.length : 0;
      if (!available) {
        pillEl.textContent = 'データなし';
        pillEl.className = 'count-pill';
      } else if (openCount > 0) {
        pillEl.textContent = `異常 ${openCount}件`;
        pillEl.className = 'count-pill count-pill-bad';
      } else if (degradedCards > 0) {
        pillEl.textContent = `注意（直近異常 ${degradedCards}件）`;
        pillEl.className = 'count-pill count-pill-warn';
      } else {
        pillEl.textContent = 'すべて正常';
        pillEl.className = 'count-pill count-pill-ok';
      }
    }

    if (!available) {
      if (emptyEl) emptyEl.classList.remove('hidden');
      cardsEl.classList.add('hidden');
      barsEl.classList.add('hidden');
      clearChildren(cardsEl);
      clearChildren(barsEl);
      return;
    }

    if (emptyEl) emptyEl.classList.add('hidden');
    cardsEl.classList.remove('hidden');
    barsEl.classList.remove('hidden');

    clearChildren(cardsEl);
    for (const c of cardsData) {
      const card = document.createElement('div');
      card.className = c.wide ? 'card card-wan' : 'card';

      const lbl = document.createElement('div');
      lbl.className = 'card-label';
      lbl.textContent = c.label;

      const val = document.createElement('div');
      val.className = `card-value ${c.valueText ? 'card-value-text ' : ''}${c.cls}`;
      val.textContent = String(c.value);

      const sub = document.createElement('div');
      sub.className = 'card-sub';
      sub.textContent = String(c.sub);

      card.appendChild(lbl);
      card.appendChild(val);
      card.appendChild(sub);
      cardsEl.appendChild(card);
    }

    clearChildren(barsEl);
    const seriesMap = (overview.status_bars_24h && overview.status_bars_24h.series) || {};
    const barRows = PROBE_BAR_LABELS.filter(([key]) => Array.isArray(seriesMap[key]) && seriesMap[key].length > 0);
    if (!barRows.length) return;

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
        const st = (s && typeof s.status === 'string') ? s.status : 'none';
        const safeSt = (st === 'ok' || st === 'warn' || st === 'down') ? st : 'none';
        slot.className = `qbar-slot status-${safeSt}`;
        const tLabel = s && s.slot_start_iso ? fmtTs(s.slot_start_iso) : '--';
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
      const ts = p && typeof p.ts === 'number' ? p.ts : null;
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

  function renderSvgChart(container, seriesList, options = {}) {
    if (!container) return;
    clearChildren(container);

    const width = 600;
    const height = 190;
    const pad = { top: 12, right: 14, bottom: 28, left: 44 };
    const valueKey = options.valueKey || 'latency_ms';
    const reboots = Array.isArray(options.reboots) ? options.reboots : [];

    const allTs = [];
    const allVals = [];
    for (const s of seriesList) {
      for (const p of (s.points || [])) {
        if (p && typeof p.ts === 'number') allTs.push(p.ts);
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

    const tickFracs = (xSpan > 36 * 3600 && xSpan <= 5 * 86400)
      ? [0, 0.5, 1]
      : [0, 0.25, 0.5, 0.75, 1];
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
      tLbl.setAttribute('text-anchor', frac === 0 ? 'start' : (frac === 1 ? 'end' : 'middle'));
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
      const rbTs = rb.ts_iso ? fmtTs(rb.ts_iso) : fmtAxisTime(rb.ts, xSpan);
      rtitle.textContent = rb.reason ? `再起動: ${rbTs} (${rb.reason})` : `再起動: ${rbTs}`;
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

    const hoverDots = seriesList.map(s => {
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

    const readout = document.createElement('div');
    readout.className = 'chart-readout';
    const defaultReadoutText = 'グラフ上にカーソルを合わせると詳細数値を表示';
    readout.textContent = defaultReadoutText;

    const unit = options.unit || '';
    const maxGapSec = Math.max(120, xSpan * 0.12);
    const ySpan = Math.max(1e-6, yMax - yMin);

    function clearHover() {
      hoverLine.setAttribute('class', 'chart-hover-line hidden');
      hoverDots.forEach((dot, idx) => {
        dot.setAttribute('class', `chart-hover-dot ${seriesList[idx].dotClass || ''} hidden`);
      });
      readout.className = 'chart-readout';
      readout.textContent = defaultReadoutText;
    }

    function updateHoverFromClientX(clientX) {
      if (typeof svg.getBoundingClientRect !== 'function') return;
      const rect = svg.getBoundingClientRect();
      if (!rect || rect.width <= 0) return;
      const svgX = ((clientX - rect.left) / rect.width) * width;
      const clampedX = Math.max(pad.left, Math.min(width - pad.right, svgX));
      const frac = (clampedX - pad.left) / innerW;
      const targetTs = xMin + frac * xSpan;

      const matches = seriesList.map(s => findNearestPoint(s.points || [], valueKey, targetTs, maxGapSec));
      const matchedPts = matches.filter(Boolean);
      if (!matchedPts.length) {
        clearHover();
        return;
      }

      let anchorTs = targetTs;
      let minDist = Infinity;
      for (const p of matchedPts) {
        const dist = Math.abs(p.ts - targetTs);
        if (dist < minDist) {
          minDist = dist;
          anchorTs = p.ts;
        }
      }
      const lineX = pad.left + ((anchorTs - xMin) / xSpan) * innerW;
      hoverLine.setAttribute('x1', lineX.toFixed(1));
      hoverLine.setAttribute('x2', lineX.toFixed(1));
      hoverLine.setAttribute('class', 'chart-hover-line');

      const parts = [];
      matches.forEach((pt, idx) => {
        const s = seriesList[idx];
        const dot = hoverDots[idx];
        if (!pt) {
          dot.setAttribute('class', `chart-hover-dot ${s.dotClass || ''} hidden`);
          return;
        }
        const val = pt[valueKey];
        const px = pad.left + ((pt.ts - xMin) / xSpan) * innerW;
        const clampedVal = Math.max(yMin, Math.min(yMax, val));
        const py = pad.top + innerH - ((clampedVal - yMin) / ySpan) * innerH;
        dot.setAttribute('cx', px.toFixed(1));
        dot.setAttribute('cy', py.toFixed(1));
        dot.setAttribute('class', `chart-hover-dot ${s.dotClass || ''}`);
        const lbl = s.label || `系列${idx + 1}`;
        parts.push(`${lbl}: ${val.toFixed(1)}${unit}`);
      });

      const tsLabel = fmtAxisTime(anchorTs, Math.max(xSpan, 37 * 3600));
      readout.className = 'chart-readout active';
      readout.textContent = `${tsLabel}  |  ${parts.join('  /  ')}`;
    }

    if (typeof hitArea.addEventListener === 'function') {
      hitArea.addEventListener('pointermove', ev => {
        if (typeof ev.clientX === 'number') updateHoverFromClientX(ev.clientX);
      });
      hitArea.addEventListener('pointerdown', ev => {
        if (typeof ev.clientX === 'number') updateHoverFromClientX(ev.clientX);
      });
      hitArea.addEventListener('pointerleave', clearHover);
    }

    container.appendChild(svg);
    container.appendChild(readout);
  }

  function renderIncidents(incidents) {
    const body = document.getElementById('incidents-body');
    const countEl = document.getElementById('incidents-count');
    if (!body) return;
    const list = Array.isArray(incidents) ? incidents : [];
    if (countEl) countEl.textContent = `${list.length}件`;

    clearChildren(body);
    if (!list.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 6;
      td.className = 'empty';
      td.textContent = 'データなし';
      tr.appendChild(td);
      body.appendChild(tr);
      return;
    }

    for (const inc of list) {
      const tr = document.createElement('tr');

      const tdStart = document.createElement('td');
      tdStart.className = 'ts-cell';
      tdStart.setAttribute('data-label', '発生');
      tdStart.textContent = fmtTs(inc.started_at_iso);

      const tdEnd = document.createElement('td');
      tdEnd.className = 'ts-cell';
      tdEnd.setAttribute('data-label', '復旧');
      tdEnd.textContent = inc.resolved_at_iso ? fmtTs(inc.resolved_at_iso) : '継続中';

      const tdKind = document.createElement('td');
      tdKind.setAttribute('data-label', '種別');
      const badge = document.createElement('span');
      const openBadgeCls = inc.severity === 'critical' ? 'badge-red' : 'badge-orange';
      badge.className = `badge ${inc.resolved_at_iso ? 'badge-gray' : openBadgeCls}`;
      const rawKind = String(inc.kind || '-');
      badge.textContent = getIncidentKindLabel(rawKind);
      badge.title = rawKind;
      tdKind.appendChild(badge);

      const tdTarget = document.createElement('td');
      tdTarget.setAttribute('data-label', '対象');
      tdTarget.textContent = String(inc.target || '-');

      const tdPeak = document.createElement('td');
      tdPeak.className = 'ts-cell';
      tdPeak.setAttribute('data-label', '最大値');
      tdPeak.textContent = fmtIncidentPeak(inc.kind, inc.peak_value);

      const tdSummary = document.createElement('td');
      tdSummary.setAttribute('data-label', '概要');
      tdSummary.textContent = String(inc.summary || '-');

      tr.appendChild(tdStart);
      tr.appendChild(tdEnd);
      tr.appendChild(tdKind);
      tr.appendChild(tdTarget);
      tr.appendChild(tdPeak);
      tr.appendChild(tdSummary);
      body.appendChild(tr);
    }
  }

  function renderWanIpHistory(data) {
    const body = document.getElementById('wan-ip-body');
    const countEl = document.getElementById('wan-ip-count');
    if (!body) return;
    const list = (data && Array.isArray(data.history)) ? data.history : [];
    if (countEl) countEl.textContent = `${list.length}件`;

    clearChildren(body);
    if (!list.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 5;
      td.className = 'empty';
      td.textContent = 'データなし';
      tr.appendChild(td);
      body.appendChild(tr);
      return;
    }

    for (const row of list) {
      const tr = document.createElement('tr');

      const tdTs = document.createElement('td');
      tdTs.className = 'ts-cell';
      tdTs.setAttribute('data-label', '検知');
      tdTs.textContent = fmtTs(row.detected_at_iso);

      const tdVer = document.createElement('td');
      tdVer.setAttribute('data-label', '種別');
      const badge = document.createElement('span');
      badge.className = 'badge badge-blue';
      badge.textContent = `IPv${row.ip_version ?? '?'}`;
      tdVer.appendChild(badge);

      const ipCls = row.ip_version === 4 ? 'mono-v4' : 'mono-wrap';
      const tdIp = document.createElement('td');
      tdIp.className = ipCls;
      tdIp.setAttribute('data-label', 'IP');
      tdIp.textContent = String(row.ip_address || '-');

      const tdPrev = document.createElement('td');
      tdPrev.className = ipCls;
      tdPrev.setAttribute('data-label', '前回 IP');
      tdPrev.textContent = row.previous_ip ? String(row.previous_ip) : '(初回)';

      const tdSrc = document.createElement('td');
      tdSrc.setAttribute('data-label', '取得元');
      tdSrc.textContent = row.source ? String(row.source) : '-';

      tr.appendChild(tdTs);
      tr.appendChild(tdVer);
      tr.appendChild(tdIp);
      tr.appendChild(tdPrev);
      tr.appendChild(tdSrc);
      body.appendChild(tr);
    }
  }

  async function loadQualityOverview() {
    try {
      const res = await fetchJsonWithEtag(fetchCache.qualityOverview, '/api/quality/overview');
      if (res.notModified) return;
      renderQualityOverview(res.data);
    } catch {
      // 品質エンドポイント未対応または一時失敗時は静かにフォールバック
    }
  }

  async function loadQualityCharts() {
    if (chartsController) {
      try {
        chartsController.abort();
      } catch {
        // ignore abort error
      }
    }
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    chartsController = controller;
    const signal = controller ? controller.signal : undefined;

    const range = selectedChartRange;
    const reqId = ++chartsReqSeq;
    const rttEl = document.getElementById('chart-rtt');
    const lossEl = document.getElementById('chart-loss');
    const dnsHttpEl = document.getElementById('chart-dns-http');
    if (!rttEl && !lossEl && !dnsHttpEl) return { skippedRedraw: false, rendered: false };

    const probes = ['icmp_router', 'icmp_v4', 'icmp_v6', 'dns_router', 'dns_ext', 'http'];
    const fetched = await Promise.all(
      probes.map(async p => {
        const cacheKey = `${p}|${range}`;
        let slot = timeseriesCache.get(cacheKey);
        if (!slot) {
          slot = { url: '', etag: '', body: '', data: null };
          timeseriesCache.set(cacheKey, slot);
        }
        const url = `/api/quality/timeseries?probe=${encodeURIComponent(p)}&range=${encodeURIComponent(range)}`;
        try {
          const res = await fetchJsonWithEtag(slot, url, { signal });
          const data = res.data || { probe: p, points: [], reboots: [] };
          return { probe: p, data, notModified: Boolean(res.notModified) };
        } catch (err) {
          if (err && err.name === 'AbortError') {
            return { probe: p, aborted: true, data: null, notModified: false };
          }
          return {
            probe: p,
            data: slot.data || { probe: p, points: [], reboots: [] },
            notModified: false,
          };
        }
      })
    );
    if (reqId !== chartsReqSeq || fetched.some(item => item.aborted)) {
      return { skippedRedraw: false, rendered: false, aborted: true };
    }
    if (chartsController === controller) {
      chartsController = null;
    }

    const allNotModified = fetched.every(item => item.notModified);
    if (allNotModified && lastRenderedChartRange === range) {
      return { skippedRedraw: true, rendered: false };
    }

    const byProbe = Object.fromEntries(fetched.map(item => [item.probe, item.data]));
    const reboots = (byProbe.icmp_v4 && byProbe.icmp_v4.reboots) || (byProbe.icmp_router && byProbe.icmp_router.reboots) || [];

    renderSvgChart(
      rttEl,
      [
        { label: 'ルーター', cssClass: 'series-router', dotClass: 'dot-router', points: (byProbe.icmp_router && byProbe.icmp_router.points) || [] },
        { label: '外部 IPv4', cssClass: 'series-v4', dotClass: 'dot-v4', points: (byProbe.icmp_v4 && byProbe.icmp_v4.points) || [] },
        { label: '外部 IPv6', cssClass: 'series-v6', dotClass: 'dot-v6', points: (byProbe.icmp_v6 && byProbe.icmp_v6.points) || [] },
      ],
      { valueKey: 'latency_ms', unit: 'ms', yMin: 0, reboots }
    );
    renderSvgChart(
      lossEl,
      [
        { label: 'ルーター', cssClass: 'series-router', dotClass: 'dot-router', points: (byProbe.icmp_router && byProbe.icmp_router.points) || [] },
        { label: '外部 IPv4', cssClass: 'series-v4', dotClass: 'dot-v4', points: (byProbe.icmp_v4 && byProbe.icmp_v4.points) || [] },
        { label: '外部 IPv6', cssClass: 'series-v6', dotClass: 'dot-v6', points: (byProbe.icmp_v6 && byProbe.icmp_v6.points) || [] },
      ],
      { valueKey: 'loss_pct', unit: '%', yMin: 0, yMax: 100 }
    );
    renderSvgChart(
      dnsHttpEl,
      [
        { label: 'ルーター DNS', cssClass: 'series-dns-router', dotClass: 'dot-dns-router', points: (byProbe.dns_router && byProbe.dns_router.points) || [] },
        { label: '外部 DNS', cssClass: 'series-dns-ext', dotClass: 'dot-dns-ext', points: (byProbe.dns_ext && byProbe.dns_ext.points) || [] },
        { label: 'HTTP', cssClass: 'series-http', dotClass: 'dot-http', points: (byProbe.http && byProbe.http.points) || [] },
      ],
      { valueKey: 'latency_ms', unit: 'ms', yMin: 0 }
    );
    lastRenderedChartRange = range;
    return { skippedRedraw: false, rendered: true };
  }

  async function loadIncidents() {
    try {
      const res = await fetchJsonWithEtag(fetchCache.incidents, '/api/incidents?limit=50');
      if (res.notModified) return;
      renderIncidents(res.data);
    } catch {
      // ignore
    }
  }

  async function loadWanIp() {
    try {
      const res = await fetchJsonWithEtag(fetchCache.wanIp, '/api/wan-ip?limit=20');
      if (res.notModified) return;
      renderWanIpHistory(res.data);
    } catch {
      // ignore
    }
  }

  function setChartRange(range) {
    if (!VALID_RANGES.has(range)) return;
    selectedChartRange = range;
    document.querySelectorAll('.seg-btn[data-range]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.range === range);
    });
    loadQualityCharts();
  }

  function setEventMode(mode) {
    if (!VALID_MODES.has(mode) || mode === eventMode) return;
    eventMode = mode;
    writePref('rm_event_mode', mode);
    syncEventControls();
    loadEvents();
  }

  function setEventLimit(val) {
    const parsed = parseInt(val, 10);
    if (!VALID_LIMITS.has(parsed) || parsed === eventLimit) return;
    eventLimit = parsed;
    writePref('rm_event_limit', parsed);
    syncEventControls();
    loadEvents();
  }

  function setEventTypeFilter(val) {
    eventTypeFilter = typeof val === 'string' ? val.trim() : '';
    loadEvents();
  }

  function onEventSearchInput(val) {
    eventSearchQuery = typeof val === 'string' ? val.trim() : '';
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = setTimeout(() => {
      loadEvents();
    }, 250);
  }

  function onSummaryDateChange(val) {
    const today = localTodayIso();
    selectedDate = (val && val !== today) ? val : '';
    loadSummary();
  }

  function resetSummaryDate() {
    selectedDate = '';
    const dateInput = document.getElementById('summary-date');
    if (dateInput) dateInput.value = localTodayIso();
    loadSummary();
  }

  function toggleRebootsExpand() {
    rebootsExpanded = !rebootsExpanded;
    const wrap = document.getElementById('reboots-wrap');
    const btn = document.getElementById('toggle-reboots-expand');
    if (wrap) wrap.classList.toggle('expanded', rebootsExpanded);
    if (btn) btn.textContent = rebootsExpanded ? 'コンパクトに戻す' : '高さを広げる';
  }

  function renderPauseState() {
    const btn = document.getElementById('btn-pause');
    const wrap = document.getElementById('countdown-wrap');
    renderErrorAndStatusIndicator();
    if (btn) {
      btn.classList.toggle('paused', autoRefreshPaused);
      btn.textContent = autoRefreshPaused ? '▶' : '⏸';
      btn.setAttribute('aria-pressed', autoRefreshPaused ? 'true' : 'false');
      btn.setAttribute('aria-label', autoRefreshPaused ? '自動更新を再開' : '自動更新を一時停止');
    }
    if (wrap) {
      wrap.innerHTML = autoRefreshPaused
        ? '一時停止中'
        : `次回更新 <span id="refresh-countdown">${countdown}</span>s`;
    }
  }

  function togglePause() {
    autoRefreshPaused = !autoRefreshPaused;
    if (autoRefreshPaused) {
      clearInterval(countdownTimer);
      renderPauseState();
    } else {
      renderPauseState();
      resetCountdown();
    }
  }

  let isRefreshing = false;

  async function refresh(forceReboots = false) {
    if (isRefreshing) return;
    isRefreshing = true;
    clearInterval(countdownTimer);
    try {
      const [summary] = await Promise.all([
        loadSummary(),
        loadEvents(),
        loadQualityOverview(),
        loadQualityCharts(),
        loadIncidents(),
        loadWanIp(),
      ]);
      const nextRebootTotal = (summary && summary.reboot && typeof summary.reboot.total === 'number')
        ? summary.reboot.total
        : null;
      const needReboots =
        forceReboots ||
        !rebootsLoadedOnce ||
        (nextRebootTotal !== null && nextRebootTotal !== lastRebootTotal);
      if (needReboots) {
        const ok = await loadReboots();
        if (ok && nextRebootTotal !== null) {
          lastRebootTotal = nextRebootTotal;
        }
      }
    } finally {
      isRefreshing = false;
      if (!autoRefreshPaused && !document.hidden) {
        resetCountdown();
      }
    }
  }

  function resetCountdown() {
    countdown = refreshIntervalSeconds;
    renderPauseState();
    clearInterval(countdownTimer);
    if (autoRefreshPaused || document.hidden) return;
    countdownTimer = setInterval(() => {
      if (autoRefreshPaused || document.hidden) {
        clearInterval(countdownTimer);
        return;
      }
      countdown = Math.max(0, countdown - 1);
      const cdEl = document.getElementById('refresh-countdown');
      if (cdEl) cdEl.textContent = String(countdown);
      if (countdown <= 0) {
        refresh();
      }
    }, 1000);
  }

  function bindEventListeners() {
    const refreshBtn = document.getElementById('btn-refresh');
    if (refreshBtn) refreshBtn.addEventListener('click', () => refresh(true));

    const pauseBtn = document.getElementById('btn-pause');
    if (pauseBtn) pauseBtn.addEventListener('click', togglePause);

    const summaryDateInput = document.getElementById('summary-date');
    if (summaryDateInput) {
      summaryDateInput.addEventListener('change', ev => onSummaryDateChange(ev.target.value));
    }

    const todayBtn = document.getElementById('btn-date-today');
    if (todayBtn) todayBtn.addEventListener('click', resetSummaryDate);

    document.querySelectorAll('.seg-btn[data-mode]').forEach(btn => {
      btn.addEventListener('click', () => setEventMode(btn.dataset.mode));
    });

    document.querySelectorAll('.seg-btn[data-range]').forEach(btn => {
      btn.addEventListener('click', () => setChartRange(btn.dataset.range));
    });

    const typeSel = document.getElementById('events-type');
    if (typeSel) {
      typeSel.addEventListener('change', ev => setEventTypeFilter(ev.target.value));
    }

    const searchInput = document.getElementById('events-search');
    if (searchInput) {
      searchInput.addEventListener('input', ev => onEventSearchInput(ev.target.value));
    }

    const limitSel = document.getElementById('events-limit');
    if (limitSel) {
      limitSel.addEventListener('change', ev => setEventLimit(ev.target.value));
    }

    const expandBtn = document.getElementById('toggle-reboots-expand');
    if (expandBtn) expandBtn.addEventListener('click', toggleRebootsExpand);

    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        clearInterval(countdownTimer);
      } else if (!autoRefreshPaused) {
        refresh();
      }
    });
  }

  async function init() {
    const hasEmbedded = loadEmbeddedMeta();
    bindEventListeners();
    populateEventTypeSelect();
    syncEventControls();
    countdown = refreshIntervalSeconds;
    renderPauseState();
    if (!hasEmbedded) {
      await fetchMetaFallback();
    }
    await refresh(true);
  }

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
      applyMeta,
      escapeHtml,
      fmtTs,
      fmtAge,
      fmtDuration: fmtAge,
      fmtRtt,
      eventBadgeClass,
      getBadge: eventBadgeClass,
      eventLabel,
      getEventLabel: eventLabel,
      fmtReason,
      fmtKV,
      fmtDetails: fmtKV,
      computeMonitorPill,
      computeStabilityCard,
      computeErrorAndIndicatorState,
      buildQualityCardsData,
      buildPolylinePath,
      fmtAxisTime,
      findNearestPoint,
      getIncidentKindLabel,
      renderQualityOverview,
      renderSvgChart,
      renderIncidents,
      renderWanIpHistory,
      loadQualityCharts,
      setChartRange,
      setEndpointError,
      getIndicatorState: () => computeErrorAndIndicatorState(),
      setLastMonitorPill: pill => { lastMonitorPill = pill; },
      setLatestMonitorAlive: alive => { latestMonitorAlive = alive; },
      resetTestState: () => {
        activeErrors.clear();
        timeseriesCache.clear();
        selectedChartRange = '24h';
        lastRenderedChartRange = '';
        chartsReqSeq = 0;
        if (chartsController) {
          try { chartsController.abort(); } catch {}
          chartsController = null;
        }
        latestMonitorAlive = null;
        lastMonitorPill = { text: '確認中...', cls: 'monitor-pill muted' };
        autoRefreshPaused = false;
      },
    };
  }

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', init);
    } else {
      init();
    }
  }
})();
