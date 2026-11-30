import subprocess
from pathlib import Path
from unittest.mock import patch, MagicMock

from router_monitor.checkers import ping, ping_with_rtt, arp_check


def _completed(returncode, stdout=""):
    cp = MagicMock(spec=subprocess.CompletedProcess)
    cp.returncode = returncode
    cp.stdout = stdout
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
        try:
            ping("1.1.1.1")
            assert False, "expected RuntimeError"
        except RuntimeError:
            pass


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
        try:
            ping_with_rtt("1.1.1.1")
            assert False, "expected RuntimeError"
        except RuntimeError:
            pass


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
    from router_monitor.checkers import host_link_ok
    from unittest.mock import mock_open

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
    from router_monitor.checkers import bluetooth_powered

    cp_yes = MagicMock(spec=subprocess.CompletedProcess)
    cp_yes.returncode = 0
    cp_yes.stdout = "Controller 3C:3B:AD:6B:F8:0F\n\tName: Test\n\tPowered: yes\n"

    with patch("router_monitor.checkers.subprocess.run", return_value=cp_yes):
        assert bluetooth_powered() is True

    cp_no = MagicMock(spec=subprocess.CompletedProcess)
    cp_no.returncode = 0
    cp_no.stdout = "Controller 3C:3B:AD:6B:F8:0F\n\tName: Test\n\tPowered: no\n"

    with patch("router_monitor.checkers.subprocess.run", return_value=cp_no):
        assert bluetooth_powered() is False

    cp_fail = MagicMock(spec=subprocess.CompletedProcess)
    cp_fail.returncode = 1
    cp_fail.stdout = ""

    with patch("router_monitor.checkers.subprocess.run", return_value=cp_fail):
        assert bluetooth_powered() is None

    with patch("router_monitor.checkers.subprocess.run", side_effect=FileNotFoundError()):
        assert bluetooth_powered() is None


def test_ping_with_rtt_uses_double_dash_and_scaled_timeout():
    with patch("router_monitor.checkers.subprocess.run", return_value=_completed(0)) as mock_run:
        ping_with_rtt("1.1.1.1", timeout=2, count=3)
        cmd = mock_run.call_args[0][0]
        assert cmd == ["ping", "-c", "3", "-W", "2", "--", "1.1.1.1"]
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


