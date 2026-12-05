"""
router_monitor/web/app.js の Node.js 実ランタイム単体テスト。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from router_monitor.dashboard_service import build_meta_payload

NODE_BIN = shutil.which("node")
APP_JS_PATH = Path(__file__).resolve().parent.parent / "router_monitor" / "web" / "app.js"

pytestmark = pytest.mark.skipif(NODE_BIN is None, reason="node binary is not available")


def _run_node(script: str) -> subprocess.CompletedProcess[str]:
    assert NODE_BIN is not None
    return subprocess.run(
        [NODE_BIN, "-e", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_app_js_syntax_check() -> None:
    assert NODE_BIN is not None
    proc = subprocess.run(
        [NODE_BIN, "--check", str(APP_JS_PATH)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, f"node --check failed:\n{proc.stderr}"


def test_escape_html_and_fmt_details_xss_protection() -> None:
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});

    const escaped = app.escapeHtml('<script>alert("x" & \\'y\\')</script>');
    assert.strictEqual(
      escaped,
      '&lt;script&gt;alert(&quot;x&quot; &amp; &#039;y&#039;)&lt;/script&gt;'
    );
    assert.ok(!escaped.includes('<script>'));

    const details = app.fmtDetails({{
      timestamp: '2026-06-20T00:00:00+09:00',
      event: 'cycle_error',
      router_ping_ms: 1.5,
      error: '<img src=x onerror=alert(1)>',
    }});
    assert.ok(!details.includes('timestamp='));
    assert.ok(!details.includes('event='));
    assert.ok(details.includes('1.5ms'));
    assert.ok(details.includes('&lt;img src=x onerror=alert(1)&gt;'));
    assert.ok(!details.includes('<img'));
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr


def test_fmt_ts_and_fmt_duration_guards() -> None:
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});

    // 非文字列・空文字ガード
    assert.strictEqual(app.fmtTs(null), '--');
    assert.strictEqual(app.fmtTs(undefined), '--');
    assert.strictEqual(app.fmtTs(12345), '--');
    assert.strictEqual(app.fmtTs({{}}), '--');
    assert.strictEqual(app.fmtTs('   '), '--');

    // 正常 ISO 文字列は YYYY-MM-DD HH:MM:SS <TZ> 形式になる
    const formatted = app.fmtTs('2026-06-20T00:00:00Z');
    assert.match(formatted, /^\\d{{4}}-\\d{{2}}-\\d{{2}} \\d{{2}}:\\d{{2}}:\\d{{2}} .+/);

    // 不正日付文字列は壊れず安全フォールバック
    assert.strictEqual(app.fmtTs('not-a-date'), 'not-a-date');

    // fmtDuration / fmtAge
    assert.strictEqual(app.fmtDuration(null), '--');
    assert.strictEqual(app.fmtDuration(42), '42秒前');
    assert.strictEqual(app.fmtDuration(125), '2分5秒前');
    assert.strictEqual(app.fmtDuration(3720), '1時間2分前');
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr


def test_prototype_keys_safe_lookup() -> None:
    meta = build_meta_payload(refresh_interval_seconds=30)
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});
    app.applyMeta({json.dumps(meta, ensure_ascii=False)});

    for (const protoKey of ['constructor', '__proto__', 'toString', 'hasOwnProperty']) {{
      const badge = app.getBadge({{ event: protoKey }});
      assert.strictEqual(badge, 'badge-gray', `unexpected badge for ${{protoKey}}: ${{badge}}`);

      const label = app.getEventLabel(protoKey);
      assert.strictEqual(label, protoKey, `unexpected label for ${{protoKey}}: ${{label}}`);

      const reasonHtml = app.fmtReason(protoKey);
      assert.ok(reasonHtml.includes('badge-gray'), `unexpected reason for ${{protoKey}}: ${{reasonHtml}}`);
    }}

    // 正常イベントのラベル・バッジ解決
    assert.strictEqual(app.getEventLabel('router_down_confirmed'), 'ルーター無応答確定');
    assert.strictEqual(app.getBadge({{ event: 'router_down_confirmed' }}), 'badge-red');
    assert.strictEqual(app.getBadge({{ event: 'ping_cycle', router_ok: false, external_ok: false }}), 'badge-red');
    assert.strictEqual(app.getBadge({{ event: 'ping_cycle', router_ok: true, external_ok: false }}), 'badge-orange');
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr


def test_stability_four_levels_and_zero_cycles_display() -> None:
    meta = build_meta_payload(refresh_interval_seconds=30)
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});
    app.applyMeta({json.dumps(meta, ensure_ascii=False)});

    // 0 件時は中立グレーの「監視記録なし」
    const resNone = app.computeStabilityCard({{
      ping: {{ total_cycles: 0, router_false: 0, external_false: 0 }},
      reboot: {{ today: 0, month: 0, total: 0 }},
    }}, '今日');
    assert.strictEqual(resNone.level, 'none');
    assert.strictEqual(resNone.card.value, '監視記録なし');
    assert.strictEqual(resNone.card.cls, 'muted');
    assert.strictEqual(resNone.card.valueText, true);

    // 100% かつ再起動 0 回 -> good (✅ green)
    const resGood = app.computeStabilityCard({{
      ping: {{ total_cycles: 1000, router_false: 0, external_false: 0 }},
      reboot: {{ today: 0, month: 0, total: 0 }},
    }}, '今日');
    assert.strictEqual(resGood.level, 'good');
    assert.strictEqual(resGood.card.value, '✅');
    assert.strictEqual(resGood.card.cls, 'green');

    // 成功率 98% (>=95%, <99.5%) -> warn (⚠️ orange)
    const resWarn = app.computeStabilityCard({{
      ping: {{ total_cycles: 100, router_false: 0, external_false: 2 }},
      reboot: {{ today: 0, month: 0, total: 0 }},
    }}, '今日');
    assert.strictEqual(resWarn.level, 'warn');
    assert.strictEqual(resWarn.card.value, '⚠️');
    assert.strictEqual(resWarn.card.cls, 'orange');

    // 成功率 100% でも再起動あり -> warn
    const resWarnReboot = app.computeStabilityCard({{
      ping: {{ total_cycles: 100, router_false: 0, external_false: 0 }},
      reboot: {{ today: 1, month: 1, total: 1 }},
    }}, '今日');
    assert.strictEqual(resWarnReboot.level, 'warn');
    assert.strictEqual(resWarnReboot.card.cls, 'orange');

    // 成功率 80% (<95%) -> bad (🚨 red)
    const resBad = app.computeStabilityCard({{
      ping: {{ total_cycles: 100, router_false: 10, external_false: 20 }},
      reboot: {{ today: 0, month: 0, total: 0 }},
    }}, '今日');
    assert.strictEqual(resBad.level, 'bad');
    assert.strictEqual(resBad.card.value, '🚨');
    assert.strictEqual(resBad.card.cls, 'red');
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr


def test_error_banner_and_monitor_pill_recovery() -> None:
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});
    app.resetTestState();

    // 正常稼働時の monitor-pill 状態を記録
    const healthyPill = app.computeMonitorPill({{
      alive: true,
      last_ping_at: '2026-06-20T00:00:00Z',
      age_seconds: 5,
      router_rtt_ms: 1.2,
      external_rtt_ms: 8.5,
    }});
    assert.strictEqual(healthyPill.cls, 'monitor-pill');
    assert.ok(healthyPill.text.includes('監視稼働中'));
    app.setLatestMonitorAlive(true);
    app.setLastMonitorPill(healthyPill);

    // エラー発生 (/api/events 失敗) -> 通信エラー表示・赤ドット
    app.setEndpointError('events', 'イベント取得失敗: HTTP 500');
    const errState = app.getIndicatorState();
    assert.strictEqual(errState.hasError, true);
    assert.strictEqual(errState.errorBannerVisible, true);
    assert.ok(errState.errorBannerText.includes('HTTP 500'));
    assert.strictEqual(errState.dotError, true);
    assert.strictEqual(errState.pillText, '通信エラー');
    assert.strictEqual(errState.pillCls, 'monitor-pill error');

    // エラー解消 (/api/events 復帰や /api/summary 304 復帰) -> 元の監視稼働中表示へ復元
    app.setEndpointError('events', null);
    const recoveredState = app.getIndicatorState();
    assert.strictEqual(recoveredState.hasError, false);
    assert.strictEqual(recoveredState.errorBannerVisible, false);
    assert.strictEqual(recoveredState.dotError, false);
    assert.strictEqual(recoveredState.pillText, healthyPill.text);
    assert.strictEqual(recoveredState.pillCls, healthyPill.cls);

    // 監視遅延・停止状態でエラー→復帰した場合は遅延状態へ戻る
    const stalePill = app.computeMonitorPill({{
      alive: false,
      last_ping_at: '2026-06-20T00:00:00Z',
      age_seconds: 180,
    }});
    assert.strictEqual(stalePill.cls, 'monitor-pill error');
    assert.ok(stalePill.text.includes('監視遅延・停止'));
    app.setLatestMonitorAlive(false);
    app.setLastMonitorPill(stalePill);
    app.setEndpointError('summary', 'HTTP 503');
    assert.strictEqual(app.getIndicatorState().pillText, '通信エラー');
    app.setEndpointError('summary', null);
    const staleRecovered = app.getIndicatorState();
    assert.strictEqual(staleRecovered.hasError, false);
    assert.strictEqual(staleRecovered.dotError, true);
    assert.strictEqual(staleRecovered.pillText, stalePill.text);
    assert.strictEqual(staleRecovered.pillCls, stalePill.cls);
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr


def test_web_csp_and_html_sections() -> None:
    html_path = APP_JS_PATH.with_name("index.html")
    html = html_path.read_text(encoding="utf-8")
    js = APP_JS_PATH.read_text(encoding="utf-8")

    # CSP compliance: no inline style attributes or .style mutations
    assert 'style="' not in html
    assert ".style." not in js
    assert "setAttribute('style'" not in js and 'setAttribute("style"' not in js
    # Only dashboard-meta JSON script + external app.js script
    assert html.count("<script") == 2

    for required_id in (
        'id="section-quality"',
        'id="quality-cards"',
        'id="quality-bars"',
        'id="section-charts"',
        'id="chart-rtt"',
        'id="chart-loss"',
        'id="chart-dns-http"',
        'id="section-incidents"',
        'id="incidents-body"',
        'id="section-wan-ip"',
        'id="wan-ip-body"',
        'data-range="1h"',
        'data-range="6h"',
        'data-range="24h"',
        'data-range="7d"',
        'data-range="30d"',
    ):
        assert required_id in html, f"missing {required_id} in index.html"


def test_quality_cards_polyline_and_xss_safe_dom_rendering() -> None:
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});

    // buildQualityCardsData
    const cards = app.buildQualityCardsData({{
      available: true,
      latest: {{
        icmp_router: {{ ok: true, latency_ms: 1.2, loss_pct: 0.0, jitter_ms: 0.3, target: '192.168.0.1' }},
        icmp_v4: {{ ok: true, latency_ms: 11.5, loss_pct: 25.0, jitter_ms: 2.1, target: '1.1.1.1' }},
        icmp_v6: null,
        dns_router: {{ ok: true, latency_ms: 3.4, target: '192.168.0.1' }},
        dns_ext: {{ ok: false, error: 'timeout', target: '1.1.1.1' }},
        http: {{ ok: true, latency_ms: 45.0, status_code: 204, target: 'Google 204' }},
      }},
      wan_ip: {{
        v4: {{ ip_address: '203.0.113.10' }},
        v6: {{ ip_address: '2001:db8::1' }},
      }},
    }});
    assert.strictEqual(cards.length, 7);
    assert.strictEqual(cards[0].cls, 'green');
    assert.strictEqual(cards[1].cls, 'orange'); // partial loss -> orange
    assert.strictEqual(cards[2].cls, 'muted');  // null -> muted
    assert.strictEqual(cards[4].cls, 'red');    // dns_ext failed -> red
    assert.strictEqual(cards[6].value, '203.0.113.10');

    // buildPolylinePath with null gap
    const d = app.buildPolylinePath(
      [
        {{ ts: 0, latency_ms: 10 }},
        {{ ts: 50, latency_ms: null }},
        {{ ts: 100, latency_ms: 20 }},
      ],
      'latency_ms', 0, 100, 0, 20, 200, 100,
      {{ top: 10, right: 10, bottom: 10, left: 10 }}
    );
    assert.ok(d.startsWith('M10.0,'));
    assert.ok(d.includes(' M190.0,'));

    // Minimal fake DOM to verify renderIncidents & renderWanIpHistory use textContent (no innerHTML XSS)
    function makeEl(tag) {{
      return {{
        tagName: tag,
        children: [],
        attributes: {{}},
        className: '',
        colSpan: 1,
        _text: '',
        set textContent(v) {{ this._text = String(v); }},
        get textContent() {{ return this._text; }},
        get firstChild() {{ return this.children[0] || null; }},
        removeChild(c) {{ this.children = this.children.filter(x => x !== c); }},
        appendChild(c) {{ this.children.push(c); return c; }},
        setAttribute(k, v) {{ this.attributes[k] = v; }},
      }};
    }}
    const incBody = makeEl('tbody');
    const incCount = makeEl('span');
    const wanBody = makeEl('tbody');
    const wanCount = makeEl('span');
    global.document = {{
      getElementById: id => ({{
        'incidents-body': incBody,
        'incidents-count': incCount,
        'wan-ip-body': wanBody,
        'wan-ip-count': wanCount,
      }}[id] || null),
      createElement: tag => makeEl(tag),
      createElementNS: (_ns, tag) => makeEl(tag),
    }};

    app.renderIncidents([{{
      started_at_iso: '2026-06-20T00:00:00+09:00',
      resolved_at_iso: null,
      kind: '<script>xss</script>',
      target: '1.1.1.1',
      peak_value: 150.5,
      summary: '<img src=x onerror=alert(1)>',
    }}]);
    assert.strictEqual(incCount.textContent, '1件');
    assert.strictEqual(incBody.children.length, 1);
    assert.strictEqual(incBody.children[0].children[5].textContent, '<img src=x onerror=alert(1)>');

    app.renderWanIpHistory({{
      history: [{{
        detected_at_iso: '2026-06-20T01:00:00+09:00',
        ip_version: 4,
        ip_address: '203.0.113.2',
        previous_ip: '203.0.113.1',
        source: 'https://api.ipify.org',
      }}],
    }});
    assert.strictEqual(wanCount.textContent, '1件');
    assert.strictEqual(wanBody.children[0].children[2].textContent, '203.0.113.2');
    assert.strictEqual(wanBody.children[0].children[2].className, 'mono-v4');
    assert.strictEqual(wanBody.children[0].children[2].attributes['data-label'], 'IP');
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr


def test_chart_axis_hover_and_mobile_card_attributes() -> None:
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});

    // fmtAxisTime 3-tier ranges
    const ts = Date.UTC(2026, 11, 3, 10, 30, 0) / 1000;
    assert.match(app.fmtAxisTime(ts, 3600), /^\\d{{2}}:\\d{{2}}$/);
    assert.match(app.fmtAxisTime(ts, 3 * 86400), /^\\d{{2}}\\/\\d{{2}} \\d{{2}}:\\d{{2}}$/);
    assert.match(app.fmtAxisTime(ts, 10 * 86400), /^\\d{{2}}\\/\\d{{2}}$/);

    // getIncidentKindLabel safe lookup (incl. prototype keys)
    assert.strictEqual(app.getIncidentKindLabel('dns_ext_fail'), '外部 DNS 異常');
    assert.strictEqual(app.getIncidentKindLabel('constructor'), 'constructor');

    // findNearestPoint
    const pts = [
      {{ ts: 1000, latency_ms: 10.5 }},
      {{ ts: 1060, latency_ms: null }},
      {{ ts: 1120, latency_ms: 25.0 }},
    ];
    assert.strictEqual(app.findNearestPoint(pts, 'latency_ms', 1100, 100).latency_ms, 25.0);
    assert.strictEqual(app.findNearestPoint(pts, 'latency_ms', 5000, 100), null);

    // renderSvgChart interactive hover readout (CSP-safe: no .style.*)
    function makeEl(tag) {{
      const handlers = {{}};
      return {{
        tagName: tag,
        children: [],
        attributes: {{}},
        className: '',
        _text: '',
        _handlers: handlers,
        set textContent(v) {{ this._text = String(v); }},
        get textContent() {{ return this._text; }},
        get firstChild() {{ return this.children[0] || null; }},
        removeChild(c) {{ this.children = this.children.filter(x => x !== c); }},
        appendChild(c) {{ this.children.push(c); return c; }},
        setAttribute(k, v) {{ this.attributes[k] = v; }},
        addEventListener(ev, fn) {{ handlers[ev] = fn; }},
        getBoundingClientRect() {{ return {{ left: 0, width: 600 }}; }},
      }};
    }}
    global.document = {{
      createElement: tag => makeEl(tag),
      createElementNS: (_ns, tag) => makeEl(tag),
    }};
    const host = makeEl('div');
    app.renderSvgChart(
      host,
      [{{ label: '外部 IPv4', cssClass: 'series-v4', dotClass: 'dot-v4', points: [{{ ts: 1700000000, latency_ms: 12.3 }}, {{ ts: 1700003600, latency_ms: 24.6 }}] }}],
      {{ valueKey: 'latency_ms', unit: 'ms', yMin: 0 }}
    );
    const svg = host.children[0];
    const readout = host.children[1];
    assert.strictEqual(readout.className, 'chart-readout');
    const hit = svg.children.find(c => c.attributes.class === 'chart-hit-area');
    assert.ok(hit && typeof hit._handlers.pointermove === 'function');
    hit._handlers.pointermove({{ clientX: 580 }});
    assert.strictEqual(readout.className, 'chart-readout active');
    assert.ok(readout.textContent.includes('外部 IPv4: 24.6ms'));
    hit._handlers.pointerleave();
    assert.strictEqual(readout.className, 'chart-readout');
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr


def test_load_quality_charts_etag_304_skip_redraw_and_abort() -> None:
    script = f"""
    const assert = require('assert');
    const app = require({json.dumps(str(APP_JS_PATH))});
    app.resetTestState();

    function makeEl(tag) {{
      const handlers = {{}};
      return {{
        tagName: tag,
        children: [],
        attributes: {{}},
        className: '',
        _text: '',
        _handlers: handlers,
        set textContent(v) {{ this._text = String(v); }},
        get textContent() {{ return this._text; }},
        get firstChild() {{ return this.children[0] || null; }},
        removeChild(c) {{ this.children = this.children.filter(x => x !== c); }},
        appendChild(c) {{ this.children.push(c); return c; }},
        setAttribute(k, v) {{ this.attributes[k] = v; }},
        addEventListener(ev, fn) {{ handlers[ev] = fn; }},
        getBoundingClientRect() {{ return {{ left: 0, width: 600 }}; }},
      }};
    }}

    const chartRtt = makeEl('div');
    const chartLoss = makeEl('div');
    const chartDnsHttp = makeEl('div');
    global.document = {{
      getElementById: id => ({{
        'chart-rtt': chartRtt,
        'chart-loss': chartLoss,
        'chart-dns-http': chartDnsHttp,
      }}[id] || null),
      querySelectorAll: () => [],
      createElement: tag => makeEl(tag),
      createElementNS: (_ns, tag) => makeEl(tag),
    }};

    const calls = [];
    const seenSignals = [];
    let mode = '200';
    global.fetch = async (url, opts = {{}}) => {{
      calls.push({{ url, headers: opts.headers || {{}}, signal: opts.signal }});
      if (opts.signal) seenSignals.push(opts.signal);
      const u = new URL(url, 'http://localhost');
      const probe = u.searchParams.get('probe');
      const range = u.searchParams.get('range');
      if (mode === '304') {{
        return {{ status: 304, ok: false, headers: {{ get: () => null }} }};
      }}
      const payload = JSON.stringify({{
        probe,
        range,
        points: [{{ ts: 1700000000, latency_ms: 10.5, loss_pct: 0, jitter_ms: 1.0, ok: true }}],
        reboots: [],
      }});
      return {{
        status: 200,
        ok: true,
        headers: {{ get: h => (h.toLowerCase() === 'etag' ? `"etag-${{probe}}-${{range}}"` : null) }},
        text: async () => payload,
      }};
    }};

    (async () => {{
      // 1. Initial 24h load -> 200 OK, renders charts
      const r1 = await app.loadQualityCharts();
      assert.strictEqual(r1.rendered, true);
      assert.strictEqual(r1.skippedRedraw, false);
      assert.strictEqual(calls.length, 6);
      assert.strictEqual(chartRtt.children.length, 2); // svg + readout

      // Sentinel child to verify 304 does NOT clear/redraw DOM
      const sentinel = makeEl('span');
      chartRtt.appendChild(sentinel);

      // 2. Second 24h load -> all 304 Not Modified, skips DOM redraw and sends If-None-Match
      mode = '304';
      const r2 = await app.loadQualityCharts();
      assert.strictEqual(r2.skippedRedraw, true);
      assert.strictEqual(r2.rendered, false);
      assert.strictEqual(calls.length, 12);
      assert.ok(calls.slice(6).every(c => c.headers['If-None-Match'] && c.headers['If-None-Match'].endsWith('-24h"')));
      assert.ok(chartRtt.children.includes(sentinel));

      // 3. Switch range to 6h (200 OK) -> renders new range
      mode = '200';
      app.setChartRange('6h');
      await new Promise(res => setTimeout(res, 20));
      assert.ok(!chartRtt.children.includes(sentinel));

      // 4. Switch back to 24h with 304 -> still redraws because lastRenderedChartRange was 6h!
      chartRtt.appendChild(sentinel);
      mode = '304';
      app.setChartRange('24h');
      await new Promise(res => setTimeout(res, 20));
      assert.ok(!chartRtt.children.includes(sentinel));

      // 5. Overlapping loadQualityCharts aborts previous controller
      const pSlow = app.loadQualityCharts();
      const firstBatchSignal = seenSignals[seenSignals.length - 1];
      const pFast = app.loadQualityCharts();
      await Promise.all([pSlow, pFast]);
      assert.strictEqual(firstBatchSignal.aborted, true);
    }})().catch(err => {{
      console.error(err);
      process.exit(1);
    }});
    """
    proc = _run_node(script)
    assert proc.returncode == 0, proc.stderr
