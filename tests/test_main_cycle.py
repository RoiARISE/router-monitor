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
    from datetime import date
    from datetime import time as dtime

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
        entries = [json.loads(line) for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()]
        assert any(e["event"] == "daily_report_error" for e in entries)


def test_check_missed_daily_report_on_startup():
    from datetime import date
    from datetime import time as dtime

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
    """relay_stuck_off=True のとき run_cycle 先頭で ensure_on リカバリを試行し、
    未復旧の間も Ping 監視自体は止めずに power_cycle だけをブロックすること。"""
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

        # 1サイクル目: ensure_on 失敗しても Ping 監視は継続し、router_ok=False なら stuck_off 維持・power_cycle ブロック
        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (False, None),
                    "1.1.1.1": (False, None),
                    "8.8.8.8": (False, None),
                },
            ) as mock_ping,
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert router_sm.relay_stuck_off is True
        assert relay.ensure_on.call_count == 1
        relay.power_cycle.assert_not_called()
        assert mock_ping.called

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
    """起動時の relay.ensure_on() が失敗した場合:
    - 前回 power_cycle_in_flight=True で落ちていた + ルーター無応答 -> relay_stuck_off=True + 緊急通知
    - 平常再起動/復電の起動待ち（in_flight=False, stuck_off=False）+ ルーター無応答 -> 偽緊急通知を出さず pending_check 記録
    - ルーターが応答していれば（単なる HA 起動遅延）-> relay_stuck_off=False で router_alive 記録
    """
    from router_monitor.state_machines.router_sm import RouterStateMachine

    # ケース1: 前回電源サイクル実行中に異常終了した状態 (power_cycle_in_flight=True) + ルーター無応答
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        sm_prev = RouterStateMachine.from_config(cfg)
        sm_prev.power_cycle_in_flight = True
        monitor_main._save_persisted_state(monitor_main._state_file_path(cfg), sm_prev)
        captured = {}

        def fake_run_cycle(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            captured["relay_stuck_off"] = router_sm.relay_stuck_off
            if stop_event is not None:
                stop_event.set()

        with (
            patch("sys.argv", ["main.py"]),
            patch.object(monitor_main, "load_config", return_value=cfg),
            patch.object(monitor_main.RelayController, "ensure_on", side_effect=RuntimeError("HA booting")),
            patch.object(monitor_main, "ping_with_rtt", return_value=(False, None)),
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

    # ケース2: 平常再起動/停電復電直後 (in_flight=False) で HA・ルーター双方まだ起動中
    with tempfile.TemporaryDirectory() as tmp_pend:
        cfg_p = make_config(Path(tmp_pend))
        captured_p = {}

        def fake_run_cycle_p(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            captured_p["relay_stuck_off"] = router_sm.relay_stuck_off
            if stop_event is not None:
                stop_event.set()

        with (
            patch("sys.argv", ["main.py"]),
            patch.object(monitor_main, "load_config", return_value=cfg_p),
            patch.object(monitor_main.RelayController, "ensure_on", side_effect=RuntimeError("HA booting")),
            patch.object(monitor_main, "ping_with_rtt", return_value=(False, None)),
            patch.object(monitor_main, "run_cycle", side_effect=fake_run_cycle_p),
            patch.object(monitor_main.signal, "signal"),
        ):
            rc_p = monitor_main.main()

        assert rc_p == 0
        assert captured_p.get("relay_stuck_off") is False
        entries_p = [
            json.loads(line)
            for line in Path(cfg_p.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["event"] == "startup_ensure_on_failed_pending_check" for e in entries_p)

    # ケース3: ルーターは応答している（HA のみ一時不通）
    with tempfile.TemporaryDirectory() as tmp2:
        cfg2 = make_config(Path(tmp2))
        captured2 = {}

        def fake_run_cycle2(config, router_sm, upstream_sm, jlog, notifier=None, stop_event=None):
            captured2["relay_stuck_off"] = router_sm.relay_stuck_off
            if stop_event is not None:
                stop_event.set()

        with (
            patch("sys.argv", ["main.py"]),
            patch.object(monitor_main, "load_config", return_value=cfg2),
            patch.object(monitor_main.RelayController, "ensure_on", side_effect=RuntimeError("HA booting")),
            patch.object(monitor_main, "ping_with_rtt", return_value=(True, 1.2)),
            patch.object(monitor_main, "run_cycle", side_effect=fake_run_cycle2),
            patch.object(monitor_main.signal, "signal"),
        ):
            rc2 = monitor_main.main()

        assert rc2 == 0
        assert captured2.get("relay_stuck_off") is False
        entries2 = [
            json.loads(line)
            for line in Path(cfg2.logging.events_path).read_text(encoding="utf-8").splitlines()
        ]
        assert any(e["event"] == "startup_ensure_on_failed_router_alive" for e in entries2)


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
    from datetime import date
    from datetime import time as dtime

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
        entries = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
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
    from datetime import date, datetime, timezone
    from datetime import time as dtime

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
    from datetime import date
    from datetime import time as dtime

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
    from datetime import date
    from datetime import time as dtime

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
    from datetime import date
    from datetime import time as dtime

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
        # 起動時 relay.ensure_on() が成功したため永続化されていた relay_stuck_off は解消されること
        assert captured["relay_stuck_off"] is False
        assert captured["can_reboot"] is False
        assert captured["session_start_time"] is not None


def test_daily_stability_report_logs_full_stats_fields_for_o1_lookup():
    """H-14 連携: daily_stability_report に report_date と全統計キーが記録され、
    state_events.jsonl からも参照できること。"""
    from datetime import date
    from datetime import time as dtime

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


def test_run_cycle_multipacket_and_ipv6_stores_batch_and_partial_loss_is_ok():
    from router_monitor.config import IcmpQualityConfig, QualityMonitorConfig
    from router_monitor.probes import ProbeResult
    from router_monitor.storage import SqliteStore

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = make_config(
            tmp_path,
            ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
            quality_monitor=QualityMonitorConfig(
                icmp=IcmpQualityConfig(count=4, interval_ms=200, external_v6=["2606:4700:4700::1111"])
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()

        detailed_map = {
            ("icmp_router", "192.168.0.1"): ProbeResult(
                probe_type="icmp_router",
                target="192.168.0.1",
                ok=True,
                latency_ms=1.2,
                rtt_min_ms=0.8,
                rtt_max_ms=1.8,
                jitter_ms=0.4,
                loss_pct=25.0,
                transmitted=4,
                received=3,
                ts=1700000000.0,
            ),
            ("icmp_v4", "1.1.1.1"): ProbeResult(
                probe_type="icmp_v4",
                target="1.1.1.1",
                ok=True,
                latency_ms=11.0,
                rtt_min_ms=10.0,
                rtt_max_ms=12.0,
                jitter_ms=0.9,
                loss_pct=0.0,
                transmitted=4,
                received=4,
                ts=1700000000.0,
            ),
            ("icmp_v6", "2606:4700:4700::1111"): ProbeResult(
                probe_type="icmp_v6",
                target="2606:4700:4700::1111",
                ok=False,
                loss_pct=100.0,
                transmitted=4,
                received=0,
                error="100% packet loss",
                ts=1700000000.0,
            ),
        }

        with SqliteStore(tmp_path / "monitor.db") as store:
            with (
                patch.object(monitor_main, "ping_targets_parallel") as mock_legacy,
                patch.object(monitor_main, "ping_targets_detailed", return_value=detailed_map) as mock_det,
                patch.object(monitor_main, "nm_connectivity", return_value="full"),
                patch.object(monitor_main, "bluetooth_powered", return_value=True),
            ):
                monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, store=store)

            mock_legacy.assert_not_called()
            mock_det.assert_called_once()
            # Partial loss (25%) is still ok=True -> state machines see True, True (no reboot trigger)
            router_sm.tick.assert_called_once_with(True, True, connectivity=None)
            upstream_sm.tick.assert_called_once_with(True, True, nm_connectivity=None)

            samples = { (s["probe_type"], s["target"]): s for s in store.get_latest_samples() }
            assert len(samples) == 3
            assert samples[("icmp_router", "192.168.0.1")]["loss_pct"] == 25.0
            assert samples[("icmp_router", "192.168.0.1")]["jitter_ms"] == 0.4
            assert samples[("icmp_router", "192.168.0.1")]["ok"] == 1
            assert samples[("icmp_v6", "2606:4700:4700::1111")]["ok"] == 0
            assert samples[("icmp_v6", "2606:4700:4700::1111")]["loss_pct"] == 100.0

        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["router_loss_pct"] == 25.0
        assert entry["router_jitter_ms"] == 0.4
        assert entry["external_loss_pct"] == 0.0
        assert entry["external_v6_ok"] is False
        assert entry["external_v6_loss_pct"] == 100.0


def test_run_cycle_records_reboot_to_both_jsonl_and_sqlite():
    from router_monitor.storage import SqliteStore

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = make_config(tmp_path)
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        router_sm.awaiting_power_cycle = True
        router_sm.reboot_reason = "router_down"
        router_sm.retry_count = 1
        router_sm.perform_power_cycle.return_value = True

        with SqliteStore(tmp_path / "monitor.db") as store:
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
                monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, store=store)

            reboots_db = store.get_reboots()
            assert len(reboots_db) == 1
            assert reboots_db[0]["reason"] == "router_down"
            assert reboots_db[0]["attempt"] == 1
            assert len(store.get_latest_samples()) == 2

        reboots_jsonl = [
            json.loads(line)
            for line in Path(cfg.logging.reboots_path).read_text(encoding="utf-8").splitlines()
        ]
        assert len(reboots_jsonl) == 1
        assert reboots_jsonl[0]["reason"] == "router_down"


def test_run_cycle_survives_sqlite_store_failure():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        bad_store = MagicMock()
        bad_store.record_cycle_batch.side_effect = RuntimeError("disk full")

        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={
                    "192.168.0.1": (True, 1.0),
                    "1.1.1.1": (True, 10.0),
                    "8.8.8.8": (True, 12.0),
                },
            ),
            patch.object(monitor_main, "nm_connectivity", return_value="full"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, store=bad_store)

        bad_store.record_cycle_batch.assert_called_once()
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["event"] == "ping_cycle"


def test_attach_syslog_mirror_forwards_non_ping_events_to_sqlite():
    from router_monitor.storage import SqliteStore

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = make_config(tmp_path)
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        with SqliteStore(tmp_path / "monitor.db") as store:
            monitor_main._attach_syslog_mirror(jlog, store=store)
            jlog.log_event("ping_cycle", router_ok=True)
            jlog.log_event("router_down_confirmed", fail_count=3)

            events = store.get_events()
            assert len(events) == 1
            assert events[0]["event"] == "router_down_confirmed"


def test_build_quality_scheduler_returns_none_when_all_disabled():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        assert monitor_main.build_quality_scheduler(cfg, None, jlog) is None


def test_build_quality_scheduler_persists_dns_http_and_wan_ip():
    from router_monitor.config import (
        DnsQualityConfig,
        HttpQualityConfig,
        HttpTargetConfig,
        QualityMonitorConfig,
        WanIpQualityConfig,
    )
    from router_monitor.probes import ProbeResult
    from router_monitor.storage import SqliteStore

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = make_config(
            tmp_path,
            quality_monitor=QualityMonitorConfig(
                dns=DnsQualityConfig(enabled=True, interval_seconds=60, external_servers=["1.1.1.1"]),
                http=HttpQualityConfig(
                    enabled=True,
                    interval_seconds=60,
                    targets=[
                        HttpTargetConfig(name="Custom204", url="https://example.com/204", expected_status=[204]),
                        HttpTargetConfig(name="Custom201", url="https://example.com/201", expected_status=[201]),
                    ],
                ),
                wan_ip=WanIpQualityConfig(enabled=True, interval_seconds=600, v4_url="https://api.ipify.org", v6_url=""),
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        notifier = MagicMock()

        dns_results = [
            ProbeResult(probe_type="dns_router", target="192.168.0.1", ok=True, latency_ms=2.0),
            ProbeResult(probe_type="dns_ext", target="1.1.1.1", ok=True, latency_ms=10.0),
        ]

        def fake_http_check(url, *, name=None, expected_status=(200, 204), timeout=5.0, probe_type="http"):
            status = 204 if "204" in url else 200
            return ProbeResult(
                probe_type=probe_type,
                target=name or url,
                ok=status in expected_status,
                latency_ms=25.0,
                status_code=status,
            )

        with SqliteStore(tmp_path / "monitor.db") as store:
            sched = monitor_main.build_quality_scheduler(cfg, store, jlog)
            assert sched is not None
            try:
                with (
                    patch.object(
                        monitor_main,
                        "ping_targets_parallel",
                        return_value={"192.168.0.1": (True, 1.0), "1.1.1.1": (True, 10.0)},
                    ),
                    patch.object(monitor_main, "check_dns_targets", return_value=dns_results),
                    patch.object(monitor_main, "http_check", side_effect=fake_http_check),
                    patch.object(monitor_main, "check_wan_ips", return_value={4: ("203.0.113.10", None)}),
                    patch.object(monitor_main, "bluetooth_powered", return_value=True),
                ):
                    monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier, store=store, scheduler=sched)

                samples = {(s["probe_type"], s["target"]): s for s in store.get_latest_samples()}
                assert samples[("dns_router", "192.168.0.1")]["ok"] == 1
                assert samples[("dns_ext", "1.1.1.1")]["ok"] == 1
                assert samples[("http", "Custom204")]["ok"] == 1
                assert samples[("http", "Custom201")]["ok"] == 0  # 200 not in [201]

                wan_hist = store.get_wan_ip_history()
                assert len(wan_hist) == 1
                assert wan_hist[0]["ip_address"] == "203.0.113.10"

                # Baseline WAN IP must NOT emit wan_ip_changed
                events = [json.loads(line) for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()]
                assert [e for e in events if e["event"] == "wan_ip_changed"] == []

                # Subsequent WAN IP change DOES emit wan_ip_changed with no immediate notification
                wan_task = sched.get_task("wan_ip")
                assert wan_task is not None
                wan_task.next_run = 0.0
                with (
                    patch.object(
                        monitor_main,
                        "ping_targets_parallel",
                        return_value={"192.168.0.1": (True, 1.0), "1.1.1.1": (True, 10.0)},
                    ),
                    patch.object(monitor_main, "check_wan_ips", return_value={4: ("203.0.113.11", None)}),
                    patch.object(monitor_main, "bluetooth_powered", return_value=True),
                ):
                    monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier, store=store, scheduler=sched)
            finally:
                sched.close()

        events = [json.loads(line) for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()]
        wan_events = [e for e in events if e["event"] == "wan_ip_changed"]
        assert len(wan_events) == 1
        assert wan_events[0]["ip_address"] == "203.0.113.11"
        assert wan_events[0]["previous_ip"] == "203.0.113.10"
        notifier.send.assert_not_called()


def test_build_quality_scheduler_wan_ip_v6_ignores_same_64_and_detects_prefix_change():
    from router_monitor.config import QualityMonitorConfig, WanIpQualityConfig
    from router_monitor.storage import SqliteStore

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = make_config(
            tmp_path,
            quality_monitor=QualityMonitorConfig(
                wan_ip=WanIpQualityConfig(
                    enabled=True,
                    interval_seconds=60,
                    v4_url="",
                    v6_url="https://api6.ipify.org",
                    timeout_seconds=2,
                ),
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        notifier = MagicMock()

        with SqliteStore(tmp_path / "m.db") as store:
            sched = monitor_main.build_quality_scheduler(cfg, store, jlog)
            assert sched is not None
            try:
                with (
                    patch.object(
                        monitor_main,
                        "ping_targets_parallel",
                        return_value={"192.168.0.1": (True, 1.0), "1.1.1.1": (True, 10.0)},
                    ),
                    patch.object(
                        monitor_main,
                        "check_wan_ips",
                        return_value={6: ("2400:4051:2f60:cc00:1111::1", None)},
                    ),
                    patch.object(monitor_main, "bluetooth_powered", return_value=True),
                ):
                    monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier, store=store, scheduler=sched)

                # Same /64 rotation -> no wan_ip_changed
                wan_task = sched.get_task("wan_ip")
                assert wan_task is not None
                wan_task.next_run = 0.0
                with (
                    patch.object(
                        monitor_main,
                        "ping_targets_parallel",
                        return_value={"192.168.0.1": (True, 1.0), "1.1.1.1": (True, 10.0)},
                    ),
                    patch.object(
                        monitor_main,
                        "check_wan_ips",
                        return_value={6: ("2400:4051:2f60:cc00:2222::2", None)},
                    ),
                    patch.object(monitor_main, "bluetooth_powered", return_value=True),
                ):
                    monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier, store=store, scheduler=sched)

                # Different /64 prefix -> emits wan_ip_changed with previous_ip anchored
                wan_task.next_run = 0.0
                with (
                    patch.object(
                        monitor_main,
                        "ping_targets_parallel",
                        return_value={"192.168.0.1": (True, 1.0), "1.1.1.1": (True, 10.0)},
                    ),
                    patch.object(
                        monitor_main,
                        "check_wan_ips",
                        return_value={6: ("2400:4051:2f60:cc01::9", None)},
                    ),
                    patch.object(monitor_main, "bluetooth_powered", return_value=True),
                ):
                    monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, notifier=notifier, store=store, scheduler=sched)
            finally:
                sched.close()

        events = [json.loads(line) for line in Path(cfg.logging.events_path).read_text(encoding="utf-8").splitlines()]
        wan_events = [e for e in events if e["event"] == "wan_ip_changed"]
        assert len(wan_events) == 1
        assert wan_events[0]["ip_address"] == "2400:4051:2f60:cc01::9"
        # 同一 /64 ローテーション後も現在アドレスは最新値へ更新されるため直前の実アドレスが記録される
        assert wan_events[0]["previous_ip"] == "2400:4051:2f60:cc00:2222::2"


def test_run_cycle_quality_evaluator_alert_and_recover_without_reboot():
    from router_monitor.config import IcmpQualityConfig, QualityMonitorConfig, QualityThresholdsConfig
    from router_monitor.probes import ProbeResult
    from router_monitor.quality import QualityEvaluator
    from router_monitor.storage import SqliteStore

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = make_config(
            tmp_path,
            ping_targets=PingTargets(router_lan_ip="192.168.0.1", external=["1.1.1.1"]),
            quality_monitor=QualityMonitorConfig(
                icmp=IcmpQualityConfig(count=4, interval_ms=200),
                thresholds=QualityThresholdsConfig(consecutive_alert=2, consecutive_recover=2, packet_loss_warn_pct=20.0),
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        notify_msgs = []

        with SqliteStore(tmp_path / "monitor.db") as store:
            qeval = QualityEvaluator.from_config(
                cfg, store=store, logger=jlog.as_logger_fn(), notifier=notify_msgs.append
            )
            bad_map = {
                ("icmp_router", "192.168.0.1"): ProbeResult(
                    probe_type="icmp_router", target="192.168.0.1", ok=True, latency_ms=1.0, loss_pct=0.0
                ),
                ("icmp_v4", "1.1.1.1"): ProbeResult(
                    probe_type="icmp_v4", target="1.1.1.1", ok=True, latency_ms=15.0, loss_pct=50.0
                ),
            }
            good_map = {
                ("icmp_router", "192.168.0.1"): ProbeResult(
                    probe_type="icmp_router", target="192.168.0.1", ok=True, latency_ms=1.0, loss_pct=0.0
                ),
                ("icmp_v4", "1.1.1.1"): ProbeResult(
                    probe_type="icmp_v4", target="1.1.1.1", ok=True, latency_ms=10.0, loss_pct=0.0
                ),
            }

            with (
                patch.object(monitor_main, "ping_targets_detailed", side_effect=[bad_map, bad_map, good_map, good_map]),
                patch.object(monitor_main, "bluetooth_powered", return_value=True),
            ):
                for _ in range(4):
                    monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, store=store, quality_evaluator=qeval)

            router_sm.perform_power_cycle.assert_not_called()
            assert len(notify_msgs) == 2
            assert len(store.get_open_incidents()) == 0
            assert len(store.get_incidents()) == 1


def test_run_cycle_suppresses_quality_alerts_during_outage():
    from router_monitor.config import DnsQualityConfig, QualityMonitorConfig, QualityThresholdsConfig
    from router_monitor.probes import ProbeResult
    from router_monitor.quality import QualityEvaluator

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(
            Path(tmp),
            quality_monitor=QualityMonitorConfig(
                dns=DnsQualityConfig(enabled=True, interval_seconds=60, external_servers=["1.1.1.1"]),
                thresholds=QualityThresholdsConfig(consecutive_alert=1, consecutive_recover=1),
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        router_sm.state = RouterState.DOWN
        notify_msgs = []
        qeval = QualityEvaluator.from_config(cfg, logger=jlog.as_logger_fn(), notifier=notify_msgs.append)
        sched = monitor_main.build_quality_scheduler(
            cfg,
            None,
            jlog,
            quality_evaluator=qeval,
            suppress_fn=lambda: monitor_main._should_suppress_quality(router_sm, upstream_sm),
        )
        assert sched is not None
        try:
            with (
                patch.object(
                    monitor_main,
                    "ping_targets_parallel",
                    return_value={"192.168.0.1": (False, None), "1.1.1.1": (False, None)},
                ),
                patch.object(
                    monitor_main,
                    "check_dns_targets",
                    return_value=[ProbeResult(probe_type="dns_ext", target="1.1.1.1", ok=False, error="timeout")],
                ),
                patch.object(monitor_main, "nm_connectivity", return_value="none"),
                patch.object(monitor_main, "bluetooth_powered", return_value=True),
            ):
                monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, scheduler=sched, quality_evaluator=qeval)
        finally:
            sched.close()

        assert notify_msgs == []


def test_maybe_send_daily_report_includes_quality_stats_when_db_present():
    from datetime import date, datetime, timedelta, timezone
    from datetime import time as dtime

    from router_monitor.config import StorageConfig
    from router_monitor.storage import SqliteStore

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "monitor.db"
        cfg = make_config(tmp_path, storage=StorageConfig(enabled=True, sqlite_path=str(db_path)))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifier = MagicMock()
        notifier.send.return_value = True

        jst = timezone(timedelta(hours=9))
        ts_day = datetime(2026, 6, 20, 12, 0, tzinfo=jst).timestamp()
        with SqliteStore(db_path) as store:
            store.insert_probe_samples(
                [{"ts": ts_day, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": 1, "latency_ms": 14.0, "loss_pct": 0.0}]
            )

        ping_stats = {"total_cycles": 50, "router_false": 0, "external_false": 0}
        monitor_main._maybe_send_daily_report(
            cfg,
            jlog,
            notifier,
            date(2026, 6, 20),
            date(2026, 6, 21),
            now_time=dtime(8, 0),
            precomputed_ping_stats=ping_stats,
        )
        sent_msg = notifier.send.call_args[0][0]
        assert "IPv4品質:" in sent_msg
        assert "14.0ms" in sent_msg


def test_run_cycle_survives_scheduler_failure():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm, upstream_sm = _make_state_machines()
        bad_sched = MagicMock()
        bad_sched.run_due.side_effect = RuntimeError("scheduler boom")

        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={"192.168.0.1": (True, 1.0), "1.1.1.1": (True, 10.0)},
            ),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, scheduler=bad_sched)

        bad_sched.run_due.assert_called_once()
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["event"] == "ping_cycle"


def test_run_cycle_skips_state_machines_on_ping_probe_error():
    from router_monitor.config import IcmpQualityConfig, QualityMonitorConfig
    from router_monitor.probes import ProbeResult

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(
            Path(tmp),
            quality_monitor=QualityMonitorConfig(
                icmp=IcmpQualityConfig(count=4, interval_ms=200),
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm = MagicMock()
        upstream_sm = MagicMock()

        probe_err_results = {
            ("icmp_router", "192.168.0.1"): ProbeResult(
                probe_type="icmp_router",
                target="192.168.0.1",
                ok=False,
                loss_pct=100.0,
                error="'ping' command not found",
                probe_error=True,
            ),
            ("icmp_v4", "1.1.1.1"): ProbeResult(
                probe_type="icmp_v4",
                target="1.1.1.1",
                ok=False,
                loss_pct=100.0,
                error="'ping' command not found",
                probe_error=True,
            ),
        }
        with patch.object(monitor_main, "ping_targets_detailed", return_value=probe_err_results):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        router_sm.tick.assert_not_called()
        upstream_sm.tick.assert_not_called()
        router_sm.execute_power_cycle.assert_not_called()
        router_sm.perform_power_cycle.assert_not_called()
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["event"] == "ping_probe_error"
        assert entry["router_probe_error"] is True
        assert entry["external_probe_error"] is True


def test_main_exits_with_error_when_ping_missing(tmp_path, capsys):
    cfg = make_config(tmp_path)
    with (
        patch.object(monitor_main, "load_config", return_value=cfg),
        patch.object(monitor_main.shutil, "which", return_value=None),
    ):
        rc = monitor_main.main([])

    assert rc == 1
    assert "ping" in capsys.readouterr().err


def test_run_cycle_simple_icmp_path_skips_state_machines_on_oserror():
    from router_monitor.config import IcmpQualityConfig, QualityMonitorConfig

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(
            Path(tmp),
            quality_monitor=QualityMonitorConfig(
                icmp=IcmpQualityConfig(count=1, interval_ms=200, external_v6=[]),
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm = MagicMock()
        upstream_sm = MagicMock()

        with patch("router_monitor.checkers.subprocess.run", side_effect=OSError("fork failed")):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        router_sm.tick.assert_not_called()
        upstream_sm.tick.assert_not_called()
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["event"] == "ping_probe_error"


def test_evaluate_quality_safe_sends_notifications_outside_eval_lock():
    import threading

    from router_monitor.config import QualityThresholdsConfig
    from router_monitor.probes import ProbeResult
    from router_monitor.quality import QualityEvaluator

    lock_was_free_during_notify: list[bool] = []

    def _notifier(msg: str) -> None:
        # 別スレッドから _QUALITY_EVAL_LOCK が即取得できればロック外で通知されている
        acquired_box: list[bool] = []

        def _probe_lock() -> None:
            got = monitor_main._QUALITY_EVAL_LOCK.acquire(blocking=False)
            acquired_box.append(got)
            if got:
                monitor_main._QUALITY_EVAL_LOCK.release()

        t = threading.Thread(target=_probe_lock)
        t.start()
        t.join(timeout=2)
        lock_was_free_during_notify.append(bool(acquired_box and acquired_box[0]))

    ev = QualityEvaluator(
        thresholds=QualityThresholdsConfig(consecutive_alert=1, consecutive_recover=1),
        notifier=_notifier,
    )
    bad = [
        ProbeResult(
            probe_type="icmp_v4",
            target="1.1.1.1",
            ok=False,
            loss_pct=100.0,
        )
    ]
    monitor_main._evaluate_quality_safe(ev, bad, suppress=False, label="icmp")
    assert lock_was_free_during_notify == [True]


def test_parse_iso_datetime_accepts_lowercase_z():
    dt = monitor_main._parse_iso_datetime("2026-12-07T00:00:00z")
    assert dt.year == 2026 and dt.tzinfo is not None


def test_run_cycle_simple_icmp_path_skips_state_machines_on_exit_code_2():
    import subprocess as _sp

    from router_monitor.config import IcmpQualityConfig, QualityMonitorConfig

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(
            Path(tmp),
            quality_monitor=QualityMonitorConfig(
                icmp=IcmpQualityConfig(count=1, interval_ms=200, external_v6=[]),
            ),
        )
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm = MagicMock()
        upstream_sm = MagicMock()
        fake_proc = MagicMock(spec=_sp.CompletedProcess)
        fake_proc.returncode = 2
        fake_proc.stdout = ""
        fake_proc.stderr = "ping: socket: Operation not permitted"

        with patch("router_monitor.checkers.subprocess.run", return_value=fake_proc):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        router_sm.tick.assert_not_called()
        upstream_sm.tick.assert_not_called()
        entry = json.loads(Path(cfg.logging.events_path).read_text(encoding="utf-8").strip())
        assert entry["event"] == "ping_probe_error"










def test_ping_network_unreachable_does_not_freeze_monitoring_and_partial_dns_fail_keeps_running():
    """P0-1: ping exit=2 (Network is unreachable) はプローブ実行不能ではなく通常の疎通失敗として
    ルーター障害カウントが進み、冗長外部ホストの 1 件だけ DNS 失敗しても他ホスト成功で継続すること。"""
    import subprocess

    from router_monitor.state_machines.router_sm import RouterStateMachine
    from router_monitor.state_machines.upstream_sm import UpstreamStateMachine

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.thresholds.fail_threshold = 2
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        router_sm = RouterStateMachine.from_config(cfg, host_link_ok=lambda: True, logger=jlog.as_logger_fn())
        upstream_sm = UpstreamStateMachine.from_config(cfg, logger=jlog.as_logger_fn())

        unreachable_proc = subprocess.CompletedProcess(
            args=["ping"],
            returncode=2,
            stdout="",
            stderr="ping: connect: Network is unreachable\n",
        )
        with (
            patch("router_monitor.checkers.subprocess.run", return_value=unreachable_proc),
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert router_sm.state == RouterState.DOWN

    # 冗長外部ターゲットの 1 つだけ DNS 失敗 (exit 2) しても他ターゲット正常なら external_ok=True
    with tempfile.TemporaryDirectory() as tmp2:
        cfg2 = make_config(Path(tmp2))
        cfg2.ping_targets.external = ["1.1.1.1", "bad.example.invalid"]
        jlog2 = JsonlLogger(cfg2.logging.events_path, cfg2.logging.reboots_path)
        router_sm2 = RouterStateMachine.from_config(cfg2, host_link_ok=lambda: True, logger=jlog2.as_logger_fn())
        upstream_sm2 = UpstreamStateMachine.from_config(cfg2, logger=jlog2.as_logger_fn())

        def fake_subproc(cmd, **kwargs):
            host = cmd[-1]
            if host == "bad.example.invalid":
                return subprocess.CompletedProcess(
                    args=cmd, returncode=2, stdout="", stderr="ping: bad.example.invalid: Temporary failure in name resolution\n"
                )
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="64 bytes: time=5.0 ms\n", stderr="")

        with (
            patch("router_monitor.checkers.subprocess.run", side_effect=fake_subproc),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg2, router_sm2, upstream_sm2, jlog2)

        assert router_sm2.state == RouterState.NORMAL
        entries = [json.loads(line) for line in Path(cfg2.logging.events_path).read_text(encoding="utf-8").splitlines()]
        ping_evs = [e for e in entries if e["event"] == "ping_cycle"]
        assert len(ping_evs) == 1
        assert ping_evs[0]["external_ok"] is True


def test_stuck_off_recovery_in_down_state_does_not_immediately_power_cycle_same_cycle():
    """R-01: DOWN + relay_stuck_off=True で ensure_on() 成功した同サイクルに power_cycle() を再実行しないこと。"""
    from router_monitor.state_machines.router_sm import RouterStateMachine
    from router_monitor.state_machines.upstream_sm import UpstreamStateMachine

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        relay = MagicMock()
        relay.ensure_on.return_value = True
        router_sm = RouterStateMachine.from_config(cfg, relay=relay, logger=jlog.as_logger_fn())
        router_sm.state = RouterState.DOWN
        router_sm.relay_stuck_off = True
        upstream_sm = UpstreamStateMachine.from_config(cfg, logger=jlog.as_logger_fn())

        with (
            patch.object(
                monitor_main,
                "ping_targets_parallel",
                return_value={"192.168.0.1": (False, None), "1.1.1.1": (False, None), "8.8.8.8": (False, None)},
            ),
            patch.object(monitor_main, "nm_connectivity", return_value="none"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog)

        assert router_sm.relay_stuck_off is False
        assert router_sm.state == RouterState.POWER_CYCLE_WAIT
        relay.power_cycle.assert_not_called()


def test_quality_suppression_blocks_full_outage_initial_cycles_and_allows_ipv4_only_down():
    """P1-2 & R-02: 外部完全全断の初動では品質アラートを抑止し、
    IPv4 全断・IPv6 正常（片系断）では upstream_sm を DOWN にせず ipv4_only_down を発報させること。"""
    from router_monitor.probes import ProbeResult
    from router_monitor.quality import QualityEvaluator
    from router_monitor.state_machines.router_sm import RouterStateMachine
    from router_monitor.state_machines.upstream_sm import UpstreamStateMachine

    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_config(Path(tmp))
        cfg.thresholds.fail_threshold = 6
        cfg.quality_monitor.icmp.count = 2
        cfg.quality_monitor.icmp.external_v6 = ["2606:4700:4700::1111"]
        cfg.quality_monitor.thresholds.consecutive_alert = 2
        jlog = JsonlLogger(cfg.logging.events_path, cfg.logging.reboots_path)
        notifications: list[str] = []
        router_sm = RouterStateMachine.from_config(cfg, host_link_ok=lambda: True, logger=jlog.as_logger_fn())
        upstream_sm = UpstreamStateMachine.from_config(cfg, logger=jlog.as_logger_fn(), notifier=notifications.append)
        evaluator = QualityEvaluator.from_config(cfg, logger=jlog.as_logger_fn(), notifier=notifications.append)

        # 外部完全全断（v4・v6 とも NG）の 1〜3 サイクル目: 品質アラートは一切発報しない
        full_outage = {
            ("icmp_router", "192.168.0.1"): ProbeResult("icmp_router", "192.168.0.1", True, latency_ms=1.0, loss_pct=0.0),
            ("icmp_v4", "1.1.1.1"): ProbeResult("icmp_v4", "1.1.1.1", False, loss_pct=100.0),
            ("icmp_v4", "8.8.8.8"): ProbeResult("icmp_v4", "8.8.8.8", False, loss_pct=100.0),
            ("icmp_v6", "2606:4700:4700::1111"): ProbeResult("icmp_v6", "2606:4700:4700::1111", False, loss_pct=100.0),
        }
        with (
            patch.object(monitor_main, "ping_targets_detailed", return_value=full_outage),
            patch.object(monitor_main, "nm_connectivity", return_value="limited"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            for _ in range(3):
                monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, quality_evaluator=evaluator)
        assert notifications == []

        # IPv4 全断・IPv6 正常（片系断）を 8 サイクル (> fail_threshold=6):
        # upstream_sm は DOWN にならず ipv4_only_down が発報すること
        v4_only_down = {
            ("icmp_router", "192.168.0.1"): ProbeResult("icmp_router", "192.168.0.1", True, latency_ms=1.0, loss_pct=0.0),
            ("icmp_v4", "1.1.1.1"): ProbeResult("icmp_v4", "1.1.1.1", False, loss_pct=100.0),
            ("icmp_v4", "8.8.8.8"): ProbeResult("icmp_v4", "8.8.8.8", False, loss_pct=100.0),
            ("icmp_v6", "2606:4700:4700::1111"): ProbeResult("icmp_v6", "2606:4700:4700::1111", True, latency_ms=8.0, loss_pct=0.0),
        }
        cfg.quality_monitor.thresholds.consecutive_alert = 7
        evaluator2 = QualityEvaluator.from_config(cfg, logger=jlog.as_logger_fn(), notifier=notifications.append)
        with (
            patch.object(monitor_main, "ping_targets_detailed", return_value=v4_only_down),
            patch.object(monitor_main, "nm_connectivity", return_value="limited"),
            patch.object(monitor_main, "bluetooth_powered", return_value=True),
        ):
            for _ in range(8):
                monitor_main.run_cycle(cfg, router_sm, upstream_sm, jlog, quality_evaluator=evaluator2)

        assert upstream_sm.state == UpstreamState.NORMAL
        assert any("IPv4" in m for m in notifications)
