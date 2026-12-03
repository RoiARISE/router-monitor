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
    summary: { url: '', etag: '', body: '' },
    events:  { url: '', etag: '', body: '' },
    reboots: { url: '', etag: '', body: '' },
  };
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

  async function fetchJsonWithEtag(cacheSlot, url) {
    const headers = { Accept: 'application/json' };
    if (cacheSlot.url === url && cacheSlot.etag) {
      headers['If-None-Match'] = cacheSlot.etag;
    }

    const res = await fetch(url, { headers });
    if (res.status === 304) {
      return { notModified: true, sameBody: true, res, data: null, rawText: cacheSlot.body };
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

    if (result.notModified) {
      return { notModified: true };
    }

    const r = result.data;
    if (!r || typeof r !== 'object') {
      setEndpointError('summary', 'サマリー応答形式が不正です');
      return null;
    }

    const lastUpdEl = document.getElementById('last-updated');
    if (lastUpdEl) lastUpdEl.textContent = fmtTs(r.last_updated);

    const dateInput = document.getElementById('summary-date');
    if (dateInput && !selectedDate && typeof r.date === 'string') {
      dateInput.value = r.date;
    }

    const reboot = r.reboot || { total: 0, month: 0, today: 0 };
    const ping = r.ping || r.ping_today || { total_cycles: 0, router_false: 0, external_false: 0 };
    const monitor = r.monitor || { alive: false, last_ping_at: null };
    const intervalSec = r.interval_seconds || 30;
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
      const [summary] = await Promise.all([loadSummary(), loadEvents()]);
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
      setEndpointError,
      getIndicatorState: () => computeErrorAndIndicatorState(),
      setLastMonitorPill: pill => { lastMonitorPill = pill; },
      setLatestMonitorAlive: alive => { latestMonitorAlive = alive; },
      resetTestState: () => {
        activeErrors.clear();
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
