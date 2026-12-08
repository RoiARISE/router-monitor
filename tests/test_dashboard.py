import base64
import gzip
import http.client
import json
import logging
import re
import socket
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import dashboard
from router_monitor import dashboard_service
from router_monitor.config import Config
from router_monitor.dashboard_service import (
    BoundedLRUCache,
    DashboardService,
    ServiceValidationError,
)
from router_monitor.stats import (
    DEFAULT_MAX_EVENTS_SCAN,
    STABILITY_GOOD_THRESHOLD,
    STABILITY_WARN_THRESHOLD,
)
from tests.conftest import make_config


def _start_server(cfg: Config, host: str = "127.0.0.1", **kwargs):
    server = dashboard.create_server(host, 0, cfg, **kwargs)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def _stop_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _http_get(port: int, path: str, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers = dict(headers or {})
        conn.request("GET", path, headers=req_headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, dict(resp.getheaders()), body
    finally:
        conn.close()


def test_dashboard_endpoints_and_filtering(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path, interval_seconds=15)
    events = [
        {"timestamp": "2026-06-20T00:00:00+09:00", "event": "router_down_confirmed", "fail_count": 6},
    ]
    # 250 件の正常 ping_cycle を後ろに追加（旧実装 limit=200 では重要イベントが消えていた）
    for i in range(250):
        events.append(
            {
                "timestamp": "2026-06-20T01:00:00+09:00",
                "event": "ping_cycle",
                "router_ok": True,
                "external_ok": True,
                "seq": i,
            }
        )
    Path(cfg.logging.events_path).write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    Path(cfg.logging.reboots_path).write_text(
        json.dumps({"timestamp": "2026-06-20T00:01:00+09:00", "event": "reboot", "attempt": 1}) + "\n",
        encoding="utf-8",
    )

    server, port, thread = _start_server(cfg)
    try:
        assert server.service.cache_data is False
        base = f"http://127.0.0.1:{port}"

        with urllib.request.urlopen(f"{base}/") as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "Router Monitor" in html
            assert "fonts.googleapis.com" not in html
            assert "__EVENT_BADGES__" not in html
            assert "__EVENT_LABELS__" not in html
            assert "__REBOOT_REASONS__" not in html
            assert "__DASHBOARD_META__" not in html
            assert '/static/styles.css' in html
            assert '/static/app.js' in html
            assert '<script id="dashboard-meta" type="application/json">' in html
            assert "onclick=" not in html
            assert "onchange=" not in html
            assert "oninput=" not in html
            assert "upstream_prolonged" in html
            assert "ルーター無応答確定" in html
            assert 'data-mode="important"' in html
            assert 'data-mode="notable"' in html
            assert 'data-mode="all"' in html
            assert 'id="events-limit"' in html

            m = re.search(
                r'<script id="dashboard-meta" type="application/json">(.*?)</script>',
                html,
                re.S,
            )
            assert m is not None
            embedded_meta = json.loads(m.group(1))
            assert embedded_meta["refresh_interval_seconds"] == 15
            assert embedded_meta["event_labels"]["router_down_confirmed"] == "ルーター無応答確定"

        with urllib.request.urlopen(f"{base}/api/summary") as resp:
            summary = json.loads(resp.read().decode("utf-8"))
            assert summary["interval_seconds"] == 15
            assert summary["reboot"]["total"] == 1

        # include_ping=0 (デフォルト) なら 250 件の正常 ping をスキップして重要イベントが返る
        with urllib.request.urlopen(f"{base}/api/events?limit=200") as resp:
            notable = json.loads(resp.read().decode("utf-8"))
            assert len(notable) == 1
            assert notable[0]["event"] == "router_down_confirmed"

        # include_ping=1 なら ping_cycle も返る
        with urllib.request.urlopen(f"{base}/api/events?limit=10&include_ping=1") as resp:
            all_ev = json.loads(resp.read().decode("utf-8"))
            assert len(all_ev) == 10
            assert all_ev[0]["event"] == "ping_cycle"

        # limit 上限クランプ & 不正 limit に対する 400
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/events?limit=abc")
        assert excinfo.value.code == 400

        with urllib.request.urlopen(f"{base}/api/reboots") as resp:
            reboots = json.loads(resp.read().decode("utf-8"))
            assert len(reboots) == 1
    finally:
        _stop_server(server, thread)


def test_dashboard_events_3_modes_and_validation(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path, interval_seconds=30)
    events = [
        {"timestamp": "2026-06-20T00:00:00+09:00", "event": "router_down_confirmed", "fail_count": 6},
        {"timestamp": "2026-06-20T00:01:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": False},
        {"timestamp": "2026-06-20T00:02:00+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False},
        {"timestamp": "2026-06-20T00:03:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
    ]
    Path(cfg.logging.events_path).write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    server, port, thread = _start_server(cfg)
    try:
        base = f"http://127.0.0.1:{port}"

        # important: 正常・異常を問わず ping_cycle を除外
        with urllib.request.urlopen(f"{base}/api/events?limit=50&mode=important") as resp:
            important = json.loads(resp.read().decode("utf-8"))
            assert [e["event"] for e in important] == ["router_down_confirmed"]

        # notable: 失敗 ping_cycle + 状態イベントを含む
        with urllib.request.urlopen(f"{base}/api/events?limit=50&mode=notable") as resp:
            notable = json.loads(resp.read().decode("utf-8"))
            assert len(notable) == 3
            assert notable[0]["router_ok"] is False
            assert notable[1]["external_ok"] is False
            assert notable[2]["event"] == "router_down_confirmed"

        # all: 正常 ping_cycle も含む全件
        with urllib.request.urlopen(f"{base}/api/events?limit=50&mode=all") as resp:
            all_ev = json.loads(resp.read().decode("utf-8"))
            assert len(all_ev) == 4

        # 不正 mode は 400
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"{base}/api/events?limit=50&mode=bogus")
        assert excinfo.value.code == 400
    finally:
        _stop_server(server, thread)


def test_dashboard_service_direct_without_http(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, interval_seconds=20)
    now = datetime.now().astimezone()
    recent_ts = (now - timedelta(seconds=10)).isoformat()
    past_date = "2026-06-15"

    events = [
        {"timestamp": f"{past_date}T09:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": False},
        {"timestamp": recent_ts, "event": "ping_cycle", "router_ok": True, "external_ok": True, "router_ping_ms": 2.1, "external_ping_ms": 11.5},
    ]
    Path(cfg.logging.events_path).write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    Path(cfg.logging.state_events_path).write_text(
        "\n".join(
            json.dumps(e)
            for e in [
                {"timestamp": f"{past_date}T09:01:00+09:00", "event": "upstream_down", "detail": "isp_drop"},
                {"timestamp": f"{past_date}T09:05:00+09:00", "event": "upstream_recovered"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    Path(cfg.logging.reboots_path).write_text(
        "\n".join(
            json.dumps({"timestamp": f"{past_date}T09:02:00+09:00", "event": "reboot", "attempt": i})
            for i in range(1, 6)
        )
        + "\n",
        encoding="utf-8",
    )

    svc = DashboardService(cfg, cache_size=4)

    # meta
    meta_resp = svc.get_meta(now=now)
    assert meta_resp.data["refresh_interval_seconds"] == 20
    assert meta_resp.data["max_events_scan"] == DEFAULT_MAX_EVENTS_SCAN
    assert meta_resp.data["stability_thresholds"] == {
        "good": STABILITY_GOOD_THRESHOLD,
        "warn": STABILITY_WARN_THRESHOLD,
    }
    assert "router_down_confirmed" in meta_resp.data["event_badges"]
    assert meta_resp.data["event_labels"]["upstream_down"] == "外部回線不通"
    assert "ping_cycle" not in meta_resp.data["important_events"]
    assert "ping_cycle" in meta_resp.data["notable_events"]
    assert isinstance(meta_resp.data["timezone"], str) and meta_resp.data["timezone"]
    assert meta_resp.etag.startswith('W/"')

    # summary + cache hit + real-time liveness recomputation + stats.py 安定性評価整合
    sum_resp = svc.get_summary(raw_date=past_date, now=now)
    assert sum_resp.data["date"] == past_date
    assert sum_resp.data["ping"] == {"total_cycles": 1, "router_false": 0, "external_false": 1}
    assert sum_resp.data["reboot"]["today"] == 5
    assert sum_resp.data["monitor"]["alive"] is True
    assert sum_resp.data["stability_level"] == "bad"
    assert sum_resp.data["stability_label"] == "不安定"
    assert sum_resp.data["stability"]["success_rate"] == 0.0

    # 監視記録 0 件の日付は ("none", "監視記録なし")
    empty_resp = svc.get_summary(raw_date="2026-06-01", now=now)
    assert empty_resp.data["stability_level"] == "none"
    assert empty_resp.data["stability_label"] == "監視記録なし"
    assert empty_resp.data["stability"]["success_rate"] is None

    # 正常 100% かつ再起動 0 回の今日 -> ("good", "安定")
    today_resp = svc.get_summary(now=now)
    assert today_resp.data["stability_level"] == "good"
    assert today_resp.data["stability_label"] == "安定"
    assert today_resp.data["stability"]["success_rate"] == 100.0

    # 10 分経過した時刻を渡すと、キャッシュヒットしつつ monitor.alive が False に再計算される
    later = now + timedelta(minutes=10)
    sum_later = svc.get_summary(raw_date=past_date, now=later)
    assert sum_later.data["monitor"]["alive"] is False
    assert sum_later.data["monitor"]["age_seconds"] >= 600
    assert sum_later.etag != sum_resp.etag

    with pytest.raises(ServiceValidationError, match="invalid date"):
        svc.get_summary(raw_date="2026-02-30")

    # events + filters + validation
    ev_resp = svc.get_events(raw_limit=10, raw_mode="important", q_filter="isp_drop")
    assert [e["event"] for e in ev_resp.data] == ["upstream_down"]
    assert ev_resp.extra_headers["X-Events-Truncated"] == "false"

    with pytest.raises(ServiceValidationError, match="invalid mode"):
        svc.get_events(raw_mode="nope")
    with pytest.raises(ServiceValidationError, match="limit must be positive"):
        svc.get_events(raw_limit=0)
    with pytest.raises(ServiceValidationError, match="filter query too long"):
        svc.get_events(q_filter="x" * 201)

    # reboots + validation
    rb_resp = svc.get_reboots(raw_limit=2)
    assert [r["attempt"] for r in rb_resp.data] == [5, 4]
    with pytest.raises(ServiceValidationError, match="invalid limit"):
        svc.get_reboots(raw_limit="nan")

    # LRU 上限サイズ維持確認
    assert len(svc.cache) <= 4
    svc.clear_cache()
    assert len(svc.cache) == 0


def test_static_assets_api_meta_and_path_traversal(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path, interval_seconds=25)
    Path(cfg.logging.events_path).write_text("", encoding="utf-8")
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    server, port, thread = _start_server(cfg)
    try:
        # /static/styles.css
        status, headers, raw_css = _http_get(port, "/static/styles.css", headers={"Accept-Encoding": "gzip"})
        assert status == 200
        assert headers.get("Content-Type") == "text/css; charset=utf-8"
        assert headers.get("Content-Encoding") == "gzip"
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"
        assert "script-src 'self'" in headers.get("Content-Security-Policy", "")
        assert "'unsafe-inline'" not in headers.get("Content-Security-Policy", "")
        css_text = gzip.decompress(raw_css).decode("utf-8")
        assert ".monitor-pill" in css_text

        css_etag = headers.get("ETag")
        assert css_etag
        status304, _, body304 = _http_get(port, "/static/styles.css", headers={"If-None-Match": css_etag})
        assert status304 == 304
        assert body304 == b""

        # /static/app.js
        status, headers, raw_js = _http_get(port, "/static/app.js", headers={"Accept-Encoding": "gzip"})
        assert status == 200
        assert headers.get("Content-Type") == "application/javascript; charset=utf-8"
        assert headers.get("Content-Encoding") == "gzip"
        js_text = gzip.decompress(raw_js).decode("utf-8")
        assert "dashboard-meta" in js_text
        assert "/api/meta" in js_text

        # /api/meta
        status, headers, raw_meta = _http_get(port, "/api/meta", headers={"Accept-Encoding": "gzip"})
        assert status == 200
        assert headers.get("Content-Type") == "application/json; charset=utf-8"
        assert headers.get("Cache-Control") == "no-store"
        assert headers.get("Content-Encoding") == "gzip"
        meta = json.loads(gzip.decompress(raw_meta).decode("utf-8"))
        assert meta["refresh_interval_seconds"] == 25
        assert "event_badges" in meta
        assert "event_labels" in meta
        assert "important_events" in meta
        assert "notable_events" in meta
        assert "timezone" in meta

        meta_etag = headers.get("ETag")
        status304, _, body304 = _http_get(port, "/api/meta", headers={"If-None-Match": meta_etag})
        assert status304 == 304
        assert body304 == b""

        # パストラバーサル攻撃はすべて 404 で確実に拒否
        for traversal_path in (
            "/static/../config.yaml",
            "/static/%2e%2e/config.yaml",
            "/static/..%2fdashboard.py",
            "/static/../../etc/passwd",
            "/static/index.html",
            "/static/nonexistent.js",
        ):
            status, headers, body = _http_get(port, traversal_path)
            assert status == 404, f"Expected 404 for {traversal_path!r}"
            assert headers.get("X-Content-Type-Options") == "nosniff"
            assert json.loads(body.decode("utf-8")) == {"error": "not found"}
    finally:
        _stop_server(server, thread)

    # 認証有効時は /static/* と /api/meta も 401 で保護される
    server_auth, port_auth, thread_auth = _start_server(cfg, auth_token="static-secret")
    try:
        for protected_path in ("/static/styles.css", "/static/app.js", "/api/meta"):
            status, _, _ = _http_get(port_auth, protected_path)
            assert status == 401
            status_ok, _, _ = _http_get(
                port_auth,
                protected_path,
                headers={"Authorization": "Bearer static-secret"},
            )
            assert status_ok == 200
    finally:
        _stop_server(server_auth, thread_auth)


def test_host_header_validation_and_dns_rebinding_protection(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text("", encoding="utf-8")
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    server, port, thread = _start_server(cfg)
    try:
        for allowed_host in (
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
            "testserver",
            "LOCALHOST",
        ):
            status, headers, _ = _http_get(port, "/api/summary", headers={"Host": allowed_host})
            assert status == 200, f"Host {allowed_host!r} should be allowed"
            assert headers.get("X-Content-Type-Options") == "nosniff"

        for blocked_host in (
            "evil.example.com",
            "evil.example.com:8088",
            "127.0.0.1.evil.com:8088",
            "192.168.1.50:8088",
            "localhost:notaport",
            "localhost@evil.com",
        ):
            status, headers, body = _http_get(port, "/api/summary", headers={"Host": blocked_host})
            assert status == 403, f"Host {blocked_host!r} should be rejected"
            assert json.loads(body.decode("utf-8"))["error"] == "forbidden host"
            assert headers.get("X-Frame-Options") == "DENY"
    finally:
        _stop_server(server, thread)

    # 非ループバック (0.0.0.0) の許可リスト挙動（攻撃者ドメインを拒否・LAN IP は許可）
    allowed_wildcard, allow_priv = dashboard.build_allowed_hosts("0.0.0.0")
    assert dashboard.is_host_allowed("192.168.1.10:8088", allowed_wildcard, allow_priv) is True
    assert dashboard.is_host_allowed("evil.attacker.test:8088", allowed_wildcard, allow_priv) is False

    # 明示許可リスト指定時はそのドメインを許可し他を拒否
    allowed_explicit, allow_priv_explicit = dashboard.build_allowed_hosts("0.0.0.0", ["dash.home.lan"])
    assert dashboard.is_host_allowed("dash.home.lan:8088", allowed_explicit, allow_priv_explicit) is True
    assert dashboard.is_host_allowed("other.home.lan:8088", allowed_explicit, allow_priv_explicit) is False


def test_non_loopback_auth_policy_and_cli_rejection(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)

    # 非ループバックで認証未設定はエラー
    with pytest.raises(ValueError, match="認証設定が必要"):
        dashboard.create_server("0.0.0.0", 0, cfg)

    with pytest.raises(ValueError, match="認証設定が必要"):
        dashboard.create_server("192.168.1.10", 0, cfg)

    # --allow-insecure-no-auth 指定時のみ無認証で生成可能
    srv = dashboard.create_server("0.0.0.0", 0, cfg, allow_insecure_no_auth=True)
    srv.server_close()

    # 不正な BASIC AUTH 形式は拒否
    with pytest.raises(ValueError, match="user:pass"):
        dashboard.resolve_auth_config("127.0.0.1", basic_auth="no_colon")
    with pytest.raises(ValueError, match="user:pass"):
        dashboard.resolve_auth_config("127.0.0.1", basic_auth="user:")

    # 設定ファイル不在 -> main() が 1 を返し stderr に出力
    rc_missing = dashboard.main(["--config", str(tmp_path / "does-not-exist.yaml")])
    assert rc_missing == 1
    assert "設定読み込みエラー" in capsys.readouterr().err

    # main() で非ループバック＋認証なし -> 終了コード 1 を返す（require_secrets=False で .env 不要も検証）
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
ping_targets:
  router_lan_ip: "192.168.0.1"
  external: ["1.1.1.1"]
thresholds:
  fail_threshold: 6
  cooldown_seconds: 90
  reboot_lock_seconds: 300
  max_retry: 3
  verify_success_required: 3
interval_seconds: 30
power_cycle:
  off_duration_seconds: 30
home_assistant:
  base_url: "http://localhost:8123"
  entity_id: "switch.router"
  request_timeout_seconds: 10
  retries: 1
  retry_interval_seconds: 1
notify:
  discord_enabled: false
  misskey_enabled: false
logging:
  events_path: "{tmp_path / 'events.jsonl'}"
  reboots_path: "{tmp_path / 'reboots.jsonl'}"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("HA_TOKEN", raising=False)
    rc = dashboard.main(["--host", "0.0.0.0", "--port", "0", "--config", str(cfg_file)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "認証設定が必要" in captured.err


def test_basic_and_bearer_auth_and_security_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_BASIC_AUTH", "admin:s3cr3t!1")
    monkeypatch.setenv("DASHBOARD_AUTH_TOKEN", "my-secret-token")

    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text("", encoding="utf-8")
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    server, port, thread = _start_server(cfg)
    try:
        # 認証なし -> 401 + WWW-Authenticate + セキュリティヘッダ
        status, headers, body = _http_get(port, "/api/summary")
        assert status == 401
        assert headers.get("WWW-Authenticate") == 'Basic realm="Router Monitor"'
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"
        assert headers.get("Referrer-Policy") == "no-referrer"
        assert "default-src 'self'" in headers.get("Content-Security-Policy", "")
        assert "'unsafe-inline'" not in headers.get("Content-Security-Policy", "")
        assert headers.get("Cache-Control") == "no-store"
        assert json.loads(body.decode("utf-8"))["error"] == "unauthorized"

        # 誤った Basic -> 401
        bad_basic = base64.b64encode(b"admin:wrong").decode("ascii")
        status, _, _ = _http_get(port, "/api/summary", headers={"Authorization": f"Basic {bad_basic}"})
        assert status == 401

        # 不正な Base64 -> 401 (500 にならないこと)
        status, _, _ = _http_get(port, "/api/summary", headers={"Authorization": "Basic !!!invalid!!!"})
        assert status == 401

        # 誤った Bearer -> 401
        status, _, _ = _http_get(port, "/api/summary", headers={"Authorization": "Bearer wrong"})
        assert status == 401

        # 正しい Basic -> 200
        good_basic = base64.b64encode(b"admin:s3cr3t!1").decode("ascii")
        status, headers, _ = _http_get(port, "/api/summary", headers={"Authorization": f"Basic {good_basic}"})
        assert status == 200
        assert headers.get("Cache-Control") == "no-store"

        # 正しい Bearer -> 200 (HTML にも厳格なセキュリティヘッダ付与)
        status, headers, _ = _http_get(port, "/", headers={"Authorization": "Bearer my-secret-token"})
        assert status == 200
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"
        assert headers.get("Referrer-Policy") == "no-referrer"
        assert "script-src 'self'" in headers.get("Content-Security-Policy", "")
        assert "style-src 'self'" in headers.get("Content-Security-Policy", "")
        assert "'unsafe-inline'" not in headers.get("Content-Security-Policy", "")
    finally:
        _stop_server(server, thread)


def test_etag_304_gzip_and_mtime_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)
    events_path = Path(cfg.logging.events_path)
    reboots_path = Path(cfg.logging.reboots_path)
    events_path.write_text(
        json.dumps({"timestamp": "2026-06-20T00:00:00+09:00", "event": "upstream_down"}) + "\n",
        encoding="utf-8",
    )
    reboots_path.write_text(
        json.dumps({"timestamp": "2026-06-20T00:05:00+09:00", "event": "reboot", "attempt": 1}) + "\n",
        encoding="utf-8",
    )

    orig_load_state = dashboard_service.load_state_events_reverse
    state_calls = {"count": 0}

    def _counting_load_state(*args, **kwargs):
        state_calls["count"] += 1
        return orig_load_state(*args, **kwargs)

    monkeypatch.setattr(dashboard_service, "load_state_events_reverse", _counting_load_state)

    orig_ping_stats = dashboard_service.get_daily_ping_stats
    ping_calls = {"count": 0}

    def _counting_ping_stats(*args, **kwargs):
        ping_calls["count"] += 1
        return orig_ping_stats(*args, **kwargs)

    monkeypatch.setattr(dashboard_service, "get_daily_ping_stats", _counting_ping_stats)

    server, port, thread = _start_server(cfg)
    try:
        # 1) gzip + ETag (/api/events)
        status, headers, raw_body = _http_get(
            port, "/api/events?mode=important", headers={"Accept-Encoding": "gzip"}
        )
        assert status == 200
        assert headers.get("Content-Encoding") == "gzip"
        assert headers.get("Vary") == "Accept-Encoding"
        etag = headers.get("ETag")
        assert etag
        data = json.loads(gzip.decompress(raw_body).decode("utf-8"))
        assert len(data) == 1
        assert state_calls["count"] == 1

        # 2) キャッシュヒット確認（2回目でも再パースしない）
        status, headers2, _ = _http_get(port, "/api/events?mode=important")
        assert status == 200
        assert headers2.get("ETag") == etag
        assert state_calls["count"] == 1

        # 3) If-None-Match 一致 -> 304 Not Modified (ボディ空・Content-Length: 0)
        status, headers3, body3 = _http_get(
            port, "/api/events?mode=important", headers={"If-None-Match": etag}
        )
        assert status == 304
        assert body3 == b""
        assert headers3.get("Content-Length") == "0"
        assert state_calls["count"] == 1

        # 4) ログ追記後はキャッシュ失効・ETag 更新 -> 200
        with open(events_path, "a", encoding="utf-8") as f:
            f.write(
                json.dumps({"timestamp": "2026-06-20T00:10:00+09:00", "event": "upstream_recovered"}) + "\n"
            )
        status, headers4, body4 = _http_get(
            port, "/api/events?mode=important", headers={"If-None-Match": etag}
        )
        assert status == 200
        assert headers4.get("ETag") != etag
        assert len(json.loads(body4.decode("utf-8"))) == 2
        assert state_calls["count"] == 2

        # 5) /api/summary のキャッシュヒット & 304
        status, s_headers, _ = _http_get(port, "/api/summary")
        assert status == 200
        s_etag = s_headers.get("ETag")
        assert s_etag
        assert ping_calls["count"] == 1

        status, _, s_body = _http_get(port, "/api/summary", headers={"If-None-Match": s_etag})
        assert status == 304
        assert s_body == b""
        assert ping_calls["count"] == 1
    finally:
        _stop_server(server, thread)


def test_summary_date_query_and_monitor_status(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path, interval_seconds=30)
    now = datetime.now().astimezone()
    recent_ts = (now - timedelta(seconds=5)).isoformat()
    past_date = "2026-06-18"
    events = [
        {
            "timestamp": f"{past_date}T10:00:00+09:00",
            "event": "ping_cycle",
            "router_ok": True,
            "external_ok": False,
        },
        {
            "timestamp": f"{past_date}T10:00:30+09:00",
            "event": "ping_cycle",
            "router_ok": False,
            "external_ok": False,
        },
        {
            "timestamp": recent_ts,
            "event": "ping_cycle",
            "router_ok": True,
            "external_ok": True,
            "router_state": "UP",
            "upstream_state": "UP",
            "router_ping_ms": 1.4,
            "external_ping_ms": 9.8,
        },
    ]
    Path(cfg.logging.events_path).write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    Path(cfg.logging.reboots_path).write_text(
        json.dumps({"timestamp": f"{past_date}T11:00:00+09:00", "event": "reboot", "attempt": 1}) + "\n",
        encoding="utf-8",
    )

    server, port, thread = _start_server(cfg)
    try:
        status, _, body = _http_get(port, f"/api/summary?date={past_date}")
        assert status == 200
        summary = json.loads(body.decode("utf-8"))
        assert summary["date"] == past_date
        assert summary["ping"] == {"total_cycles": 2, "router_false": 1, "external_false": 2}
        assert summary["ping_today"] == summary["ping"]
        assert summary["reboot"]["today"] == 1
        assert summary["reboot"]["total"] == 1
        assert summary["interval_seconds"] == 30

        mon = summary["monitor"]
        assert mon["alive"] is True
        assert mon["last_ping_at"] == recent_ts
        assert mon["router_state"] == "UP"
        assert mon["upstream_state"] == "UP"
        assert mon["router_rtt_ms"] == 1.4
        assert mon["external_rtt_ms"] == 9.8
        assert mon["router_ok"] is True
        assert mon["external_ok"] is True
        assert isinstance(mon["age_seconds"], (int, float))

        # 不正日付 -> 400 JSON
        for bad_date in ("2026-99-99", "2026-6-1", "not-a-date"):
            status, _, err_body = _http_get(port, f"/api/summary?date={bad_date}")
            assert status == 400
            assert "error" in json.loads(err_body.decode("utf-8"))
    finally:
        _stop_server(server, thread)


def test_events_state_file_filters_and_truncated_header(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)
    # events.jsonl には ping_cycle のみ、state_events.jsonl に重要イベントを置く
    ping_lines = [
        json.dumps({"timestamp": "2026-06-20T01:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True, "seq": i})
        for i in range(15)
    ]
    Path(cfg.logging.events_path).write_text("\n".join(ping_lines) + "\n", encoding="utf-8")

    state_events = [
        {"timestamp": "2026-06-20T00:00:00+09:00", "event": "upstream_down", "detail": "wan_timeout"},
        {"timestamp": "2026-06-20T00:05:00+09:00", "event": "router_down_confirmed", "fail_count": 6},
        {"timestamp": "2026-06-20T00:10:00+09:00", "event": "upstream_recovered", "detail": "ok"},
    ]
    Path(cfg.logging.state_events_path).write_text(
        "\n".join(json.dumps(e) for e in state_events) + "\n", encoding="utf-8"
    )
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    server, port, thread = _start_server(cfg)
    try:
        # state_events.jsonl から高速に読み出される
        status, headers, body = _http_get(port, "/api/events?mode=important")
        assert status == 200
        assert headers.get("X-Events-Truncated") == "false"
        evs = json.loads(body.decode("utf-8"))
        assert [e["event"] for e in evs] == ["upstream_recovered", "router_down_confirmed", "upstream_down"]

        # event 完全一致フィルタ
        status, _, body = _http_get(port, "/api/events?mode=important&event=upstream_down")
        assert status == 200
        evs = json.loads(body.decode("utf-8"))
        assert [e["event"] for e in evs] == ["upstream_down"]

        # q 部分一致検索（日本語ラベル・フィールド値）
        status, _, body = _http_get(
            port,
            "/api/events?mode=important&q=" + urllib.request.quote("ルーター無応答確定"),
        )
        assert status == 200
        assert [e["event"] for e in json.loads(body.decode("utf-8"))] == ["router_down_confirmed"]

        status, _, body = _http_get(port, "/api/events?mode=important&q=wan_timeout")
        assert status == 200
        assert [e["event"] for e in json.loads(body.decode("utf-8"))] == ["upstream_down"]

        # 走査打ち切り時に X-Events-Truncated: true が返る
        monkeypatch.setattr(dashboard_service, "MAX_EVENTS_SCAN", 5)
        server.cache.clear()
        status, headers, body = _http_get(port, "/api/events?mode=notable&limit=50")
        assert status == 200
        assert headers.get("X-Events-Truncated") == "true"
        assert headers.get("X-Events-Max-Scan") == "5"
    finally:
        _stop_server(server, thread)


def test_reboots_limit_validation_and_default(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text("", encoding="utf-8")
    reboot_lines = [
        json.dumps({"timestamp": "2026-06-20T00:00:00+09:00", "event": "reboot", "attempt": i})
        for i in range(215)
    ]
    Path(cfg.logging.reboots_path).write_text("\n".join(reboot_lines) + "\n", encoding="utf-8")

    server, port, thread = _start_server(cfg)
    try:
        # 既定 limit=200
        status, _, body = _http_get(port, "/api/reboots")
        assert status == 200
        reboots = json.loads(body.decode("utf-8"))
        assert len(reboots) == 200
        assert reboots[0]["attempt"] == 214

        # limit=5
        status, _, body = _http_get(port, "/api/reboots?limit=5")
        assert status == 200
        reboots5 = json.loads(body.decode("utf-8"))
        assert len(reboots5) == 5

        # 不正 limit -> 400
        for bad in ("abc", "0", "-5"):
            status, _, err_body = _http_get(port, f"/api/reboots?limit={bad}")
            assert status == 400
            assert "error" in json.loads(err_body.decode("utf-8"))
    finally:
        _stop_server(server, thread)


def test_safe_json_escaping():
    escaped = dashboard.safe_json_for_html({"msg": "</script><img src=x&y=1>"})
    assert "</script>" not in escaped
    assert "<" not in escaped
    assert ">" not in escaped
    assert "&" not in escaped
    assert "\\u003c/script\\u003e" in escaped
    assert "\\u0026" in escaped
    assert json.loads(escaped) == {"msg": "</script><img src=x&y=1>"}


def test_unhandled_exception_returns_json_500_and_concurrency_503(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text("", encoding="utf-8")
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    server, port, thread = _start_server(cfg, max_concurrent=1)
    try:
        # 例外発生時は JSON 500 + セキュリティヘッダ
        def _boom(*args, **kwargs):
            raise RuntimeError("simulated crash")

        monkeypatch.setattr(dashboard_service, "get_reboot_stats", _boom)
        status, headers, body = _http_get(port, "/api/summary")
        assert status == 500
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("Cache-Control") == "no-store"
        assert json.loads(body.decode("utf-8")) == {"error": "internal server error"}

        # 同時接続上限超過時は 503 Service Unavailable
        assert server._concurrency_sem.acquire(timeout=2.0) is True
        try:
            status, headers, body = _http_get(port, "/api/reboots")
            assert status == 503
            assert headers.get("Retry-After") == "1"
            assert headers.get("Connection") == "close"
            assert "Keep-Alive" not in headers
            assert headers.get("X-Content-Type-Options") == "nosniff"
            assert "error" in json.loads(body.decode("utf-8"))
        finally:
            server._concurrency_sem.release()
    finally:
        _stop_server(server, thread)


def test_keep_alive_header_on_http11_and_suppressed_on_close(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text("", encoding="utf-8")
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    server, port, thread = _start_server(cfg)
    try:
        # 通常の HTTP/1.1 Keep-Alive (200 & 304) には Keep-Alive: timeout=10 が付与される
        status, headers, _ = _http_get(port, "/api/summary")
        assert status == 200
        assert headers.get("Keep-Alive") == f"timeout={int(dashboard.DashboardHandler.timeout)}"

        etag = headers.get("ETag")
        assert etag
        status304, headers304, body304 = _http_get(
            port, "/api/summary", headers={"If-None-Match": etag}
        )
        assert status304 == 304
        assert body304 == b""
        assert headers304.get("Keep-Alive") == f"timeout={int(dashboard.DashboardHandler.timeout)}"

        # クライアントが Connection: close を指定した場合は Keep-Alive を付けない
        status_close, headers_close, _ = _http_get(
            port, "/api/summary", headers={"Connection": "close"}
        )
        assert status_close == 200
        assert "Keep-Alive" not in headers_close
    finally:
        _stop_server(server, thread)


def test_keep_alive_idle_timeout_logged_at_debug_not_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)

    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text("", encoding="utf-8")
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    class _ShortTimeoutHandler(dashboard.DashboardHandler):
        timeout = 0.2

    server = dashboard.DashboardServer(("127.0.0.1", 0), _ShortTimeoutHandler, cfg)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1) 正常 HTTP/1.1 リクエスト後の Keep-Alive アイドルタイムアウト -> DEBUG のみ (WARNING なし)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="router_monitor.dashboard"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/api/summary")
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 200
                # サーバー側がアイドルタイムアウトで接続を閉じるまで待機
                assert conn.sock is not None
                conn.sock.settimeout(3.0)
                assert conn.sock.recv(1) == b""
            finally:
                conn.close()

        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        debug_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert not warning_msgs, f"Unexpected WARNING on idle Keep-Alive timeout: {warning_msgs}"
        assert any("Request timed out" in m for m in debug_msgs)

        # 2) 初回接続で 1 バイトも送らずタイムアウト -> 引き続き WARNING が出力される
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="router_monitor.dashboard"):
            with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
                sock.settimeout(3.0)
                assert sock.recv(1) == b""

        warning_msgs_initial = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("Request timed out" in m for m in warning_msgs_initial)

        # 3) 再利用 Keep-Alive 接続でリクエスト行送信後にヘッダ途中で停止 -> WARNING が出力される
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger="router_monitor.dashboard"):
            with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
                sock.settimeout(3.0)
                sock.sendall(
                    f"GET /api/summary HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode("ascii")
                )
                # 1 回目のレスポンスを受信（HTTP/1.1 200）
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = sock.recv(4096)
                    assert chunk
                    buf += chunk
                # 2 回目のリクエスト行だけ送ってヘッダ終端を送らずタイムアウトさせる
                sock.sendall(b"GET /api/summary HTTP/1.1\r\n")
                while sock.recv(4096):
                    pass

        warning_msgs_slow_hdr = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("Request timed out" in m for m in warning_msgs_slow_hdr)
    finally:
        _stop_server(server, thread)


def _populate_quality_db(db_path: Path, now_dt: datetime) -> None:
    from router_monitor.storage import SqliteStore

    now_ts = now_dt.timestamp()
    with SqliteStore(db_path) as store:
        store.record_cycle_batch(
            samples=[
                {
                    "ts": now_ts - 120,
                    "probe_type": "icmp_router",
                    "target": "192.168.0.1",
                    "ok": 1,
                    "latency_ms": 2.5,
                    "loss_pct": 0.0,
                },
                {
                    "ts": now_ts - 60,
                    "probe_type": "icmp_v4",
                    "target": "1.1.1.1",
                    "ok": 1,
                    "latency_ms": 150.0,  # >= 100ms -> warn slot
                    "loss_pct": 0.0,
                    "jitter_ms": 3.0,
                },
                {
                    "ts": now_ts - 60,
                    "probe_type": "dns_router",
                    "target": "192.168.0.1",
                    "ok": 0,
                    "error": "timeout",
                },
            ],
            reboots=[{"ts": now_ts - 90, "attempt": 1, "off_duration_seconds": 30, "reason": "router_down"}],
        )
        inc_id = store.open_incident("dns_router_fail", "192.168.0.1", "critical", started_at=now_ts - 300)
        store.open_incident("external_v4_quality", "1.1.1.1", "warn", started_at=now_ts - 60)
        store.resolve_incident(inc_id, resolved_at=now_ts - 200, summary="ok")
        store.record_wan_ip(4, "203.0.113.10", source="https://api.ipify.org", ts=now_ts - 500)
        store.record_wan_ip(4, "203.0.113.20", source="https://api.ipify.org", ts=now_ts - 100)
        store.compute_hourly_rollups()
        store.compute_daily_rollups()


def test_quality_endpoints_populated_etag_and_validation(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("ROUTER_MONITOR_DASHBOARD_ALLOW_NO_AUTH", "1")
    db_path = tmp_path / "monitor.db"
    now_dt = datetime.now().astimezone()
    _populate_quality_db(db_path, now_dt)

    cfg = make_config(tmp_path)
    cfg.storage.enabled = True
    cfg.storage.sqlite_path = str(db_path)

    server, port, thread = _start_server(cfg)
    try:
        # 1. /api/quality/overview + ETag 304
        st, hdrs, body = _http_get(port, "/api/quality/overview")
        assert st == 200
        ov = json.loads(body.decode("utf-8"))
        assert ov["enabled"] is True and ov["available"] is True
        assert ov["latest"]["icmp_router"]["latency_ms"] == 2.5
        assert ov["latest"]["icmp_v4"]["latency_ms"] == 150.0
        assert ov["latest"]["icmp_v6"] is None
        assert ov["wan_ip"]["v4"]["ip_address"] == "203.0.113.20"
        assert len(ov["open_incidents"]) == 1
        bars = ov["status_bars_24h"]
        assert bars["slot_minutes"] == 30 and bars["slots_count"] == 48
        assert any(s["status"] == "ok" for s in bars["series"]["icmp_router"])
        assert any(s["status"] == "warn" for s in bars["series"]["icmp_v4"])
        assert any(s["status"] == "down" for s in bars["series"]["dns_router"])

        st304, _, body304 = _http_get(
            port, "/api/quality/overview", headers={"If-None-Match": hdrs["ETag"]}
        )
        assert st304 == 304 and body304 == b""

        # 2. /api/quality/timeseries across ranges + ETag 304
        for rng in ("1h", "24h", "7d", "30d"):
            st_ts, hdrs_ts, b_ts = _http_get(port, f"/api/quality/timeseries?probe=icmp_v4&range={rng}")
            assert st_ts == 200
            ts_data = json.loads(b_ts.decode("utf-8"))
            assert ts_data["probe"] == "icmp_v4" and ts_data["range"] == rng
            assert len(ts_data["points"]) >= 1
            assert len(ts_data["reboots"]) == 1
            st_ts_304, _, b_ts_304 = _http_get(
                port,
                f"/api/quality/timeseries?probe=icmp_v4&range={rng}",
                headers={"If-None-Match": hdrs_ts["ETag"]},
            )
            assert st_ts_304 == 304 and b_ts_304 == b""

        # 3. /api/incidents and /api/wan-ip
        st_inc, _, b_inc = _http_get(port, "/api/incidents?limit=10")
        assert st_inc == 200 and len(json.loads(b_inc.decode("utf-8"))) == 2

        st_wan, _, b_wan = _http_get(port, "/api/wan-ip?limit=10")
        assert st_wan == 200
        wan_data = json.loads(b_wan.decode("utf-8"))
        assert wan_data["latest"]["v4"]["ip_address"] == "203.0.113.20"
        assert len(wan_data["history"]) == 2

        # 4. 400 validation errors
        for bad_path in (
            "/api/quality/timeseries?probe=bogus&range=24h",
            "/api/quality/timeseries?probe=icmp_v4&range=99d",
            "/api/incidents?limit=0",
            "/api/incidents?limit=abc",
            "/api/wan-ip?limit=-1",
        ):
            st_bad, _, _ = _http_get(port, bad_path)
            assert st_bad == 400
    finally:
        _stop_server(server, thread)

    # 5. Read-only directory (0555) + read-only DB (0444) compatibility
    if os.name == "posix" and os.geteuid() != 0:
        ro_dir = tmp_path / "ro_dir"
        ro_dir.mkdir()
        ro_db = ro_dir / "ro.db"
        _populate_quality_db(ro_db, now_dt)
        os.chmod(ro_db, 0o444)
        os.chmod(ro_dir, 0o555)
        try:
            cfg_ro = make_config(tmp_path)
            cfg_ro.storage.enabled = True
            cfg_ro.storage.sqlite_path = str(ro_db)
            srv_ro, port_ro, th_ro = _start_server(cfg_ro)
            try:
                st_ro, _, b_ro = _http_get(port_ro, "/api/quality/overview")
                assert st_ro == 200
                assert json.loads(b_ro.decode("utf-8"))["available"] is True
                st_ro_ts, _, _ = _http_get(port_ro, "/api/quality/timeseries?probe=icmp_v4&range=24h")
                assert st_ro_ts == 200
            finally:
                _stop_server(srv_ro, th_ro)
        finally:
            os.chmod(ro_dir, 0o755)


def test_quality_endpoints_missing_db_graceful_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("ROUTER_MONITOR_DASHBOARD_ALLOW_NO_AUTH", "1")
    cfg = make_config(tmp_path)
    cfg.storage.enabled = True
    cfg.storage.sqlite_path = str(tmp_path / "does_not_exist.db")

    server, port, thread = _start_server(cfg)
    try:
        st1, _, b1 = _http_get(port, "/api/quality/overview")
        assert st1 == 200
        d1 = json.loads(b1.decode("utf-8"))
        assert d1["enabled"] is True and d1["available"] is False
        assert d1["open_incidents"] == []

        st2, _, b2 = _http_get(port, "/api/quality/timeseries?probe=icmp_v4&range=1h")
        assert st2 == 200 and json.loads(b2.decode("utf-8"))["points"] == []

        st3, _, b3 = _http_get(port, "/api/incidents")
        assert st3 == 200 and json.loads(b3.decode("utf-8")) == []

        st4, _, b4 = _http_get(port, "/api/wan-ip")
        assert st4 == 200 and json.loads(b4.decode("utf-8")) == {"latest": {"v4": None, "v6": None}, "history": []}
    finally:
        _stop_server(server, thread)


def test_quality_timeseries_downsamples_large_datasets(tmp_path):
    from router_monitor.storage import SqliteStore

    db_path = tmp_path / "big.db"
    now_dt = datetime.now().astimezone()
    now_ts = now_dt.timestamp()
    with SqliteStore(db_path) as store:
        store.insert_probe_samples(
            [
                {
                    "ts": now_ts - 86000 + i * 60,
                    "probe_type": "icmp_v4",
                    "target": "1.1.1.1",
                    "ok": 1,
                    "latency_ms": 10.0 + (i % 5),
                    "loss_pct": 0.0,
                }
                for i in range(1000)
            ]
        )
    cfg = make_config(tmp_path)
    cfg.storage.enabled = True
    cfg.storage.sqlite_path = str(db_path)
    svc = DashboardService(cfg)
    resp = svc.get_quality_timeseries("icmp_v4", "24h", now=now_dt)
    assert 1 < len(resp.data["points"]) <= 300


def test_dashboard_static_and_html_auto_reload_and_oserror_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("ROUTER_MONITOR_DASHBOARD_ALLOW_NO_AUTH", "1")
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    html_p = web_dir / "index.html"
    css_p = web_dir / "styles.css"
    js_p = web_dir / "app.js"
    html_p.write_text("<html><body>v1 __DASHBOARD_META__</body></html>", encoding="utf-8")
    css_p.write_text("body { color: red; }", encoding="utf-8")
    js_p.write_text("console.log('v1');", encoding="utf-8")

    monkeypatch.setattr(dashboard, "TEMPLATE_PATH", html_p)
    monkeypatch.setitem(dashboard.STATIC_ASSETS, "/static/styles.css", (css_p, "text/css; charset=utf-8"))
    monkeypatch.setitem(dashboard.STATIC_ASSETS, "/static/app.js", (js_p, "application/javascript; charset=utf-8"))

    cfg = make_config(tmp_path)
    server, port, thread = _start_server(cfg)
    try:
        # 1. Initial CSS + 304
        st1, hdr1, b1 = _http_get(port, "/static/styles.css")
        assert st1 == 200 and b"color: red" in b1
        etag1 = hdr1["ETag"]
        st_304, _, _ = _http_get(port, "/static/styles.css", headers={"If-None-Match": etag1})
        assert st_304 == 304

        # 2. Update styles.css on disk (different size/mtime) -> old ETag gets 200, new ETag gets 304
        css_p.write_text("body { color: blue; background: #fff; }", encoding="utf-8")
        st2, hdr2, b2 = _http_get(port, "/static/styles.css", headers={"If-None-Match": etag1})
        assert st2 == 200 and b"color: blue" in b2
        etag2 = hdr2["ETag"]
        assert etag2 != etag1
        st2_304, _, _ = _http_get(port, "/static/styles.css", headers={"If-None-Match": etag2})
        assert st2_304 == 304

        # 3. Update app.js on disk
        js_p.write_text("console.log('v2-updated');", encoding="utf-8")
        st_js, _, b_js = _http_get(port, "/static/app.js")
        assert st_js == 200 and b"v2-updated" in b_js

        # 4. Update index.html on disk
        st_h1, hdr_h1, b_h1 = _http_get(port, "/")
        assert st_h1 == 200 and b"v1 " in b_h1
        html_p.write_text("<html><body>v2-html __DASHBOARD_META__</body></html>", encoding="utf-8")
        st_h2, hdr_h2, b_h2 = _http_get(port, "/", headers={"If-None-Match": hdr_h1["ETag"]})
        assert st_h2 == 200 and b"v2-html" in b_h2
        assert hdr_h2["ETag"] != hdr_h1["ETag"]

        # 5. Transient OSError during reload -> falls back safely to last valid cached copy
        def _raise_oserror(path):
            raise OSError("transient atomic rename")

        monkeypatch.setattr(server, "_stat_fingerprint", _raise_oserror)
        st_fb_css, _, b_fb_css = _http_get(port, "/static/styles.css")
        assert st_fb_css == 200 and b"color: blue" in b_fb_css
        st_fb_html, _, b_fb_html = _http_get(port, "/")
        assert st_fb_html == 200 and b"v2-html" in b_fb_html
    finally:
        _stop_server(server, thread)


def test_resolve_auth_config_rejects_placeholder_credentials():
    for bad_basic in (
        "admin:change-me-to-a-long-random-password",
        "admin:password",
        "user:CHANGE-ME",
    ):
        with pytest.raises(ValueError, match="テンプレート|ダミー"):
            dashboard.resolve_auth_config("127.0.0.1", basic_auth=bad_basic)

    for bad_token in ("your-secret", "change-me", "YOUR-SECRET-TOKEN"):
        with pytest.raises(ValueError, match="テンプレート|ダミー"):
            dashboard.resolve_auth_config("0.0.0.0", auth_token=bad_token)


def test_dashboard_head_request_and_503_broken_pipe_handling(tmp_path, monkeypatch):
    import http.client
    import sqlite3

    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)
    cfg = make_config(tmp_path)
    server, port, thread = _start_server(cfg)
    try:
        # 1. GET vs HEAD on / returns matching status and Content-Length with empty HEAD body
        st_get, hdr_get, body_get = _http_get(port, "/")
        assert st_get == 200
        assert len(body_get) > 0

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("HEAD", "/", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            head_body = resp.read()
            assert resp.status == 200
            assert head_body == b""
            assert int(resp.getheader("Content-Length") or "0") == len(body_get)
            etag = resp.getheader("ETag")
            assert etag == hdr_get["ETag"]

            # 2. HEAD with matching If-None-Match returns 304
            conn.request(
                "HEAD",
                "/",
                headers={"Host": f"127.0.0.1:{port}", "If-None-Match": etag or ""},
            )
            resp_304 = conn.getresponse()
            assert resp_304.status == 304
            assert resp_304.read() == b""
        finally:
            conn.close()

        # 3. SQLite OperationalError maps to 503 with Retry-After
        monkeypatch.setattr(
            server.service,
            "get_summary",
            lambda **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
        )
        st_db, hdr_db, body_db = _http_get(port, "/api/summary")
        assert st_db == 503
        assert hdr_db.get("Retry-After") == "2"
        assert b"database temporarily unavailable" in body_db
    finally:
        _stop_server(server, thread)

    # 4. BrokenPipeError during 503 concurrency-limit response does not escape handler
    handler = dashboard.DashboardHandler.__new__(dashboard.DashboardHandler)
    handler.server = dashboard.DashboardServer(
        ("127.0.0.1", 0),
        dashboard.DashboardHandler,
        cfg,
        max_concurrent=1,
    )
    try:
        handler.server._concurrency_sem.acquire(blocking=False)
        handler.path = "/"
        handler._send_json = lambda *a, **kw: (_ for _ in ()).throw(BrokenPipeError("gone"))  # type: ignore[method-assign]
        handler.do_GET()  # must not raise
    finally:
        handler.server.server_close()


def test_dashboard_server_connection_limit_rejects_before_spawning_thread(tmp_path):
    from unittest.mock import MagicMock, patch

    cfg = make_config(tmp_path)
    srv = dashboard.DashboardServer(
        ("127.0.0.1", 0),
        dashboard.DashboardHandler,
        cfg,
        max_concurrent=1,
        max_connections=1,
    )
    try:
        # Exhaust connection slot to simulate Slowloris / idle keep-alive saturation
        assert srv._connection_sem.acquire(blocking=False) is True
        fake_req = MagicMock()
        with (
            patch.object(srv, "shutdown_request") as mock_shutdown,
            patch("socketserver.ThreadingMixIn.process_request") as mock_spawn,
        ):
            srv.process_request(fake_req, ("127.0.0.1", 54321))
            mock_shutdown.assert_called_once_with(fake_req)
            mock_spawn.assert_not_called()
        srv._connection_sem.release()
    finally:
        srv.server_close()


def test_resolve_auth_config_require_auth_enforces_on_loopback(monkeypatch):
    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_REQUIRE_AUTH", raising=False)

    with pytest.raises(ValueError, match="認証必須モード"):
        dashboard.resolve_auth_config("127.0.0.1", require_auth=True, allow_insecure_no_auth=True)

    monkeypatch.setenv("DASHBOARD_REQUIRE_AUTH", "1")
    with pytest.raises(ValueError, match="認証必須モード"):
        dashboard.resolve_auth_config("127.0.0.1")

    basic, token = dashboard.resolve_auth_config(
        "127.0.0.1", basic_auth="admin:Str0ng-R4nd0m-Pass!", require_auth=True
    )
    assert basic == "admin:Str0ng-R4nd0m-Pass!"
    assert token is None


def test_dashboard_rejects_get_and_head_with_request_body_headers(tmp_path, monkeypatch):
    import http.client

    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_REQUIRE_AUTH", raising=False)
    cfg = make_config(tmp_path)
    server, port, thread = _start_server(cfg)
    try:
        conn1 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn1.request(
                "GET",
                "/",
                body=b"hello",
                headers={"Host": f"127.0.0.1:{port}", "Content-Length": "5"},
            )
            r1 = conn1.getresponse()
            assert r1.status == 400
            assert (r1.getheader("Connection") or "").lower() == "close"
            r1.read()
        finally:
            conn1.close()

        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn2.request(
                "HEAD",
                "/",
                headers={"Host": f"127.0.0.1:{port}", "Transfer-Encoding": "chunked"},
            )
            r2 = conn2.getresponse()
            assert r2.status == 400
            assert (r2.getheader("Connection") or "").lower() == "close"
            r2.read()
        finally:
            conn2.close()
    finally:
        _stop_server(server, thread)


def test_dashboard_auth_min_length_bearer_header_close_and_rate_limit(tmp_path, monkeypatch):
    import http.client

    monkeypatch.delenv("DASHBOARD_BASIC_AUTH", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DASHBOARD_REQUIRE_AUTH", raising=False)

    with pytest.raises(ValueError, match="8 文字以上"):
        dashboard.resolve_auth_config("127.0.0.1", basic_auth="admin:short")
    with pytest.raises(ValueError, match="8 文字以上"):
        dashboard.resolve_auth_config("127.0.0.1", auth_token="short")

    cfg = make_config(tmp_path)
    server, port, thread = _start_server(cfg, auth_token="bearer-only-strong-token")
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/api/summary", headers={"Host": f"127.0.0.1:{port}"})
            r = conn.getresponse()
            assert r.status == 401
            assert r.getheader("WWW-Authenticate") == 'Bearer realm="Router Monitor"'
            assert (r.getheader("Connection") or "").lower() == "close"
            r.read()
        finally:
            conn.close()

        # 誤資格情報を上限まで送信すると誤資格情報に対して 429 になる一方、
        # 正規資格情報は常に 200 で通過し、失敗カウントもリセットされず、ヘッダなしは 401 を返すこと
        for _ in range(dashboard.AUTH_FAILURE_MAX_ATTEMPTS - 1):
            server.record_auth_failure("127.0.0.1")
        # 正規認証は通過し、かつ失敗履歴を消去しない
        status_ok, _, _ = _http_get(
            port,
            "/api/summary",
            headers={"Authorization": "Bearer bearer-only-strong-token"},
        )
        assert status_ok == 200
        # 20 回目の誤認証で 429
        status429, headers429, _ = _http_get(
            port,
            "/api/summary",
            headers={"Authorization": "Bearer wrong-token-value"},
        )
        assert status429 == 429
        assert headers429.get("Retry-After") is not None
        # 429 状態でも正規ユーザーは締め出されない
        status_ok2, _, _ = _http_get(
            port,
            "/api/summary",
            headers={"Authorization": "Bearer bearer-only-strong-token"},
        )
        assert status_ok2 == 200
        # 初回ブラウザアクセス（ヘッダなし）は 401 + WWW-Authenticate
        status_no_hdr, headers_no_hdr, _ = _http_get(port, "/api/summary")
        assert status_no_hdr == 401
        assert headers_no_hdr.get("WWW-Authenticate") == 'Bearer realm="Router Monitor"'
    finally:
        _stop_server(server, thread)


def test_quality_overview_and_1h_timeseries_aggregate_multi_targets(tmp_path):
    """複数ターゲット時、片方正常なら latest['icmp_v4']['ok'] が真となり、
    1h グラフが同一時刻の重複点を出さず max_points 以内に収まること。"""
    from datetime import datetime, timezone

    from router_monitor.storage.sqlite_store import SqliteStore

    cfg = make_config(tmp_path)
    db_path = tmp_path / "monitor.db"
    cfg.storage.enabled = True
    cfg.storage.sqlite_path = str(db_path)

    now_dt = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    with SqliteStore(db_path) as st:
        rows = []
        for i in range(180):
            t = now_ts - (180 - i) * 15
            rows.append({"ts": t, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True, "latency_ms": 4.0, "loss_pct": 0.0})
            rows.append({"ts": t, "probe_type": "icmp_v4", "target": "8.8.8.8", "ok": False, "latency_ms": None, "loss_pct": 100.0})
        st.insert_probe_samples(rows)

    svc = dashboard.DashboardService(cfg)
    ov = svc.get_quality_overview(now=now_dt).data
    assert ov["latest"]["icmp_v4"]["ok"] == 1
    assert ov["latest"]["icmp_v4"]["latency_ms"] == 4.0

    ts_1h = svc.get_quality_timeseries("icmp_v4", "1h", now=now_dt).data
    assert len(ts_1h["points"]) <= dashboard.DashboardService._downsample_points.__defaults__[0]
    ts_vals = [int(p["ts"]) for p in ts_1h["points"]]
    assert len(ts_vals) == len(set(ts_vals))


def test_quality_timeseries_aggregates_multi_target_and_fills_missing_rollup_span(tmp_path):
    """複数ターゲットのロールアップが集約され、ロールアップ不足区間が raw samples で補完されること。"""
    from datetime import datetime, timezone

    from router_monitor.storage.sqlite_store import SqliteStore

    cfg = make_config(tmp_path)
    db_path = tmp_path / "monitor.db"
    cfg.storage.enabled = True
    cfg.storage.sqlite_path = str(db_path)

    now_dt = datetime(2026, 6, 10, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    store = SqliteStore(db_path)
    try:
        samples = []
        # 過去 6 日分の raw samples（2ターゲット）を投入
        for day_offset in range(6):
            base = now_ts - day_offset * 86400 - 3600
            samples.append({"ts": base, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True, "latency_ms": 10.0, "loss_pct": 0.0})
            samples.append({"ts": base, "probe_type": "icmp_v4", "target": "8.8.8.8", "ok": True, "latency_ms": 30.0, "loss_pct": 0.0})
        store.insert_probe_samples(samples)
        # 直近 24 時間分だけ hourly_rollups を計算（古い 5 日分はロールアップなし）
        store.compute_hourly_rollups(now_ts - 86400)
        store.compute_daily_rollups((now_dt.replace(day=9)).strftime("%Y-%m-%d"))
    finally:
        store.close()

    svc = dashboard.DashboardService(cfg)
    resp7 = svc.get_quality_timeseries("icmp_v4", "7d", now=now_dt).data
    # 直近 1 日分だけでなく 6 日分のデータ範囲が返ること
    assert len(resp7["points"]) >= 6
    span_days = (resp7["points"][-1]["ts"] - resp7["points"][0]["ts"]) / 86400.0
    assert span_days >= 4.5

    resp30 = svc.get_quality_timeseries("icmp_v4", "30d", now=now_dt).data
    # 同じ日付に対して 2 ターゲット分の重複点が出ないこと（平均 20.0ms に集約）
    day_ts_list = [p["ts"] for p in resp30["points"]]
    assert len(day_ts_list) == len(set(day_ts_list))


def test_dashboard_service_does_not_cache_transient_db_open_failure(tmp_path):
    """DB ファイルが存在するのに一時オープン失敗した場合、空データをキャッシュしないこと。"""
    from unittest.mock import patch

    from router_monitor.storage.sqlite_store import SqliteStore

    cfg = make_config(tmp_path)
    db_path = tmp_path / "monitor.db"
    cfg.storage.enabled = True
    cfg.storage.sqlite_path = str(db_path)
    with SqliteStore(db_path) as st:
        st.insert_probe_samples([{"ts": 1_750_000_000.0, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True, "latency_ms": 12.0}])

    svc = dashboard.DashboardService(cfg)
    with patch.object(svc, "_open_ro_store", return_value=None):
        res_fail = svc.get_quality_overview().data
        assert res_fail["available"] is False

    # 次回 DB が正常に開ければキャッシュ汚染されず available=True が返る
    res_ok = svc.get_quality_overview().data
    assert res_ok["available"] is True


def test_bounded_lru_cache_limits_and_disable():
    cache = BoundedLRUCache(max_size=2, max_bytes=None)
    cache.set("a", 1, size=10)
    cache.set("b", 2, size=10)
    cache.set("c", 3, size=10)
    assert len(cache) == 2
    assert cache.get("a")[0] is False
    assert cache.get("b")[0] is True

    byte_limited = BoundedLRUCache(max_size=10, max_bytes=10)
    byte_limited.set("a", 1, size=6)
    byte_limited.set("b", 2, size=6)
    assert len(byte_limited) == 1
    assert byte_limited.total_bytes == 6
    assert byte_limited.get("b")[0] is True

    disabled = BoundedLRUCache(max_size=0)
    disabled.set("a", 1, size=1)
    assert len(disabled) == 0
    assert disabled.total_bytes == 0

    zero_bytes = BoundedLRUCache(max_size=10, max_bytes=0)
    zero_bytes.set("a", 1, size=1)
    assert len(zero_bytes) == 0


def test_dashboard_cache_uses_logical_keys_without_growth(tmp_path):
    cfg = make_config(tmp_path)
    events_path = Path(cfg.logging.events_path)
    reboots_path = Path(cfg.logging.reboots_path)
    events_path.write_text(
        json.dumps({"timestamp": "2026-12-04T10:00:00+09:00", "event": "router_down"}) + "\n",
        encoding="utf-8",
    )
    reboots_path.write_text(
        json.dumps({"timestamp": "2026-12-04T10:01:00+09:00", "event": "reboot", "attempt": 1}) + "\n",
        encoding="utf-8",
    )

    svc = DashboardService(cfg)
    base = datetime(2026, 12, 4, 10, 30, 0).astimezone()
    for i in range(5):
        svc.get_summary(now=base + timedelta(seconds=i))
        svc.get_events()
        svc.get_reboots()

    # summary 3 + events 1 + reboots 1。now が変わっても旧世代は増えない。
    assert len(svc.cache) == 5


def test_dashboard_cache_can_drop_response_dicts(tmp_path):
    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text(
        json.dumps({"timestamp": "2026-12-04T10:00:00+09:00", "event": "router_down"}) + "\n",
        encoding="utf-8",
    )
    Path(cfg.logging.reboots_path).write_text(
        json.dumps({"timestamp": "2026-12-04T10:01:00+09:00", "event": "reboot", "attempt": 1}) + "\n",
        encoding="utf-8",
    )

    svc = DashboardService(cfg, cache_data=False)
    first = svc.get_events()
    assert first.data is not None
    second = svc.get_events()
    assert second.data is None
    assert second.payload_bytes == first.payload_bytes
    assert second.etag == first.etag

    first_rb = svc.get_reboots()
    assert first_rb.data is not None
    second_rb = svc.get_reboots()
    assert second_rb.data is None
    assert second_rb.payload_bytes == first_rb.payload_bytes


def test_dashboard_cache_invalidates_when_fingerprint_changes(tmp_path):
    cfg = make_config(tmp_path)
    events_path = Path(cfg.logging.events_path)
    events_path.write_text(
        json.dumps({"timestamp": "2026-12-04T10:00:00+09:00", "event": "router_down"}) + "\n",
        encoding="utf-8",
    )
    svc = DashboardService(cfg)

    first = svc.get_events(raw_mode="notable")
    assert [e["event"] for e in first.data] == ["router_down"]

    events_path.write_text(
        json.dumps({"timestamp": "2026-12-04T10:00:00+09:00", "event": "router_down"}) + "\n"
        + json.dumps({"timestamp": "2026-12-04T10:02:00+09:00", "event": "router_recovered"}) + "\n",
        encoding="utf-8",
    )
    second = svc.get_events(raw_mode="notable")
    assert [e["event"] for e in second.data] == ["router_recovered", "router_down"]
    assert second.payload_bytes != first.payload_bytes
    assert second.etag != first.etag


def test_dashboard_cache_disabled_does_not_store(tmp_path):
    cfg = make_config(tmp_path)
    Path(cfg.logging.events_path).write_text(
        json.dumps({"timestamp": "2026-12-04T10:00:00+09:00", "event": "router_down"}) + "\n",
        encoding="utf-8",
    )
    Path(cfg.logging.reboots_path).write_text("", encoding="utf-8")

    svc = DashboardService(cfg, cache_size=0)
    svc.get_events()
    svc.get_reboots()
    assert len(svc.cache) == 0


def test_quality_timeseries_cache_uses_logical_key(tmp_path):
    from router_monitor.storage.sqlite_store import SqliteStore

    cfg = make_config(tmp_path)
    db_path = tmp_path / "monitor.db"
    cfg.storage.enabled = True
    cfg.storage.sqlite_path = str(db_path)
    base = datetime(2026, 12, 4, 10, 30, 0).astimezone()
    with SqliteStore(db_path) as st:
        st.insert_probe_samples(
            [
                {
                    "ts": base.timestamp() - 60,
                    "probe_type": "icmp_v4",
                    "target": "1.1.1.1",
                    "ok": True,
                    "latency_ms": 12.0,
                }
            ]
        )

    svc = DashboardService(cfg, cache_data=False)
    first = svc.get_quality_timeseries("icmp_v4", "24h", now=base)
    assert first.data is not None
    for seconds in (1, 59, 60, 61, 120):
        svc.get_quality_timeseries("icmp_v4", "24h", now=base + timedelta(seconds=seconds))

    # probe/range ごとに 1 エントリだけ。now が進んでも旧世代は増えない。
    assert len(svc.cache) == 1
    hit = svc.get_quality_timeseries("icmp_v4", "24h", now=base + timedelta(seconds=121))
    assert hit.data is None
    assert hit.payload_bytes




