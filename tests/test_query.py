import json
from datetime import datetime
from pathlib import Path

import query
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


def _make_config(tmp_dir: Path) -> Config:
    return Config(
        ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
        thresholds=Thresholds(
            fail_threshold=6,
            cooldown_seconds=90,
            reboot_lock_seconds=300,
            max_retry=3,
            verify_success_required=3,
        ),
        interval_seconds=30,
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


def test_display_width_and_pad_display():
    assert query.display_width("abc") == 3
    assert query.display_width("再起動") == 6
    assert query.display_width("\033[92mOK\033[0m") == 2
    padded = query.pad_display("\033[92mOK\033[0m", 6)
    assert query.display_width(padded) == 6
    assert padded.endswith("    ")


def test_cmd_summary_includes_percent_sign(tmp_path, capsys):
    cfg = _make_config(tmp_path)
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    entries = [
        {"timestamp": f"{today}T10:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True},
        {"timestamp": f"{today}T10:00:30+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False},
    ]
    Path(cfg.logging.events_path).write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    query.cmd_summary(cfg)
    out = capsys.readouterr().out
    assert "50.0%" in out


def test_cmd_events_finds_notable_events_past_many_normal_pings(tmp_path, capsys):
    cfg = _make_config(tmp_path)
    entries = [{"timestamp": "2026-06-20T00:00:00+09:00", "event": "monitor_started"}]
    for _ in range(200):
        entries.append(
            {
                "timestamp": "2026-06-20T01:00:00+09:00",
                "event": "ping_cycle",
                "router_ok": True,
                "external_ok": True,
            }
        )
    Path(cfg.logging.events_path).write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    query.cmd_events(cfg, limit=10, show_all=False)
    out = capsys.readouterr().out
    assert "monitor_started" in out
    assert "1 件" in out
