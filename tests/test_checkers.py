import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from router_monitor.checkers import arp_check, ping, ping_with_rtt


def _completed(returncode, stdout="", stderr=""):
    cp = MagicMock(spec=subprocess.CompletedProcess)
    cp.returncode = returncode
    cp.stdout = stdout
    cp.stderr = stderr
    return cp


def test_ping_success():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0)) as mock_run:
        assert ping("1.1.1.1") is True
        args = mock_run.call_args[0][0]
        assert args[0] == "ping"
        assert "1.1.1.1" in args


def test_ping_failure():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(1)):
        assert ping("1.1.1.1") is False


def test_ping_command_missing_raises():
    with patch("router_monitor.checkers.subprocess.run", side_effect=FileNotFoundError()):
        with pytest.raises(RuntimeError):
            ping("1.1.1.1")


def test_ping_unexpected_exception_returns_false():
    with patch("router_monitor.checkers.subprocess.run", side_effect=OSError("boom")):
        assert ping("1.1.1.1") is False


def test_ping_with_rtt_parses_summary_line():
    stdout = (
        "PING 127.0.0.1 (127.0.0.1) 56(84) bytes of data.\n"
        "64 bytes from 127.0.0.1: icmp_seq=1 ttl=64 time=0.113 ms\n\n"
        "--- 127.0.0.1 ping statistics ---\n"
        "1 packets transmitted, 1 received, 0% packet loss, time 0ms\n"
        "rtt min/avg/max/mdev = 0.113/0.113/0.113/0.000 ms\n"
    )
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0, stdout)):
        assert ping_with_rtt("127.0.0.1") == (True, 0.113)


def test_ping_with_rtt_falls_back_to_reply_line():
    stdout = "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=12.4 ms\n"
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0, stdout)):
        assert ping_with_rtt("1.1.1.1") == (True, 12.4)


def test_ping_with_rtt_unparseable_output_still_returns_true():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0, "unexpected")):
        assert ping_with_rtt("1.1.1.1") == (True, None)


def test_ping_with_rtt_failure_cases():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(1, "")):
        assert ping_with_rtt("1.1.1.1") == (False, None)

    with patch(
        "router_monitor.checkers.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="ping", timeout=4),
    ):
        assert ping_with_rtt("1.1.1.1") == (False, None)

    with patch("router_monitor.checkers.subprocess.run", side_effect=OSError("boom")):
        assert ping_with_rtt("1.1.1.1") == (False, None)


def test_ping_with_rtt_missing_command_raises():
    with patch("router_monitor.checkers.subprocess.run", side_effect=FileNotFoundError()):
        with pytest.raises(RuntimeError):
            ping_with_rtt("1.1.1.1")


def test_arp_check_success():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0)):
        assert arp_check("192.168.0.1", interface="eth0") is True


def test_arp_check_failure_is_false_not_none():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(1)):
        assert arp_check("192.168.0.1", interface="eth0") is False


def test_arp_check_missing_binary_returns_none():
    with patch("router_monitor.checkers.subprocess.run", side_effect=FileNotFoundError()):
        assert arp_check("192.168.0.1", interface="eth0") is None


def test_arp_check_unexpected_exception_returns_none():
    with patch("router_monitor.checkers.subprocess.run", side_effect=OSError("boom")):
        assert arp_check("192.168.0.1", interface="eth0") is None


def test_host_link_ok_up_and_down():
    from unittest.mock import mock_open

    from router_monitor.checkers import host_link_ok

    # operstate が "up"
    with patch("builtins.open", mock_open(read_data="up\n")):
        assert host_link_ok("wlp1s0") is True

    # operstate が "down"
    with patch("builtins.open", mock_open(read_data="down\n")):
        assert host_link_ok("wlp1s0") is False

    # ファイル読み込み失敗時は安全に True
    with patch("builtins.open", side_effect=FileNotFoundError()):
        assert host_link_ok("wlp1s0") is True


def test_nm_connectivity():
    from router_monitor.checkers import nm_connectivity

    cp_limited = MagicMock(spec=subprocess.CompletedProcess)
    cp_limited.returncode = 0
    cp_limited.stdout = "limited\n"

    with patch("router_monitor.checkers.subprocess.run", return_value=cp_limited):
        assert nm_connectivity() == "limited"

    cp_fail = MagicMock(spec=subprocess.CompletedProcess)
    cp_fail.returncode = 1
    cp_fail.stdout = ""

    with patch("router_monitor.checkers.subprocess.run", return_value=cp_fail):
        assert nm_connectivity() is None

    with patch("router_monitor.checkers.subprocess.run", side_effect=FileNotFoundError()):
        assert nm_connectivity() is None


def test_bluetooth_powered():
    from router_monitor.checkers import _reset_bt_fallback_cache, bluetooth_powered

    cp_yes = MagicMock(spec=subprocess.CompletedProcess)
    cp_yes.returncode = 0
    cp_yes.stdout = "Controller 3C:3B:AD:6B:F8:0F\n\tName: Test\n\tPowered: yes\n"

    with patch("router_monitor.checkers._bluetooth_powered_sysfs", return_value=None):
        _reset_bt_fallback_cache()
        with patch("router_monitor.checkers.subprocess.run", return_value=cp_yes):
            assert bluetooth_powered() is True

        cp_no = MagicMock(spec=subprocess.CompletedProcess)
        cp_no.returncode = 0
        cp_no.stdout = "Controller 3C:3B:AD:6B:F8:0F\n\tName: Test\n\tPowered: no\n"

        _reset_bt_fallback_cache()
        with patch("router_monitor.checkers.subprocess.run", return_value=cp_no):
            assert bluetooth_powered() is False

        cp_fail = MagicMock(spec=subprocess.CompletedProcess)
        cp_fail.returncode = 1
        cp_fail.stdout = ""

        _reset_bt_fallback_cache()
        with patch("router_monitor.checkers.subprocess.run", return_value=cp_fail):
            assert bluetooth_powered() is None

        _reset_bt_fallback_cache()
        with patch("router_monitor.checkers.subprocess.run", side_effect=FileNotFoundError()):
            assert bluetooth_powered() is None
    _reset_bt_fallback_cache()


def test_ping_with_rtt_uses_double_dash_and_scaled_timeout():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0)) as mock_run:
        ping_with_rtt("1.1.1.1", timeout=2, count=3)
        cmd = mock_run.call_args[0][0]
        assert cmd == ["ping", "-n", "-c", "3", "-W", "2", "--", "1.1.1.1"]
        assert mock_run.call_args.kwargs["timeout"] >= 11


def test_host_link_ok_default_route_missing_and_physical_nics_down(tmp_path):
    from router_monitor.checkers import host_link_ok

    route_no_default = (
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
        "docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
    )
    with (
        patch("builtins.open", mock_open_for_route(route_no_default)),
        patch("router_monitor.checkers._any_physical_iface_up", return_value=False),
    ):
        assert host_link_ok() is False

    with (
        patch("builtins.open", mock_open_for_route(route_no_default)),
        patch("router_monitor.checkers._any_physical_iface_up", return_value=True),
    ):
        assert host_link_ok() is True


def mock_open_for_route(route_content: str):
    from unittest.mock import mock_open
    return mock_open(read_data=route_content)


def test_any_physical_iface_up_ignores_docker_when_physical_down(tmp_path):
    from router_monitor.checkers import _any_physical_iface_up

    # docker0 (no device symlink) is up, wlan0 (has device) is down -> False
    docker = tmp_path / "docker0"
    docker.mkdir()
    (docker / "operstate").write_text("up\n", encoding="utf-8")

    wlan = tmp_path / "wlan0"
    wlan.mkdir()
    (wlan / "device").mkdir()
    (wlan / "operstate").write_text("down\n", encoding="utf-8")

    lo = tmp_path / "lo"
    lo.mkdir()
    (lo / "operstate").write_text("unknown\n", encoding="utf-8")

    orig_path = Path

    def fake_path(arg):
        if arg == "/sys/class/net":
            return tmp_path
        return orig_path(arg)

    def fake_operstate(iface: str):
        p = tmp_path / iface / "operstate"
        return p.read_text(encoding="utf-8").strip().lower() if p.exists() else None

    with (
        patch("router_monitor.checkers.Path", side_effect=fake_path),
        patch("router_monitor.checkers._read_operstate", side_effect=fake_operstate),
    ):
        assert _any_physical_iface_up() is False

        (wlan / "operstate").write_text("up\n", encoding="utf-8")
        assert _any_physical_iface_up() is True


def test_arp_check_uses_double_dash_validates_interface_and_handles_errors():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0)) as mock_run:
        assert arp_check("192.168.0.1", interface="eth0", timeout=3) is True
        cmd = mock_run.call_args[0][0]
        assert cmd == ["arping", "-c", "1", "-w", "3", "-I", "eth0", "--", "192.168.0.1"]

    # Invalid interfaces rejected without invoking subprocess
    for bad_iface in ["../eth0", "..", "-f", "eth0;id", "eth 0"]:
        with patch("router_monitor.checkers.subprocess.run") as mock_run:
            assert arp_check("192.168.0.1", interface=bad_iface) is None
            mock_run.assert_not_called()

    # returncode >= 2 -> None (usage/runtime error)
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(2, stderr="usage error")):
        assert arp_check("192.168.0.1", interface="eth0") is None

    # returncode == 1 with permission / missing device stderr -> None
    for err_msg in [
        "arping: socket: Operation not permitted\n",
        "arping: Device eth99 not found\n",
        "arping: Unknown iface eth99\n",
        "arping: No such device\n",
    ]:
        with patch("router_monitor.checkers.subprocess.run", return_value=_completed(1, stderr=err_msg)):
            assert arp_check("192.168.0.1", interface="eth0") is None

    # returncode == 1 with empty stderr (no ARP reply) -> False
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(1, stderr="")):
        assert arp_check("192.168.0.1", interface="eth0") is False


def test_read_operstate_rejects_traversal_and_invalid_names():
    from router_monitor.checkers import _read_operstate

    for bad in ["../etc/passwd", "..", ".", "eth0/sub", "-eth0", ""]:
        with patch("builtins.open") as mock_open_fn:
            assert _read_operstate(bad) is None
            mock_open_fn.assert_not_called()


def test_host_link_ok_evaluates_all_default_routes_and_down_states():
    from router_monitor.checkers import host_link_ok

    # Two default routes (Destination=00000000, Mask=00000000): eth0 is down, wlan0 is up -> True
    multi_route = (
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t0100A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0\n"
        "wlan0\t00000000\t0100A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0\n"
    )
    states_one_up = {"eth0": "down", "wlan0": "up"}
    with (
        patch("builtins.open", mock_open_for_route(multi_route)),
        patch("router_monitor.checkers._read_operstate", side_effect=lambda i: states_one_up.get(i)),
    ):
        assert host_link_ok() is True

    # Both default routes down/lowerlayerdown -> False
    states_all_down = {"eth0": "down", "wlan0": "lowerlayerdown"}
    with (
        patch("builtins.open", mock_open_for_route(multi_route)),
        patch("router_monitor.checkers._read_operstate", side_effect=lambda i: states_all_down.get(i)),
    ):
        assert host_link_ok() is False

    # Non-default route with Mask != 00000000 must not be treated as default route
    non_zero_mask_route = (
        "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t0100A8C0\t0003\t0\t0\t100\t00FFFFFF\t0\t0\t0\n"
    )
    with (
        patch("builtins.open", mock_open_for_route(non_zero_mask_route)),
        patch("router_monitor.checkers._any_physical_iface_up", return_value=True) as mock_phys,
    ):
        assert host_link_ok() is True
        mock_phys.assert_called_once()


def test_subprocess_calls_do_not_inherit_secret_env_vars(monkeypatch):
    from router_monitor.checkers import (
        _reset_bt_fallback_cache,
        bluetooth_powered,
        nm_connectivity,
    )

    monkeypatch.setenv("HA_TOKEN", "super_secret_ha")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/secret")
    monkeypatch.setenv("MISSKEY_API_TOKEN", "super_secret_mk")
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/run/dbus/system_bus_socket")

    _reset_bt_fallback_cache()
    calls = [
        lambda: ping_with_rtt("1.1.1.1"),
        lambda: arp_check("192.168.0.1", "eth0"),
        lambda: nm_connectivity(),
        lambda: bluetooth_powered(),
    ]
    with patch("router_monitor.checkers._bluetooth_powered_sysfs", return_value=None):
        for fn in calls:
            _reset_bt_fallback_cache()
            with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0, "full\n")) as mock_run:
                fn()
                passed_env = mock_run.call_args.kwargs["env"]
                assert passed_env["LC_ALL"] == "C"
                assert passed_env["LANG"] == "C"
                assert "PATH" in passed_env
                assert passed_env.get("DBUS_SYSTEM_BUS_ADDRESS") == "unix:path=/run/dbus/system_bus_socket"
                assert "HA_TOKEN" not in passed_env
                assert "DISCORD_WEBHOOK_URL" not in passed_env
                assert "MISSKEY_API_TOKEN" not in passed_env
    _reset_bt_fallback_cache()


def test_bluetooth_powered_sysfs_and_rfkill_without_subprocess(tmp_path):
    from router_monitor.checkers import _bluetooth_powered_sysfs, bluetooth_powered

    bt_dir = tmp_path / "bluetooth"
    rf_dir = tmp_path / "rfkill"
    bt_dir.mkdir()
    rf_dir.mkdir()

    # No hci* and no rfkill -> None (undetermined)
    assert _bluetooth_powered_sysfs(bt_dir, rf_dir) is None

    # Create hci0 + wlan rfkill (ignored) + bluetooth rfkill unblocked -> True
    (bt_dir / "hci0").mkdir()
    rf_wlan = rf_dir / "rfkill0"
    rf_wlan.mkdir()
    (rf_wlan / "type").write_text("wlan\n", encoding="utf-8")
    (rf_wlan / "soft").write_text("1\n", encoding="utf-8")
    (rf_wlan / "hard").write_text("1\n", encoding="utf-8")

    # hci0 exists but no bluetooth rfkill -> None (falls back to throttled bluetoothctl)
    assert _bluetooth_powered_sysfs(bt_dir, rf_dir) is None

    rf_bt = rf_dir / "rfkill1"
    rf_bt.mkdir()
    (rf_bt / "type").write_text("bluetooth\n", encoding="utf-8")
    (rf_bt / "soft").write_text("0\n", encoding="utf-8")
    (rf_bt / "hard").write_text("0\n", encoding="utf-8")
    assert _bluetooth_powered_sysfs(bt_dir, rf_dir) is True

    # Soft-blocked -> False
    (rf_bt / "soft").write_text("1\n", encoding="utf-8")
    assert _bluetooth_powered_sysfs(bt_dir, rf_dir) is False

    # Hard-blocked -> False
    (rf_bt / "soft").write_text("0\n", encoding="utf-8")
    (rf_bt / "hard").write_text("1\n", encoding="utf-8")
    assert _bluetooth_powered_sysfs(bt_dir, rf_dir) is False

    # Unblocked again, verify bluetooth_powered() does NOT spawn subprocess
    (rf_bt / "hard").write_text("0\n", encoding="utf-8")
    with (
        patch("router_monitor.checkers._SYS_BLUETOOTH_DIR", bt_dir),
        patch("router_monitor.checkers._SYS_RFKILL_DIR", rf_dir),
        patch("router_monitor.checkers.subprocess.run") as mock_run,
    ):
        assert bluetooth_powered() is True
        mock_run.assert_not_called()


def test_bluetooth_powered_fallback_cache_throttling():
    from router_monitor.checkers import _reset_bt_fallback_cache, bluetooth_powered

    _reset_bt_fallback_cache()
    now = [1000.0]

    cp_yes = _completed(0, "Controller AA:BB\n\tPowered: yes\n")
    cp_no = _completed(0, "Controller AA:BB\n\tPowered: no\n")

    with (
        patch("router_monitor.checkers._bluetooth_powered_sysfs", return_value=None),
        patch("router_monitor.checkers.subprocess.run", side_effect=[cp_yes, cp_no]) as mock_run,
    ):
        # First call -> invokes bluetoothctl
        assert bluetooth_powered(fallback_cache_ttl=600.0, clock=lambda: now[0]) is True
        assert mock_run.call_count == 1

        # Within TTL -> served from cache without calling subprocess
        now[0] = 1599.0
        assert bluetooth_powered(fallback_cache_ttl=600.0, clock=lambda: now[0]) is True
        assert mock_run.call_count == 1

        # After TTL expires -> re-invokes bluetoothctl
        now[0] = 1600.0
        assert bluetooth_powered(fallback_cache_ttl=600.0, clock=lambda: now[0]) is False
        assert mock_run.call_count == 2

    _reset_bt_fallback_cache()


def test_ping_targets_parallel():
    from router_monitor.checkers import ping_targets_parallel

    # Empty list -> {}
    assert ping_targets_parallel([]) == {}

    # Single host -> direct call without ThreadPoolExecutor
    with (
        patch("router_monitor.checkers.ping_with_rtt", return_value=(True, 1.5)) as mock_ping,
        patch("router_monitor.checkers.concurrent.futures.ThreadPoolExecutor") as mock_pool,
    ):
        res = ping_targets_parallel(["192.168.0.1"], timeout_seconds=3)
        assert res == {"192.168.0.1": (True, 1.5)}
        mock_ping.assert_called_once_with("192.168.0.1", timeout=3)
        mock_pool.assert_not_called()

    # Multiple hosts (including duplicates) -> parallel execution
    def fake_ping(host, timeout=2):
        return (host != "8.8.8.8", 2.0 if host != "8.8.8.8" else None)

    with patch("router_monitor.checkers.ping_with_rtt", side_effect=fake_ping) as mock_ping:
        res = ping_targets_parallel(["192.168.0.1", "1.1.1.1", "8.8.8.8", "1.1.1.1"], timeout_seconds=2)
        assert res == {
            "192.168.0.1": (True, 2.0),
            "1.1.1.1": (True, 2.0),
            "8.8.8.8": (False, None),
        }
        assert mock_ping.call_count == 3


def test_safe_subprocess_env_cache_and_monkeypatch_invalidation(monkeypatch):
    from router_monitor.checkers import _safe_subprocess_env

    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/first")
    env1 = _safe_subprocess_env()
    assert env1["DBUS_SYSTEM_BUS_ADDRESS"] == "unix:path=/first"
    # Mutating returned dict does not poison cache
    env1["HA_TOKEN"] = "leaked"
    env2 = _safe_subprocess_env()
    assert "HA_TOKEN" not in env2
    assert env2["DBUS_SYSTEM_BUS_ADDRESS"] == "unix:path=/first"

    # Changing os.environ invalidates cache
    monkeypatch.setenv("DBUS_SYSTEM_BUS_ADDRESS", "unix:path=/second")
    env3 = _safe_subprocess_env()
    assert env3["DBUS_SYSTEM_BUS_ADDRESS"] == "unix:path=/second"


def test_arp_check_empty_interface_omits_dash_I_and_timeout_returns_none():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0)) as mock_run:
        assert arp_check("192.168.0.1", interface="") is True
        assert mock_run.call_args[0][0] == ["arping", "-c", "1", "-w", "2", "--", "192.168.0.1"]

    with patch(
        "router_monitor.checkers.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="arping", timeout=4),
    ):
        assert arp_check("192.168.0.1", interface="eth0") is None


def test_host_link_ok_boundary_operstates():
    from router_monitor.checkers import host_link_ok

    for down_state in ("down", "lowerlayerdown", "notpresent"):
        with patch("router_monitor.checkers._read_operstate", return_value=down_state):
            assert host_link_ok("eth0") is False

    for ok_state in ("up", "unknown", "dormant"):
        with patch("router_monitor.checkers._read_operstate", return_value=ok_state):
            assert host_link_ok("eth0") is True





