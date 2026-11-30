import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import dashboard
from router_monitor.config import (
    ArpConfig,
    Config,
    HomeAssistantConfig,
    LoggingConfig,
    NotifyConfig,
    PingTargets,
    PowerCycle,
    Thresholds,
)


def _make_config(tmp_dir: Path, interval_seconds: int = 15) -> Config:
    return Config(
        ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
        thresholds=Thresholds(
            fail_threshold=6,
            cooldown_seconds=90,
            reboot_lock_seconds=300,
            max_retry=3,
            verify_success_required=3,
        ),
        interval_seconds=interval_seconds,
        power_cycle=PowerCycle(off_duration_seconds=30),
        home_assistant=HomeAssistantConfig(
            base_url="http://localhost:8123",
            entity_id="switch.test",
            request_timeout_seconds=10,
            retries=1,
            retry_interval_seconds=1,
            token="dummy",
        ),
        notify=NotifyConfig(discord_enabled=False, misskey_enabled=False),
        logging=LoggingConfig(
            events_path=str(tmp_dir / "events.jsonl"),
            reboots_path=str(tmp_dir / "reboots.jsonl"),
        ),
        arp=ArpConfig(enabled=False),
    )


def _start_server(cfg: Config):
    server = dashboard.create_server("127.0.0.1", 0, cfg)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, thread


def test_dashboard_endpoints_and_filtering(tmp_path):
    cfg = _make_config(tmp_path, interval_seconds=15)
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
        base = f"http://127.0.0.1:{port}"

        with urllib.request.urlopen(f"{base}/") as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert "Router Monitor" in html
            assert "fonts.googleapis.com" not in html
            assert "__EVENT_BADGES__" not in html
            assert "__REBOOT_REASONS__" not in html
            assert "upstream_prolonged" in html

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
        try:
            urllib.request.urlopen(f"{base}/api/events?limit=abc")
            assert False, "expected HTTP 400"
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        with urllib.request.urlopen(f"{base}/api/reboots") as resp:
            reboots = json.loads(resp.read().decode("utf-8"))
            assert len(reboots) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
