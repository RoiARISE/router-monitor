"""
router_monitor/web/app.js の Node.js 実ランタイム単体テスト。
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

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
