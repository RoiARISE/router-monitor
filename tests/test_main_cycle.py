import json
import os
import signal
import tempfile
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import main as monitor_main
from router_monitor.config import PingTargets
from router_monitor.logging_utils import JsonlLogger
from router_monitor.state_machines.router_sm import RouterState
from router_monitor.state_machines.upstream_sm import UpstreamState
from tests.conftest import make_config


def _make_state_machines():
    router_sm = MagicMock()
    router_sm.state = RouterState.NORMAL
    router_sm.awaiting_power_cycle = False
    router_sm.relay_stuck_off = False

    upstream_sm = MagicMock()
    upstream_sm.state = UpstreamState.NORMAL
    return router_sm, upstream_sm


def test_run_cycle_logs_rtt_and_pings_targets_in_parallel():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(
            Path(tmp),
            ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1", "8.8.8.8"]),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()

        called_batches = []

        def fake_ping_parallel(hosts, timeout_seconds=2):
            called_batches.append(list(hosts))
            return {
                "192.168.0.1": (True, 0.85),
                "1.1.1.1": (True, 11.2),
                "8.8.8.8": (True, 15.0),
            }

        with (
            patch.object(monitor_main, "ping_targets_parallel", side_effect=fake_ping_parallel),
            patch.object(monitor_main, "nm_connectivity", return_value="full") as mock_nm,
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert called_batches == [["192.168.0.1", "1.1.1.1", "8.8.8.8"]]
        mock_nm.assert_not_called()  # H-13: external_ok=True では nmcli を実行しない
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["event"] == "ping_cycle"
        assert entry["router_ok"] is True
        assert entry["external_ok"] is True
        assert entry["router_ping_ms"] == 0.85
        assert entry["external_ping_ms"] == 11.2
        assert entry["nm_connectivity"] is None


def test_run_cycle_uses_second_external_rtt_on_first_failure():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(
            Path(tmp),
            ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1", "8.8.8.8"]),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()

        def fake_ping_parallel(hosts, timeout_seconds=2):
            return {
                "192.168.0.1": (True, 1.05),
                "1.1.1.1": (False, None),
                "8.8.8.8": (True, 14.7),
            }

        with (
            patch.object(monitor_main, "ping_targets_parallel", side_effect=fake_ping_parallel),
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
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()

        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (False, None),
                    "1.1.1.1": (False, None),
                    "8.8.8.8": (False, None),
                },
            ),
            patch.object(monitor_main, "nm_connectivity", return_value="none") as mock_nm,
            patch.object(monitor_main, "bluetooth_powered", return_value=None),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert mock_nm.call_count == 1
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["router_ok"] is False
        assert entry["external_ok"] is False
        assert entry["router_ping_ms"] is None
        assert entry["external_ping_ms"] is None
        assert entry["nm_connectivity"] == "none"


def test_run_cycle_skips_nm_when_online_and_calls_when_offline():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        notifier = MagicMock()

        # 正常サイクル: nm_connectivity はスキップされ、flush_pending が呼ばれる
        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (True, 2.5),
                    "1.1.1.1": (True, 10.0),
                    "8.8.8.8": (True, 12.0),
                },
            ),
            patch.object(monitor_main, "nm_connectivity", return_value="full") as mock_nm,
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier)

        mock_nm.assert_not_called()
        router_sm.tick.assert_called_once_with(True, True, connectivity=None)
        upstream_sm.tick.assert_called_once_with(True, True, nm_connectivity=None)
        notifier.flush_pending.assert_called_once()

        # 外部不通サイクル: nm_connectivity が 1 回だけ実行され、両 SM に渡される
        router_sm.tick.reset_mock()
        upstream_sm.tick.reset_mock()
        notifier.flush_pending.reset_mock()
        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (True, 2.5),
                    "1.1.1.1": (False, None),
                    "8.8.8.8": (False, None),
                },
            ),
            patch.object(monitor_main, "nm_connectivity", return_value="limited") as mock_nm2,
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier)

        assert mock_nm2.call_count == 1
        router_sm.tick.assert_called_once_with(True, False, connectivity="limited")
        upstream_sm.tick.assert_called_once_with(True, False, nm_connectivity="limited")
        notifier.flush_pending.assert_not_called()


def test_maybe_send_daily_report_handles_error_without_raising():
    from datetime import date, time as dtime

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()

        d1 = date(2026, 6, 20)
        d2 = date(2026, 6, 21)

        # 同日は何もしない
        assert monitor_main._maybe_send_daily_report(
            cfg, jlog, notifier, d1, d1, now_time=dtime(8, 0)
        ) == d1

        # 例外が起きても例外を伝播せず today を返す
        with patch.object(monitor_main, "get_daily_ping_stats", side_effect=RuntimeError("io boom")):
            new_date = monitor_main._maybe_send_daily_report(
                cfg, jlog, notifier, d1, d2, now_time=dtime(8, 0)
            )
        assert new_date == d2
        entries = [json.loads(l) for l in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()]
        assert any(e["event"] == "daily_report_error" for e in entries)


def test_check_missed_daily_report_on_startup():
    from datetime import date, time as dtime

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()

        events_path = Path(cfg.logging.events_path)
        today = date(2026, 6, 21)

        # 昨日の記録が一切無い場合は送信しない
        events_path.write_text(
            json.dumps({"timestamp": "2026-06-21T00:05:00+09:00", "event": "monitor_started"}) + "\n",
            encoding="utf-8",
        )
        monitor_main._check_missed_daily_report_on_startup(
            cfg, jlog, notifier, today, now_time=dtime(8, 30)
        )
        notifier.send.assert_not_called()

        # 昨日の ping_cycle があり、daily_stability_report が無い場合は補完送信
        events_path.write_text(
            json.dumps({"timestamp": "2026-06-20T23:55:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True}) + "\n",
            encoding="utf-8",
        )
        monitor_main._check_missed_daily_report_on_startup(
            cfg, jlog, notifier, today, now_time=dtime(8, 30)
        )
        assert notifier.send.call_count == 1
        assert "2026/06/20" in notifier.send.call_args[0][0]

        # すでに daily_stability_report がログ済みなら二重送信しない
        monitor_main._check_missed_daily_report_on_startup(
            cfg, jlog, notifier, today, now_time=dtime(8, 30)
        )
        assert notifier.send.call_count == 1


def test_run_cycle_prioritizes_stuck_off_recovery_and_blocks_power_cycle():
    """relay_stuck_off=True のとき run_cycle 先頭で ensure_on リカバリを最優先実行し、
    未復旧の間は通常の ping / perform_power_cycle を行わないこと。"""
    from router_monitor.state_machines.router_sm import RouterStateMachine

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        _, upstream_sm = _make_state_machines()

        relay = MagicMock()
        relay.ensure_on.side_effect = [RuntimeError("HA still down"), None]
        router_sm = RouterStateMachine(
            relay=relay,
            logger=jlog.as_logger_fn(),
            notifier=lambda msg: None,
        )
        router_sm.state = RouterState.FAILED
        router_sm.relay_stuck_off = True

        # 1サイクル目: ensure_on 失敗 -> 通常サイクル・power_cycle は走らない
        with (
            patch.object(monitor_main, "ping_targets_parallel") as mock_ping,
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert router_sm.relay_stuck_off is True
        assert relay.ensure_on.call_count == 1
        relay.power_cycle.assert_not_called()
        mock_ping.assert_not_called()

        # 2サイクル目: ensure_on 成功 -> relay_stuck_off 解除、POWER_CYCLE_WAIT で通常サイクルへ
        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (False, None),
                    "1.1.1.1": (False, None),
                    "8.8.8.8": (False, None),
                },
            ) as mock_ping2,
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert router_sm.relay_stuck_off is False
        assert router_sm.state == RouterState.POWER_CYCLE_WAIT
        assert relay.ensure_on.call_count == 2
        relay.power_cycle.assert_not_called()
        assert mock_ping2.called


def test_run_cycle_skips_power_cycle_when_stop_event_is_set():
    """stop_event がセットされている場合は awaiting_power_cycle でも perform_power_cycle を開始しないこと。"""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        router_sm.awaiting_power_cycle = True

        stop_event = threading.Event()
        stop_event.set()

        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (False, None),
                    "1.1.1.1": (False, None),
                    "8.8.8.8": (False, None),
                },
            ),
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(
                cfg, router_sm, upstream_sm, jlog, stop_event=stop_event
            )

        router_sm.perform_power_cycle.assert_not_called()
        entries = [
            json.loads(line)
            for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["event"] == "power_cycle_skipped_due_to_stop" for e in entries)


def test_run_cycle_skips_stuck_off_recovery_when_stop_event_is_set():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        router_sm.relay_stuck_off = True

        stop_event = threading.Event()
        stop_event.set()

        monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, stop_event=stop_event)

        router_sm.try_recover_stuck_off.assert_not_called()
        entries = [
            json.loads(line)
            for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["event"] == "stuck_off_recovery_skipped_due_to_stop" for e in entries)


def test_stop_signal_handler_is_reentrant_safe_and_does_not_log():
    """シグナルハンドラ内で syslog 等のロギング呼び出しを行わず、シグナル番号記録と stop_event.set() のみ実行すること。"""
    stop_event = threading.Event()
    signal_state = {"signum": None}
    handler = monitor_main._make_stop_signal_handler(stop_event, signal_state)

    with (
        patch.object(monitor_main.syslog, "info", side_effect=AssertionError("logging in signal handler")),
        patch.object(monitor_main.syslog, "warning", side_effect=AssertionError("logging in signal handler")),
        patch.object(monitor_main.syslog, "error", side_effect=AssertionError("logging in signal handler")),
    ):
        handler(signal.SIGTERM, None)
        assert stop_event.is_set() is True
        assert signal_state["signum"] == signal.SIGTERM

        # 2回目のシグナルでも最初のシグナル番号を維持する
        handler(signal.SIGINT, None)
        assert signal_state["signum"] == signal.SIGTERM


def test_main_marks_relay_stuck_off_when_startup_ensure_on_fails():
    """起動時の relay.ensure_on() が失敗した場合に router_sm.relay_stuck_off = True がセットされること。"""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        captured = {}

        def fake_run_cycle(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            captured["relay_stuck_off"] = router_sm.relay_stuck_off
            if stop_event is not None:
                stop_event.set()

        with (
            patch("sys.argv", ["main.py"]),
            patch.object(monitor_main, "load_config", return_value=cfg),
            patch.object(monitor_main.RelayController, "ensure_on", side_effect=RuntimeError("HA booting")),
            patch.object(monitor_main, "run_cycle", side_effect=fake_run_cycle),
            patch.object(monitor_main.signal, "signal"),
        ):
            rc = monitor_main.main()

        assert rc == 0
        assert captured.get("relay_stuck_off") is True
        entries = [
            json.loads(line)
            for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["event"] == "startup_ensure_on_failed_marked_stuck_off" for e in entries)


# -- Phase 3: H-4, H-9, M-3, M-14 ------------------------------------------

def test_restore_reboot_lock_on_startup_from_reboots_jsonl():
    """H-4: reboots.jsonl の直近再起動から経過秒数を復元し、reboot_lock_seconds を引き継ぐこと。"""
    from datetime import datetime, timedelta
    from router_monitor.state_machines.router_sm import RouterStateMachine

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        now = datetime.now().astimezone()

        # 120 秒前の再起動 -> ロック(300秒)内のため復元される
        Path(cfg.logging.reboots_path).write_text(
            json.dumps({"timestamp": (now - timedelta(seconds=120)).isoformat(), "event": "reboot"}) + "\n",
            encoding="utf-8",
        )
        sm1 = RouterStateMachine(reboot_lock_seconds=300)
        assert monitor_main._restore_reboot_lock_on_startup(cfg, sm1, now=now) is True
        assert sm1._can_reboot() is False

        # 400 秒前の再起動 -> ロック(300秒)超過のため復元しない
        Path(cfg.logging.reboots_path).write_text(
            json.dumps({"timestamp": (now - timedelta(seconds=400)).isoformat(), "event": "reboot"}) + "\n",
            encoding="utf-8",
        )
        sm2 = RouterStateMachine(reboot_lock_seconds=300)
        assert monitor_main._restore_reboot_lock_on_startup(cfg, sm2, now=now) is False
        assert sm2._can_reboot() is True

        # 未来時刻や壊れたタイムスタンプでも例外を送出せずスキップする
        Path(cfg.logging.reboots_path).write_text(
            json.dumps({"timestamp": (now + timedelta(seconds=60)).isoformat(), "event": "reboot"}) + "\n",
            encoding="utf-8",
        )
        sm3 = RouterStateMachine(reboot_lock_seconds=300)
        assert monitor_main._restore_reboot_lock_on_startup(cfg, sm3, now=now) is False

        Path(cfg.logging.reboots_path).write_text(
            json.dumps({"timestamp": "not-a-timestamp", "event": "reboot"}) + "\n",
            encoding="utf-8",
        )
        sm4 = RouterStateMachine(reboot_lock_seconds=300)
        assert monitor_main._restore_reboot_lock_on_startup(cfg, sm4, now=now) is False


def test_acquire_instance_lock_prevents_concurrent_instance_and_releases(capsys):
    """H-9: 単一インスタンスロック保持中は二重起動が終了コード 1 で拒否され、解放後に再取得できること。"""
    import pytest

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        lock_path = Path(cfg.logging.events_path).parent / ".router-monitor.lock"

        lock1 = monitor_main._acquire_instance_lock(lock_path)
        assert lock1 is not None
        try:
            with pytest.raises(monitor_main.InstanceLockError):
                monitor_main._acquire_instance_lock(lock_path)

            # main() 起動も終了コード 1 で終了し、relay や run_cycle を実行しない
            with (
                patch("sys.argv", ["main.py"]),
                patch.object(monitor_main, "load_config", return_value=cfg),
                patch.object(monitor_main.RelayController, "ensure_on") as mock_ensure_on,
                patch.object(monitor_main, "run_cycle") as mock_run_cycle,
            ):
                rc = monitor_main.main()
            assert rc == 1
            mock_ensure_on.assert_not_called()
            mock_run_cycle.assert_not_called()
            captured = capsys.readouterr()
            assert "already running" in captured.err
        finally:
            monitor_main._release_instance_lock(lock1)

        # 解放後は再取得できる
        lock2 = monitor_main._acquire_instance_lock(lock_path)
        assert lock2 is not None
        monitor_main._release_instance_lock(lock2)


def test_maybe_send_daily_report_ignores_ntp_clock_rewind():
    """M-3: NTP 時刻巻き戻し (today < report_date) 時に未来日誤送信・重複送信しないこと。"""
    from datetime import date

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()

        report_date = date(2026, 6, 21)
        rewound_today = date(2026, 6, 20)

        new_date = monitor_main._maybe_send_daily_report(
            cfg, jlog, notifier, report_date, rewound_today
        )
        assert new_date == report_date
        notifier.send.assert_not_called()
        assert not Path(cfg.logging.events_path).exists()


def test_daily_report_delivery_failure_retried_on_startup():
    """M-3: notifier.send() が False を返した場合は delivered=False で記録され、
    再起動時の _check_missed_daily_report_on_startup で補完再送されること。"""
    from datetime import date, time as dtime

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        events_path = Path(cfg.logging.events_path)
        yesterday = date(2026, 6, 20)
        today = date(2026, 6, 21)

        events_path.write_text(
            json.dumps({
                "timestamp": "2026-06-20T23:55:00+09:00",
                "event": "ping_cycle",
                "router_ok": True,
                "external_ok": True,
            }) + "\n",
            encoding="utf-8",
        )

        # 1回目: 送信失敗 (False)
        notifier_fail = MagicMock()
        notifier_fail.send.return_value = False
        monitor_main._maybe_send_daily_report(
            cfg, jlog, notifier_fail, yesterday, today, now_time=dtime(8, 0)
        )
        assert notifier_fail.send.call_count == 1
        entries = [json.loads(l) for l in events_path.read_text(encoding="utf-8").splitlines()]
        report_entries = [e for e in entries if e["event"] == "daily_stability_report"]
        assert len(report_entries) == 1
        assert report_entries[0]["delivered"] is False

        # 再起動時補完: delivered=False のため未達とみなして再送する
        notifier_ok = MagicMock()
        notifier_ok.send.return_value = True
        monitor_main._check_missed_daily_report_on_startup(
            cfg, jlog, notifier_ok, today, now_time=dtime(8, 5)
        )
        assert notifier_ok.send.call_count == 1

        # delivered=True が記録された後は二重送信しない
        monitor_main._check_missed_daily_report_on_startup(
            cfg, jlog, notifier_ok, today, now_time=dtime(8, 10)
        )
        assert notifier_ok.send.call_count == 1


def test_check_missed_daily_report_handles_ntp_out_of_order_and_utc_tz():
    """M-3: UTC タイムスタンプのローカル TZ 正規化と、単発の過去日付行（NTP 同期前 1970 年等）で
    即 break しない連続過去日付ガードが機能すること。"""
    from datetime import date, datetime, time as dtime, timezone

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.interval_seconds = 1  # 動的 max_scan が 20000 超に拡張されるケースも兼ねる
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()
        notifier.send.return_value = True

        today = date(2026, 6, 21)
        yesterday_local = datetime.combine(date(2026, 6, 20), dtime(0, 30)).astimezone()
        yesterday_utc_str = yesterday_local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        today_local_str = datetime.combine(today, dtime(0, 5)).astimezone().isoformat()

        # 時系列: 昨日の ping (UTC表記) -> 単発の 1970 年行 (NTP 未同期混入) -> 今日の起動行
        Path(cfg.logging.events_path).write_text(
            "\n".join([
                json.dumps({"timestamp": yesterday_utc_str, "event": "ping_cycle", "router_ok": True, "external_ok": True}),
                json.dumps({"timestamp": "1970-01-01T00:00:10+00:00", "event": "ping_cycle", "router_ok": False, "external_ok": False}),
                json.dumps({"timestamp": today_local_str, "event": "monitor_started"}),
            ]) + "\n",
            encoding="utf-8",
        )

        monitor_main._check_missed_daily_report_on_startup(
            cfg, jlog, notifier, today, now_time=dtime(8, 30)
        )
        assert notifier.send.call_count == 1


def test_daily_report_error_and_cycle_error_include_error_details():
    """M-14: daily_report_error および cycle_error ログに error_type と error が記録されること。"""
    from datetime import date, time as dtime

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()

        with patch.object(monitor_main, "get_daily_ping_stats", side_effect=RuntimeError("io boom")):
            monitor_main._maybe_send_daily_report(
                cfg, jlog, notifier, date(2026, 6, 20), date(2026, 6, 21), now_time=dtime(8, 0)
            )

        entries = [
            json.loads(line)
            for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        err_entry = next(e for e in entries if e["event"] == "daily_report_error")
        assert err_entry["error_type"] == "RuntimeError"
        assert "io boom" in err_entry["error"]

        # main() の cycle_error でも error_type / error が記録されること
        def failing_run_cycle(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            if stop_event is not None:
                stop_event.set()
            raise ValueError("cycle boom")

        with (
            patch("sys.argv", ["main.py"]),
            patch.object(monitor_main, "load_config", return_value=cfg),
            patch.object(monitor_main.RelayController, "ensure_on"),
            patch.object(monitor_main, "run_cycle", side_effect=failing_run_cycle),
            patch.object(monitor_main.signal, "signal"),
        ):
            rc = monitor_main.main()

        assert rc == 0
        entries2 = [
            json.loads(line)
            for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        cycle_err = next(e for e in entries2 if e["event"] == "cycle_error")
        assert cycle_err["error_type"] == "ValueError"
        assert "cycle boom" in cycle_err["error"]


# -- Phase 4B: H-13, H-15, H-17, M-9, L-7 ----------------------------------

def test_compute_next_wait_prevents_drift_and_burst():
    """H-13: 正常時はドリフトなし待機、大幅遅延時は現在時刻基準へ追従して連続バーストを防ぐこと。"""
    # 開始 t=100, interval=30 -> next_tick=130、処理2秒で t=102
    wait_sec, next_tick = monitor_main._compute_next_wait(130.0, 102.0, 30.0)
    assert wait_sec == 28.0
    assert next_tick == 160.0

    # 大幅遅延 (電源サイクル等で t=198 > next_tick=160): wait=0 だが次周期は now+30=228 にリセット
    wait_sec2, next_tick2 = monitor_main._compute_next_wait(160.0, 198.0, 30.0)
    assert wait_sec2 == 0.0
    assert next_tick2 == 228.0


def test_syslog_mirror_filters_ping_cycle_and_uses_appropriate_levels(caplog):
    """H-17: ping_cycle は syslog へミラーせず、エラー・警告・情報イベントが適切なレベルで出力されること。"""
    import logging

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(
            cfg.logging.events_path,
            cfg.logging.reboots_path,
            state_events_path=cfg.logging.state_events_path,
        )
        monitor_main._attach_syslog_mirror(jlog)

        with caplog.at_level(logging.DEBUG, logger="router_monitor"):
            jlog.log_event("ping_cycle", router_ok=True, external_ok=True)
            jlog.log_event("router_down_confirmed", fail_count=6)
            jlog.log_event("relay_stuck_off_detected", error="timeout")
            jlog.log_event("failure_session_closed", total_retries=1)

        records = [(r.levelno, r.getMessage()) for r in caplog.records]
        assert not any("ping_cycle" in msg for _, msg in records)
        assert any(lvl == logging.WARNING and "router_down_confirmed" in msg for lvl, msg in records)
        assert any(lvl == logging.ERROR and "relay_stuck_off_detected" in msg for lvl, msg in records)
        assert any(lvl == logging.INFO and "failure_session_closed" in msg for lvl, msg in records)


def test_maybe_send_daily_report_waits_for_daily_report_time():
    """H-15: 日付が変わっても daily_report_time (既定 08:00) に達するまでは送信しないこと。"""
    from datetime import date, time as dtime

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.notify.daily_report_time = "08:00"
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()
        notifier.send.return_value = True

        d1 = date(2026, 6, 20)
        d2 = date(2026, 6, 21)

        # 00:05 や 07:59 はまだ送信せず report_date (d1) を維持
        assert monitor_main._maybe_send_daily_report(
            cfg, jlog, notifier, d1, d2, now_time=dtime(0, 5)
        ) == d1
        assert monitor_main._maybe_send_daily_report(
            cfg, jlog, notifier, d1, d2, now_time=dtime(7, 59)
        ) == d1
        notifier.send.assert_not_called()

        # 08:00 に到達したら送信して d2 を返す
        assert monitor_main._maybe_send_daily_report(
            cfg, jlog, notifier, d1, d2, now_time=dtime(8, 0)
        ) == d2
        assert notifier.send.call_count == 1


def test_check_missed_daily_report_single_pass_and_respects_daily_report_time():
    """H-15 / L-7: 起動時補完は 1 パス走査で集計して get_daily_ping_stats を再呼出せず、
    かつ daily_report_time より前に起動した場合は保留し yesterday_date を返すこと。"""
    from datetime import date, time as dtime

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.notify.daily_report_time = "08:00"
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()
        notifier.send.return_value = True

        yesterday = date(2026, 6, 20)
        today = date(2026, 6, 21)
        Path(cfg.logging.events_path).write_text(
            "\n".join([
                json.dumps({"timestamp": "2026-06-20T10:00:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": True}),
                json.dumps({"timestamp": "2026-06-20T10:01:00+09:00", "event": "ping_cycle", "router_ok": False, "external_ok": False}),
                json.dumps({"timestamp": "2026-06-20T10:02:00+09:00", "event": "ping_cycle", "router_ok": True, "external_ok": False}),
            ]) + "\n",
            encoding="utf-8",
        )

        # 02:00 起動時は送信せず yesterday を返す（08:00 到達時にメインループから送信可能）
        returned_early = monitor_main._check_missed_daily_report_on_startup(
            cfg, jlog, notifier, today, now_time=dtime(2, 0)
        )
        assert returned_early == yesterday
        notifier.send.assert_not_called()

        # 08:30 起動時は 1 パス走査で集計し、get_daily_ping_stats を再実行せずに送信する
        with patch.object(
            monitor_main,
            "get_daily_ping_stats",
            side_effect=AssertionError("must not rescan events.jsonl"),
        ):
            returned_after = monitor_main._check_missed_daily_report_on_startup(
                cfg, jlog, notifier, today, now_time=dtime(8, 30)
            )
        assert returned_after == today
        assert notifier.send.call_count == 1
        sent_msg = notifier.send.call_args[0][0]
        assert "監視: 3回" in sent_msg
        assert "ルーター応答失敗: 1回" in sent_msg
        assert "外部疎通失敗: 2回" in sent_msg


def test_online_aware_notifier_adapter_defers_normal_when_offline_and_sends_urgent():
    """H-13/H-15: 外部不通時は通常通知を defer_if_offline=True, online=False で保留し、
    urgent=True / force=True は即時送信試行すること。"""
    notifier = MagicMock()
    notifier.send.return_value = True
    adapter = monitor_main._OnlineAwareNotifierAdapter(notifier)

    adapter.online = False
    adapter("normal msg")
    notifier.send.assert_called_with(
        "normal msg",
        force=False,
        urgent=False,
        defer_if_offline=True,
        online=False,
    )

    adapter("urgent msg", urgent=True)
    notifier.send.assert_called_with(
        "urgent msg",
        force=False,
        urgent=True,
        defer_if_offline=False,
        online=False,
    )

    adapter.online = True
    adapter("online msg")
    notifier.send.assert_called_with(
        "online msg",
        force=False,
        urgent=False,
        defer_if_offline=True,
        online=True,
    )


def test_main_wires_state_events_log_level_and_closes_resources():
    """H-17/M-9: --log-level、state_events_path、upstream_reboot_after_seconds_limited、
    および終了時の relay.close() / notifier.close() が正しく配線されること。"""
    import logging

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.thresholds.upstream_reboot_after_seconds = 600
        cfg.thresholds.upstream_reboot_after_seconds_limited = 180
        captured = {}

        def fake_run_cycle(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            captured["state_events_path"] = jlog.state_events_path
            captured["upstream_limited"] = upstream_sm.upstream_reboot_after_seconds_limited
            captured["notify_adapter"] = router_sm.notify
            if stop_event is not None:
                stop_event.set()

        orig_level = monitor_main.syslog.level
        try:
            with (
                patch("sys.argv", ["main.py", "--log-level", "DEBUG"]),
                patch.object(monitor_main, "load_config", return_value=cfg),
                patch.object(monitor_main.RelayController, "ensure_on"),
                patch.object(monitor_main.RelayController, "close") as mock_relay_close,
                patch.object(monitor_main.Notifier, "close") as mock_notifier_close,
                patch.object(monitor_main, "run_cycle", side_effect=fake_run_cycle),
                patch.object(monitor_main.signal, "signal"),
            ):
                rc = monitor_main.main()

            assert rc == 0
            assert monitor_main.syslog.level == logging.DEBUG
            assert captured["state_events_path"] == Path(cfg.logging.events_path).with_name("state_events.jsonl")
            assert captured["upstream_limited"] == 180
            assert isinstance(captured["notify_adapter"], monitor_main._OnlineAwareNotifierAdapter)
            mock_relay_close.assert_called_once()
            mock_notifier_close.assert_called_once()
        finally:
            monitor_main.syslog.setLevel(orig_level)
            logging.getLogger().setLevel(orig_level)


# -- Phase 5B: インポート副作用なし・電源サイクル/ARP経路・main() ライフサイクル --

def test_importing_main_does_not_call_logging_basic_config():
    """M-16: main モジュールをインポートしても logging.basicConfig() が呼ばれないこと。"""
    import importlib

    with patch("logging.basicConfig") as mock_basic_config:
        importlib.reload(monitor_main)
    mock_basic_config.assert_not_called()


def test_run_cycle_executes_power_cycle_logs_reboot_and_arp_diagnostics():
    """H-23/L-8: run_cycle() が ARP 診断・ping_cycle 診断情報・電源サイクル実行・reboots.jsonl 記録を行うこと。"""
    from router_monitor.state_machines.router_sm import RouterStateMachine
    from router_monitor.state_machines.upstream_sm import UpstreamStateMachine

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.thresholds.fail_threshold = 1
        cfg.arp.enabled = True
        cfg.arp.interface = "eth0"
        jlog = JsonlLogger(
            cfg.logging.events_path,
            cfg.logging.reboots_path,
            state_events_path=cfg.logging.state_events_path,
        )

        relay = MagicMock()
        notified = []
        router_sm = RouterStateMachine.from_config(
            cfg,
            relay=relay,
            logger=jlog.as_logger_fn(),
            notifier=lambda msg, **kw: notified.append(msg),
        )
        upstream_sm = UpstreamStateMachine.from_config(
            cfg,
            logger=jlog.as_logger_fn(),
            notifier=lambda msg, **kw: notified.append(msg),
        )

        all_down = {
            "192.168.0.1": (False, None),
            "1.1.1.1": (False, None),
            "8.8.8.8": (False, None),
        }

        # 1サイクル目: DOWN 確定 + ARP 診断ログ + ping_cycle の fail_count / post-tick router_state
        with (
            patch.object(monitor_main, "ping_targets_parallel", return_value=all_down),
            patch.object(monitor_main, "arp_check", return_value=False) as mock_arp,
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        mock_arp.assert_called_once_with("192.168.0.1", "eth0")
        assert router_sm.state == RouterState.DOWN

        # 2サイクル目: DOWN -> POWER_CYCLE_REQUEST -> perform_power_cycle() -> reboots.jsonl 記録
        with (
            patch.object(monitor_main, "ping_targets_parallel", return_value=all_down),
            patch.object(monitor_main, "arp_check", return_value=False),
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        relay.power_cycle.assert_called_once_with(off_duration=30)
        assert router_sm.state == RouterState.POWER_CYCLE_WAIT
        reboots = [
            json.loads(line)
            for line in Path(cfg.logging.reboots_path).read_text(encoding="utf-8").splitlines()
        ]
        assert len(reboots) == 1
        assert reboots[0]["attempt"] == 1
        assert reboots[0]["reason"] == "router_unresponsive"
        assert any("ルーターを再起動しました" in m for m in notified)

        events = [
            json.loads(line)
            for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["event"] == "arp_diagnostic" and e["result"] is False for e in events)
        ping_events = [e for e in events if e["event"] == "ping_cycle"]
        assert ping_events[0]["router_state"] == RouterState.DOWN.value
        assert ping_events[0]["fail_count"] == 1
        assert ping_events[0]["external_host"] is None


def test_run_cycle_records_external_host_and_skips_arp_when_router_ok():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(
            Path(tmp),
            ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1", "8.8.8.8"]),
        )
        cfg.arp.enabled = True
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        router_sm.fail_count = 0

        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (True, 1.0),
                    "1.1.1.1": (False, None),
                    "8.8.8.8": (True, 13.5),
                },
            ),
            patch.object(monitor_main, "arp_check") as mock_arp,
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        mock_arp.assert_not_called()
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["external_host"] == "8.8.8.8"
        assert entry["fail_count"] == 0


def test_main_cli_contract_config_error_and_signal_shutdown_with_daily_report(capsys):
    """L-8/H-23: main(argv=...) の設定エラー時 stderr + exit 1、起動時 ensure_on 成功、
    シグナル停止および日次レポート送信ループを検証する。"""
    from datetime import datetime

    # 設定エラー -> stderr 出力 + 終了コード 1
    with patch.object(monitor_main, "load_config", side_effect=FileNotFoundError("missing config.yaml")):
        rc_err = monitor_main.main(["--config", "missing.yaml"])
    assert rc_err == 1
    assert "config error" in capsys.readouterr().err

    # 正常起動 -> ensure_on 成功 (relay_stuck_off=False) -> 日次レポート送信 -> シグナル停止 -> exit 0
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.notify.daily_report_time = "08:00"
        registered_handlers = {}
        observed = {}

        def fake_signal(sig, handler):
            registered_handlers[sig] = handler

        fake_now_values = [
            datetime(2026, 6, 20, 23, 59, 0).astimezone(),  # startup_now
            datetime(2026, 6, 20, 23, 59, 0).astimezone(),  # startup tzinfo lookup
            datetime(2026, 6, 21, 8, 1, 0).astimezone(),   # loop iteration 1 -> triggers daily report
        ]

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fake_now_values.pop(0) if len(fake_now_values) > 1 else fake_now_values[0]

        def fake_run_cycle(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            observed["relay_stuck_off"] = router_sm.relay_stuck_off
            # SIGTERM ハンドラを模擬発火してメインループを安全停止
            registered_handlers[signal.SIGTERM](signal.SIGTERM, None)

        with (
            patch.object(monitor_main, "load_config", return_value=cfg),
            patch.object(monitor_main, "datetime", FakeDateTime),
            patch.object(monitor_main.RelayController, "ensure_on", return_value=True),
            patch.object(monitor_main.Notifier, "send", return_value=True) as mock_send,
            patch.object(monitor_main, "run_cycle", side_effect=fake_run_cycle),
            patch.object(monitor_main.signal, "signal", side_effect=fake_signal),
        ):
            rc_ok = monitor_main.main([])

        assert rc_ok == 0
        assert observed["relay_stuck_off"] is False
        assert mock_send.call_count == 1
        assert "2026/06/20" in mock_send.call_args[0][0]
        events = [
            json.loads(line)
            for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["event"] == "monitor_started" for e in events)
        assert any(e["event"] == "monitor_stopped" for e in events)


# -- PARTIAL 解消: H-4 原子的状態永続化 (0600) & H-14 日次レポート統計キー ----

def test_persisted_state_atomic_save_0600_and_restore_on_startup():
    """H-4: .router_state.json へ 0600 権限で原子的保存し、再起動後の main() 起動時に
    retry_count / _session_start_time / relay_stuck_off / last_reboot_time を復元すること。"""
    import time as time_mod
    from router_monitor.state_machines.router_sm import RouterStateMachine

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        state_path = monitor_main._state_file_path(cfg)
        now_epoch = time_mod.time()

        sm_prev = RouterStateMachine.from_config(cfg)
        sm_prev.state = RouterState.FAILED
        sm_prev.retry_count = 2
        sm_prev.relay_fail_count = 1
        sm_prev.relay_stuck_off = True
        sm_prev.last_reboot_time = sm_prev.clock() - 60.0
        sm_prev._session_start_time = sm_prev.clock() - 120.0

        assert monitor_main._save_persisted_state(state_path, sm_prev, now_epoch=now_epoch) is True
        assert state_path.is_file()
        if os.name == "posix":
            assert (state_path.stat().st_mode & 0o777) == 0o600

        # 再起動後の main() 起動で状態が自動復元されること
        captured = {}

        def fake_run_cycle(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            captured["state"] = router_sm.state
            captured["retry_count"] = router_sm.retry_count
            captured["relay_fail_count"] = router_sm.relay_fail_count
            captured["relay_stuck_off"] = router_sm.relay_stuck_off
            captured["can_reboot"] = router_sm._can_reboot()
            captured["session_start_time"] = router_sm._session_start_time
            if stop_event is not None:
                stop_event.set()

        with (
            patch.object(monitor_main, "load_config", return_value=cfg),
            patch.object(monitor_main.RelayController, "ensure_on", return_value=True),
            patch.object(monitor_main, "run_cycle", side_effect=fake_run_cycle),
            patch.object(monitor_main.signal, "signal"),
        ):
            rc = monitor_main.main([])

        assert rc == 0
        assert captured["state"] == RouterState.FAILED
        assert captured["retry_count"] == 2
        assert captured["relay_fail_count"] == 1
        assert captured["relay_stuck_off"] is True
        assert captured["can_reboot"] is False
        assert captured["session_start_time"] is not None


def test_daily_stability_report_logs_full_stats_fields_for_o1_lookup():
    """H-14 連携: daily_stability_report に report_date と全統計キーが記録され、
    state_events.jsonl からも参照できること。"""
    from datetime import date, time as dtime

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(
            cfg.logging.events_path,
            cfg.logging.reboots_path,
            state_events_path=cfg.logging.state_events_path,
        )
        notifier = MagicMock()
        notifier.send.return_value = True

        ping_stats = {"total_cycles": 100, "router_false": 2, "external_false": 5}
        monitor_main._maybe_send_daily_report(
            cfg,
            jlog,
            notifier,
            date(2026, 6, 20),
            date(2026, 6, 21),
            now_time=dtime(8, 0),
            precomputed_ping_stats=ping_stats,
        )

        state_entries = [
            json.loads(line)
            for line in Path(cfg.logging.state_events_path).read_text(encoding="utf-8").splitlines()
        ]
        rep = next(e for e in state_entries if e["event"] == "daily_stability_report")
        assert rep["date"] == "2026-06-20"
        assert rep["report_date"] == "2026-06-20"
        assert rep["delivered"] is True
        assert rep["total_cycles"] == 100
        assert rep["router_ok"] == 98
        assert rep["router_fail"] == 2
        assert rep["router_false"] == 2
        assert rep["external_ok"] == 95
        assert rep["external_fail"] == 5
        assert rep["external_false"] == 5
        assert rep["router_success_rate"] == 98.0
        assert rep["external_success_rate"] == 95.0





