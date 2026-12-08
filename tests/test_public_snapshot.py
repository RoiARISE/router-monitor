"""
公開スナップショット生成・サニタイズ検証・プッシャー CLI のテスト。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import requests

import publish_public_status as pub
from router_monitor.config import StorageConfig
from router_monitor.public_snapshot import (
    ALLOWED_TOP_LEVEL_KEYS,
    FORBIDDEN_KEYS,
    MAX_SNAPSHOT_BYTES,
    PUBLIC_PROBE_KEYS,
    assert_snapshot_sanitized,
    build_public_snapshot,
    collect_forbidden_values,
)
from router_monitor.storage.sqlite_store import SqliteStore, iso_from_ts
from tests.conftest import make_config

JST = timezone(timedelta(hours=9))


def _write_jsonl(path: Path, entries: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def _seed_full_env(tmp_path: Path, now: datetime):
    db_path = tmp_path / "monitor.db"
    cfg = make_config(
        tmp_path,
        storage=StorageConfig(enabled=True, sqlite_path=str(db_path)),
    )
    now_ts = now.timestamp()

    # events.jsonl & reboots.jsonl
    _write_jsonl(
        Path(cfg.logging.events_path),
        [
            {
                "timestamp": (now - timedelta(seconds=10)).isoformat(),
                "event": "ping_cycle",
                "router_ok": True,
                "external_ok": True,
                "router_ping_ms": 1.2,
                "external_ping_ms": 9.5,
                "router_state": "ROUTER_NORMAL",
                "upstream_state": "UPSTREAM_NORMAL",
            }
        ],
    )
    reboots = [
        {
            "timestamp": (now - timedelta(minutes=i * 10)).isoformat(),
            "event": "reboot",
            "attempt": 1,
            "off_duration_seconds": 30,
            "reason": "router_unresponsive" if i % 2 == 0 else "upstream_prolonged",
            "detail": "raw private detail 192.168.0.1",
        }
        for i in range(25)
    ]
    _write_jsonl(Path(cfg.logging.reboots_path), reboots)

    store = SqliteStore(db_path)
    try:
        samples = []
        # 150 points in 24h for icmp_router to exercise <= 96 downsampling
        for i in range(150):
            ts = now_ts - (150 - i) * 300
            samples.append(
                {
                    "ts": ts,
                    "ts_iso": iso_from_ts(ts),
                    "probe_type": "icmp_router",
                    "target": "192.168.0.1",
                    "ok": True,
                    "latency_ms": 1.5 + (i % 5) * 0.1,
                    "jitter_ms": 0.2,
                    "loss_pct": 0.0,
                    "error": None,
                }
            )
        for ptype, target in (
            ("icmp_v4", "1.1.1.1"),
            ("icmp_v6", "2606:4700:4700::1111"),
            ("dns_router", "192.168.0.1"),
            ("dns_ext", "8.8.8.8"),
            ("http", "https://secret-internal.example.local/health"),
        ):
            samples.append(
                {
                    "ts": now_ts - 60,
                    "ts_iso": iso_from_ts(now_ts - 60),
                    "probe_type": ptype,
                    "target": target,
                    "ok": True,
                    "latency_ms": 10.5,
                    "jitter_ms": 0.4,
                    "loss_pct": 0.0,
                    "status_code": 200 if ptype == "http" else None,
                    "error": "sensitive error host=192.168.0.1",
                }
            )
        store.insert_probe_samples(samples)

        # 25 incidents to verify max 20 cap & target/summary removal
        for i in range(25):
            inc_id = store.open_incident(
                kind="external_v4_quality" if i % 2 == 0 else "dns_ext_fail",
                target="192.168.0.1",
                severity="warn",
                started_at=now_ts - 3600 - i * 120,
                peak_value=120.0,
                summary="機密サマリー 192.168.0.1",
            )
            if i > 0:
                store.resolve_incident(
                    inc_id,
                    resolved_at=now_ts - 3500 - i * 120,
                    summary="復旧 192.168.0.1",
                )

        # WAN IP history (must never appear in snapshot)
        store.record_wan_ip(4, "93.184.216.34", source="ipify", ts=now_ts - 1000)
        store.record_wan_ip(6, "2606:2800:220:1:248:1893:25c8:1946", source="ipify6", ts=now_ts - 900)
    finally:
        store.close()

    return cfg


def test_build_public_snapshot_allowlist_and_limits(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 10, 30, 0, tzinfo=JST)
    cfg = _seed_full_env(tmp_path, now)

    snapshot = build_public_snapshot(cfg, push_interval_seconds=180, now=now)

    assert set(snapshot.keys()) == ALLOWED_TOP_LEVEL_KEYS
    assert snapshot["schema_version"] == 1
    assert snapshot["generated_at"] == now.isoformat()
    assert snapshot["push_interval_seconds"] == 180

    status = snapshot["status"]
    assert set(status.keys()) == {
        "monitor_state",
        "router_ok",
        "external_ok",
        "stability_level",
        "stability_label",
        "today_date",
        "today_success_rate",
        "today_cycles",
        "today_router_failures",
        "today_external_failures",
        "today_reboots",
        "month_reboots",
        "total_reboots",
    }
    assert status["monitor_state"] == "ok"
    assert status["today_cycles"] == 1
    assert status["total_reboots"] == 25

    quality = snapshot["quality"]
    assert quality["available"] is True
    assert set(quality["latest"].keys()) == set(PUBLIC_PROBE_KEYS)
    for key in PUBLIC_PROBE_KEYS:
        item = quality["latest"][key]
        assert item is not None
        assert set(item.keys()) == {"ts", "ok", "latency_ms", "loss_pct", "jitter_ms"}

    bars = quality["status_bars_24h"]
    assert bars["slot_minutes"] == 30
    assert bars["slots_count"] == 48
    assert set(bars["series"].keys()) == set(PUBLIC_PROBE_KEYS)
    assert len(bars["series"]["icmp_lan"]) == 48
    assert set(bars["series"]["icmp_lan"][0].keys()) == {
        "ts",
        "status",
        "samples",
        "avg_latency_ms",
        "avg_loss_pct",
    }

    for range_key in ("24h", "7d"):
        assert set(quality["timeseries"][range_key].keys()) == set(PUBLIC_PROBE_KEYS)
        for pkey in PUBLIC_PROBE_KEYS:
            pts = quality["timeseries"][range_key][pkey]
            assert len(pts) <= 96
            for pt in pts:
                assert set(pt.keys()) == {"ts", "latency_ms", "loss_pct", "jitter_ms", "ok"}

    history = snapshot["history"]
    assert len(history["recent_incidents"]) == 20
    for inc in history["recent_incidents"]:
        assert set(inc.keys()) == {
            "started_at",
            "ended_at",
            "duration_seconds",
            "kind",
            "label",
            "severity",
            "status",
        }
        assert inc["label"] in ("外部IPv4品質劣化", "外部DNS応答不良")

    assert len(history["recent_reboots"]) == 20
    for rb in history["recent_reboots"]:
        assert set(rb.keys()) == {"ts_iso", "reason_code", "reason_label"}
        assert rb["reason_label"] in ("ルーター無応答", "外部不通(長時間)")


def test_build_public_snapshot_without_sqlite(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 10, 30, 0, tzinfo=JST)
    cfg = make_config(tmp_path, storage=StorageConfig(enabled=False, sqlite_path=None))

    snapshot = build_public_snapshot(cfg, now=now)
    assert snapshot["quality"]["available"] is False
    assert all(v is None for v in snapshot["quality"]["latest"].values())
    assert snapshot["history"]["recent_incidents"] == []
    assert snapshot["history"]["recent_reboots"] == []


def test_assert_snapshot_sanitized_detects_leaks(tmp_path: Path) -> None:
    now = datetime(2026, 12, 4, 10, 30, 0, tzinfo=JST)
    cfg = _seed_full_env(tmp_path, now)
    base = build_public_snapshot(cfg, now=now)
    forbidden = collect_forbidden_values(cfg)
    assert "93.184.216.34" in forbidden
    assert "2606:2800:220:1:248:1893:25c8:1946" in forbidden
    assert "192.168.0.1" in forbidden

    # 1. Extra top-level key
    bad = json.loads(json.dumps(base))
    bad["extra"] = "nope"
    with pytest.raises(ValueError, match="top-level"):
        assert_snapshot_sanitized(bad)

    # 2. Forbidden keys anywhere recursively
    for fkey in sorted(FORBIDDEN_KEYS):
        bad = json.loads(json.dumps(base))
        bad["status"][fkey] = "something"
        with pytest.raises(ValueError, match="forbidden key"):
            assert_snapshot_sanitized(bad)

    # 3. Known WAN IPv4 / IPv6
    for leaked_ip in ("93.184.216.34", "2606:2800:220:1:248:1893:25C8:1946"):
        bad = json.loads(json.dumps(base))
        bad["status"]["stability_label"] = f"leak {leaked_ip}"
        with pytest.raises(ValueError, match="forbidden value"):
            assert_snapshot_sanitized(bad, forbidden_values=forbidden)

    # 4. Private / CGNAT / link-local / ULA / loopback / unspecified / IPv4-mapped IP literals
    for private_ip in (
        "0.0.0.0",
        "127.0.0.1",
        "169.254.169.254",
        "192.168.10.1",
        "10.0.0.5",
        "172.16.5.10",
        "172.31.255.1",
        "100.64.1.2",
        "100.127.0.1",
        "::1",
        "::",
        "0::1",
        "::0001",
        "0:0:0:0:0:0:0:1",
        "0:0:0:0:0:ffff:c0a8:0101",
        "::ffff:7f00:1",
        "fe80::1",
        "fd12:3456:789a::1",
        "fc00::1",
        "8.8.8.8",
        "2001:db8::1",
    ):
        bad = json.loads(json.dumps(base))
        bad["status"]["stability_label"] = f"ip={private_ip}"
        with pytest.raises(ValueError, match="restricted IPv[46]"):
            assert_snapshot_sanitized(bad)

    # 4b. Short HA hostnames like "router" / "monitor" / "status" must NOT false-positive on JSON keys
    assert_snapshot_sanitized(base, forbidden_values=["router", "monitor", "status"])

    # 5. Size cap (> 240 KB)
    bad = json.loads(json.dumps(base))
    bad["status"]["stability_label"] = "x" * (MAX_SNAPSHOT_BYTES + 100)
    with pytest.raises(ValueError, match="exceeds max size"):
        assert_snapshot_sanitized(bad)


def test_parse_push_interval_bounds(caplog: pytest.LogCaptureFixture) -> None:
    assert pub.parse_push_interval(None) == 180
    assert pub.parse_push_interval("") == 180
    assert pub.parse_push_interval("180") == 180

    with caplog.at_level(logging.WARNING):
        assert pub.parse_push_interval("60") == 90
    assert "90" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert pub.parse_push_interval("100") == 100
    assert "120" in caplog.text

    with pytest.raises(ValueError):
        pub.parse_push_interval("0")
    with pytest.raises(ValueError):
        pub.parse_push_interval("abc")


def test_load_push_settings_validation() -> None:
    url, token, interval = pub.load_push_settings({}, require_push_credentials=False)
    assert url == ""
    assert token == ""
    assert interval == 180

    with pytest.raises(ValueError, match="PUBLIC_STATUS_PUSH_URL"):
        pub.load_push_settings({}, require_push_credentials=True)

    with pytest.raises(ValueError, match="PUBLIC_STATUS_PUSH_TOKEN"):
        pub.load_push_settings(
            {"PUBLIC_STATUS_PUSH_URL": "https://status.example.com/api/internal/snapshot"},
            require_push_credentials=True,
        )

    url, token, interval = pub.load_push_settings(
        {
            "PUBLIC_STATUS_PUSH_URL": "https://status.example.com/api/internal/snapshot",
            "PUBLIC_STATUS_PUSH_TOKEN": "secret-token",
            "PUBLIC_STATUS_PUSH_INTERVAL_SECONDS": "240",
        },
        require_push_credentials=True,
    )
    assert url == "https://status.example.com/api/internal/snapshot"
    assert token == "secret-token"
    assert interval == 240

    # 外部ホストへの http:// は平文トークン送信防止のため拒否
    with pytest.raises(ValueError, match="https"):
        pub.load_push_settings(
            {
                "PUBLIC_STATUS_PUSH_URL": "http://status.example.com/api/internal/snapshot",
                "PUBLIC_STATUS_PUSH_TOKEN": "secret-token",
            },
            require_push_credentials=True,
        )

    # テンプレート／極短トークンは拒否
    with pytest.raises(ValueError, match="テンプレート"):
        pub.load_push_settings(
            {
                "PUBLIC_STATUS_PUSH_URL": "https://status.example.com/api/internal/snapshot",
                "PUBLIC_STATUS_PUSH_TOKEN": "change-me-to-a-long-random-token",
            },
            require_push_credentials=True,
        )
    with pytest.raises(ValueError, match="短すぎます"):
        pub.load_push_settings(
            {
                "PUBLIC_STATUS_PUSH_URL": "https://status.example.com/api/internal/snapshot",
                "PUBLIC_STATUS_PUSH_TOKEN": "short",
            },
            require_push_credentials=True,
        )

    # ローカル検証用の localhost / 127.0.0.1 / ::1 は http:// を許可
    for local_url in (
        "http://localhost:8787/api/internal/snapshot",
        "http://127.0.0.1:8787/api/internal/snapshot",
        "http://[::1]:8787/api/internal/snapshot",
    ):
        got_url, got_token, _ = pub.load_push_settings(
            {
                "PUBLIC_STATUS_PUSH_URL": local_url,
                "PUBLIC_STATUS_PUSH_TOKEN": "secret-token",
            },
            require_push_credentials=True,
        )
        assert got_url == local_url
        assert got_token == "secret-token"


def _write_cli_config(tmp_path: Path) -> Path:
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
  entity_id: "switch.test"
  request_timeout_seconds: 10
  retries: 1
  retry_interval_seconds: 1
notify:
  discord_enabled: false
  misskey_enabled: false
logging:
  events_path: "{tmp_path / 'events.jsonl'}"
  reboots_path: "{tmp_path / 'reboots.jsonl'}"
storage:
  enabled: true
  sqlite_path: "{tmp_path / 'monitor.db'}"
""".strip(),
        encoding="utf-8",
    )
    return cfg_file


def test_cli_dry_run_makes_no_network_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime(2026, 12, 4, 10, 30, 0, tzinfo=JST)
    _seed_full_env(tmp_path, now)
    cfg_file = _write_cli_config(tmp_path)

    def _fail_put(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("network call must not happen during --dry-run")

    monkeypatch.setattr(requests, "put", _fail_put)

    rc = pub.main(["--config", str(cfg_file), "--dry-run"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "[dry-run]" in captured.err
    parsed = json.loads(captured.out)
    assert set(parsed.keys()) == ALLOWED_TOP_LEVEL_KEYS
    assert "192.168.0.1" not in captured.out
    assert "93.184.216.34" not in captured.out


def test_cli_once_pushes_exactly_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 4, 10, 30, 0, tzinfo=JST)
    _seed_full_env(tmp_path, now)
    cfg_file = _write_cli_config(tmp_path)

    calls: List[Any] = []

    def _fake_push(url: str, token: str, payload: bytes, **_kwargs: Any) -> Any:
        calls.append((url, token, payload))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(pub, "push_snapshot", _fake_push)
    monkeypatch.setenv("PUBLIC_STATUS_PUSH_URL", "https://push.example.net/api/internal/snapshot")
    monkeypatch.setenv("PUBLIC_STATUS_PUSH_TOKEN", "secret-token-123")
    monkeypatch.setenv("PUBLIC_STATUS_PUSH_INTERVAL_SECONDS", "180")

    assert pub.main(["--config", str(cfg_file), "--once"]) == 0
    assert len(calls) == 1
    assert calls[0][0] == "https://push.example.net/api/internal/snapshot"
    assert calls[0][1] == "secret-token-123"
    assert calls[0][2]


def test_push_snapshot_headers_and_retries() -> None:
    calls: List[Dict[str, Any]] = []
    sleeps: List[float] = []

    def _fake_put(
        url: str,
        *,
        data: bytes,
        headers: Dict[str, str],
        timeout: int,
        allow_redirects: bool,
    ):
        calls.append(
            {
                "url": url,
                "data": data,
                "headers": headers,
                "timeout": timeout,
                "allow_redirects": allow_redirects,
            }
        )
        if len(calls) < 3:
            return SimpleNamespace(status_code=503, text="unavailable")
        return SimpleNamespace(status_code=200, text="ok")

    resp = pub.push_snapshot(
        "https://status.example.com/api/internal/snapshot",
        "tok-123",
        b'{"ok":true}',
        max_retries=3,
        backoff_seconds=1.5,
        put_fn=_fake_put,
        sleep_fn=sleeps.append,
    )
    assert resp.status_code == 200
    assert len(calls) == 3
    assert sleeps == [1.5, 3.0]
    assert calls[0]["headers"]["Authorization"] == "Bearer tok-123"
    assert calls[0]["headers"]["Content-Type"].startswith("application/json")
    assert all(c["allow_redirects"] is False for c in calls)


def test_push_snapshot_does_not_retry_4xx_and_redacts_token() -> None:
    calls = 0

    def _fake_put(
        url: str,
        *,
        data: bytes,
        headers: Dict[str, str],
        timeout: int,
        allow_redirects: bool,
    ):
        nonlocal calls
        calls += 1
        assert allow_redirects is False
        return SimpleNamespace(
            status_code=401,
            text="unauthorized: bad-tok leaked with Authorization: Bearer bad-tok",
        )

    with pytest.raises(RuntimeError, match="HTTP 401") as exc_info:
        pub.push_snapshot(
            "https://status.example.com/api/internal/snapshot",
            "bad-tok",
            b"{}",
            max_retries=3,
            put_fn=_fake_put,
        )
    assert calls == 1
    assert "bad-tok" not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)


def test_push_snapshot_rejects_redirect_without_retry() -> None:
    calls = 0

    def _fake_put(
        url: str,
        *,
        data: bytes,
        headers: Dict[str, str],
        timeout: int,
        allow_redirects: bool,
    ):
        nonlocal calls
        calls += 1
        assert allow_redirects is False
        return SimpleNamespace(status_code=302, text="redirect")

    with pytest.raises(RuntimeError, match="redirect HTTP 302"):
        pub.push_snapshot(
            "https://status.example.com/api/internal/snapshot",
            "secret-tok",
            b"{}",
            max_retries=3,
            put_fn=_fake_put,
        )
    assert calls == 1


def test_push_snapshot_redacts_token_in_request_exception_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _fake_put(
        url: str,
        *,
        data: bytes,
        headers: Dict[str, str],
        timeout: int,
        allow_redirects: bool,
    ):
        raise requests.ConnectionError(
            "proxy failed for token=super-secret-xyz header=Bearer super-secret-xyz"
        )

    with caplog.at_level(logging.WARNING, logger="publish_public_status"):
        with pytest.raises(requests.RequestException) as exc_info:
            pub.push_snapshot(
                "https://status.example.com/api/internal/snapshot",
                "super-secret-xyz",
                b"{}",
                max_retries=2,
                backoff_seconds=0.0,
                put_fn=_fake_put,
                sleep_fn=lambda _d: None,
            )

    assert "super-secret-xyz" not in str(exc_info.value)
    assert "<redacted>" in str(exc_info.value)
    assert "super-secret-xyz" not in caplog.text
    assert "<redacted>" in caplog.text


def test_run_loop_exits_cleanly_on_stop_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
  entity_id: "switch.test"
  request_timeout_seconds: 10
  retries: 1
  retry_interval_seconds: 1
notify:
  discord_enabled: false
  misskey_enabled: false
logging:
  events_path: "{tmp_path / 'events.jsonl'}"
  reboots_path: "{tmp_path / 'reboots.jsonl'}"
storage:
  enabled: false
""".strip(),
        encoding="utf-8",
    )
    stop_event = threading.Event()
    pushed: List[bytes] = []

    def _fake_push(url: str, token: str, payload: bytes, **_kw: Any):
        pushed.append(payload)
        stop_event.set()
        return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(pub, "push_snapshot", _fake_push)
    rc = pub._run_loop(
        str(cfg_file),
        "https://status.example.com/api/internal/snapshot",
        "tok-xyz",
        180,
        stop_event=stop_event,
    )
    assert rc == 0
    assert len(pushed) == 1


def test_collect_forbidden_values_fails_closed_when_wan_ip_db_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from router_monitor.config import QualityMonitorConfig, WanIpQualityConfig

    db_path = tmp_path / "monitor.db"
    db_path.write_bytes(b"corrupt")
    cfg = make_config(
        tmp_path,
        storage=StorageConfig(enabled=True, sqlite_path=str(db_path)),
        quality_monitor=QualityMonitorConfig(wan_ip=WanIpQualityConfig(enabled=True)),
    )

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise OSError("database locked")

    monkeypatch.setattr("router_monitor.public_snapshot.SqliteStore", _boom)
    with pytest.raises(RuntimeError, match="WAN IP"):
        collect_forbidden_values(cfg)

