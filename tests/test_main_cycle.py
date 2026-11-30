import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import main as monitor_main
import query as monitor_query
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
from router_monitor.logging_utils import JsonlLogger
from router_monitor.state_machines.router_sm import RouterState
from router_monitor.state_machines.upstream_sm import UpstreamState


def _make_config(tmp_dir: Path) -> Config:
    return Config(
        ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1", "8.8.8.8"]),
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


def _make_state_machines():
    router_sm = MagicMock()
    router_sm.state = RouterState.NORMAL
    router_sm.awaiting_power_cycle = False

    upstream_sm = MagicMock()
    upstream_sm.state = UpstreamState.NORMAL
    return router_sm, upstream_sm


def test_run_cycle_logs_rtt_and_short_circuits_external():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()

        called_hosts = []

        def fake_ping_with_rtt(host, timeout=2, count=1):
            called_hosts.append(host)
            if host == "192.168.0.1":
                return True, 0.85
            if host == "1.1.1.1":
                return True, 11.2
            raise AssertionError(f"unexpected host pinged: {host}")

        with (
            patch.object(monitor_main, "ping_with_rtt", side_effect=fake_ping_with_rtt),
            patch.object(monitor_main, "nm_connectivity", return_value="full"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert called_hosts == ["192.168.0.1", "1.1.1.1"]
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["event"] == "ping_cycle"
        assert entry["router_ok"] is True
        assert entry["external_ok"] is True
        assert entry["router_ping_ms"] == 0.85
        assert entry["external_ping_ms"] == 11.2


def test_run_cycle_uses_second_external_rtt_on_first_failure():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()

        def fake_ping_with_rtt(host, timeout=2, count=1):
            if host == "192.168.0.1":
                return True, 1.05
            if host == "1.1.1.1":
                return False, None
            if host == "8.8.8.8":
                return True, 14.7
            return False, None

        with (
            patch.object(monitor_main, "ping_with_rtt", side_effect=fake_ping_with_rtt),
            patch.object(monitor_main, "nm_connectivity", return_value="full"),
            patch.object(monitor_main, "bluetooth_powered", return_value=False),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["router_ok"] is True
        assert entry["external_ok"] is True
        assert entry["router_ping_ms"] == 1.05
        assert entry["external_ping_ms"] == 14.7


def test_run_cycle_logs_null_rtt_when_ping_fails():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()

        with (
            patch.object(monitor_main, "ping_with_rtt", return_value=(False, None)),
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=None),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["router_ok"] is False
        assert entry["external_ok"] is False
        assert entry["router_ping_ms"] is None
        assert entry["external_ping_ms"] is None


def test_query_fmt_event_val():
    assert monitor_query._fmt_event_val("router_ping_ms", 1.23) == "1.23ms"
    assert monitor_query._fmt_event_val("external_ping_ms", None) == "-"
    assert monitor_query._fmt_event_val("router_ok", True) == "True"


def test_run_cycle_calls_nm_connectivity_once_and_flushes_pending():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        notifier = MagicMock()

        with (
            patch.object(monitor_main, "ping_with_rtt", return_value=(True, 2.5)),
            patch.object(monitor_main, "nm_connectivity", return_value="full") as mock_nm,
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier)

        assert mock_nm.call_count == 1
        router_sm.tick.assert_called_once_with(True, True, connectivity="full")
        notifier.flush_pending.assert_called_once()


def test_maybe_send_daily_report_handles_error_without_raising():
    from datetime import date

    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()

        d1 = date(2026, 6, 20)
        d2 = date(2026, 6, 21)

        # 同日は何もしない
        assert monitor_main._maybe_send_daily_report(cfg, jlog, notifier, d1, d1) == d1

        # 例外が起きても例外を伝播せず today を返す
        with patch.object(monitor_main, "get_daily_ping_stats", side_effect=RuntimeError("io boom")):
            new_date = monitor_main._maybe_send_daily_report(cfg, jlog, notifier, d1, d2)
        assert new_date == d2
        entries = [json.loads(l) for l in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()]
        assert any(e["event"] == "daily_report_error" for e in entries)


def test_check_missed_daily_report_on_startup():
    from datetime import date

    with tempfile.TemporaryDirectory() as tmp:
        cfg = _make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()

        events_path = Path(cfg.logging.events_path)
        today = date(2026, 6, 21)

        # 昨日の記録が一切無い場合は送信しない
        events_path.write_text(
            json.dumps({"timestamp": "2026-06-21T00:05:00+09:00", "event": "monitor_started"}) + "\n",
            encoding="utf-8",
        )
        monitor_main._check_missed_daily_report_on_startup(cfg, jlog, notifier, today)
        notifier.send.assert_not_called()

        # 昨日の ping_cycle があり、daily_stability_report が無い場合は補完送信
        events_path.write_text(
            json.dumps({"timestamp": "2026-06-20T23:55:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True}) + "\n",
            encoding="utf-8",
        )
        monitor_main._check_missed_daily_report_on_startup(cfg, jlog, notifier, today)
        assert notifier.send.call_count == 1
        assert "2026/06/20" in notifier.send.call_args[0][0]

        # すでに daily_stability_report がログ済みなら二重送信しない
        monitor_main._check_missed_daily_report_on_startup(cfg, jlog, notifier, today)
        assert notifier.send.call_count == 1
