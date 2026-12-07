import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from router_monitor.probes import (
    ProbeResult,
    parse_ping_output,
    ping_detailed,
    ping_targets_detailed,
)


def _completed(returncode: int, stdout: str = "", stderr: str = "") -> MagicMock:
    cp = MagicMock(spec=subprocess.CompletedProcess)
    cp.returncode = returncode
    cp.stdout = stdout
    cp.stderr = stderr
    return cp


# --- ProbeResult / to_sample_dict ---


def test_probe_result_frozen_and_to_sample_dict():
    res = ProbeResult(
        probe_type="icmp_v4",
        target="1.1.1.1",
        ok=True,
        latency_ms=12.5,
        rtt_min_ms=10.0,
        rtt_max_ms=15.0,
        jitter_ms=1.8,
        loss_pct=0.0,
        transmitted=4,
        received=4,
        ts=1700000000.0,
        ts_iso="2023-11-14T22:13:20+00:00",
    )
    with pytest.raises(AttributeError):
        res.ok = False  # type: ignore[misc]

    sample = res.to_sample_dict()
    assert sample == {
        "ts": 1700000000.0,
        "ts_iso": "2023-11-14T22:13:20+00:00",
        "probe_type": "icmp_v4",
        "target": "1.1.1.1",
        "ok": 1,
        "latency_ms": 12.5,
        "rtt_min_ms": 10.0,
        "rtt_max_ms": 15.0,
        "jitter_ms": 1.8,
        "loss_pct": 0.0,
        "status_code": None,
        "error": None,
    }


def test_probe_result_to_sample_dict_auto_and_override_timestamps():
    res = ProbeResult(probe_type="icmp_router", target="192.168.0.1", ok=False, error="timeout")
    auto_sample = res.to_sample_dict()
    assert isinstance(auto_sample["ts"], float)
    assert isinstance(auto_sample["ts_iso"], str) and len(auto_sample["ts_iso"]) > 0
    assert auto_sample["ok"] == 0
    assert auto_sample["error"] == "timeout"

    override = res.to_sample_dict(ts=1234.5, ts_iso="1970-01-01T00:20:34.500000+00:00")
    assert override["ts"] == 1234.5
    assert override["ts_iso"] == "1970-01-01T00:20:34.500000+00:00"


# --- parse_ping_output ---


def test_parse_ping_output_iputils_zero_loss():
    out = (
        "PING 1.1.1.1 (1.1.1.1) 56(84) bytes of data.\n"
        "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=10.1 ms\n"
        "64 bytes from 1.1.1.1: icmp_seq=2 ttl=57 time=11.2 ms\n"
        "64 bytes from 1.1.1.1: icmp_seq=3 ttl=57 time=12.3 ms\n"
        "64 bytes from 1.1.1.1: icmp_seq=4 ttl=57 time=10.4 ms\n\n"
        "--- 1.1.1.1 ping statistics ---\n"
        "4 packets transmitted, 4 received, 0% packet loss, time 602ms\n"
        "rtt min/avg/max/mdev = 10.100/11.000/12.300/0.869 ms\n"
    )
    parsed = parse_ping_output(out)
    assert parsed == {
        "transmitted": 4,
        "received": 4,
        "loss_pct": 0.0,
        "rtt_min_ms": 10.1,
        "rtt_avg_ms": 11.0,
        "rtt_max_ms": 12.3,
        "jitter_ms": 0.869,
    }


def test_parse_ping_output_partial_loss_and_float_pct():
    out = (
        "PING 1.1.1.1 (1.1.1.1) 56(84) bytes of data.\n"
        "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=10.0 ms\n"
        "64 bytes from 1.1.1.1: icmp_seq=3 ttl=57 time=14.0 ms\n\n"
        "--- 1.1.1.1 ping statistics ---\n"
        "3 packets transmitted, 2 received, 33.3333% packet loss, time 405ms\n"
        "rtt min/avg/max/mdev = 10.000/12.000/14.000/2.000 ms\n"
    )
    parsed = parse_ping_output(out)
    assert parsed["transmitted"] == 3
    assert parsed["received"] == 2
    assert parsed["loss_pct"] == pytest.approx(33.3333)
    assert parsed["rtt_avg_ms"] == 12.0
    assert parsed["jitter_ms"] == 2.0


def test_parse_ping_output_100_loss_and_errors():
    out = (
        "PING 192.0.2.1 (192.0.2.1) 56(84) bytes of data.\n\n"
        "--- 192.0.2.1 ping statistics ---\n"
        "4 packets transmitted, 0 received, +4 errors, 100% packet loss, time 3055ms\n"
    )
    parsed = parse_ping_output(out)
    assert parsed == {
        "transmitted": 4,
        "received": 0,
        "loss_pct": 100.0,
        "rtt_min_ms": None,
        "rtt_avg_ms": None,
        "rtt_max_ms": None,
        "jitter_ms": None,
    }


def test_parse_ping_output_plus_1_error_partial_loss():
    out = (
        "--- 192.168.0.1 ping statistics ---\n"
        "4 packets transmitted, 3 received, +1 errors, 25% packet loss, time 605ms\n"
        "rtt min/avg/max/mdev = 0.500/0.700/0.900/0.163 ms\n"
    )
    parsed = parse_ping_output(out)
    assert parsed["transmitted"] == 4
    assert parsed["received"] == 3
    assert parsed["loss_pct"] == 25.0
    assert parsed["rtt_avg_ms"] == 0.7


def test_parse_ping_output_ipv6():
    out = (
        "PING 2606:4700:4700::1111(2606:4700:4700::1111) 56 data bytes\n"
        "64 bytes from 2606:4700:4700::1111: icmp_seq=1 ttl=57 time=8.12 ms\n"
        "64 bytes from 2606:4700:4700::1111: icmp_seq=2 ttl=57 time=9.12 ms\n\n"
        "--- 2606:4700:4700::1111 ping statistics ---\n"
        "2 packets transmitted, 2 received, 0% packet loss, time 201ms\n"
        "rtt min/avg/max/mdev = 8.120/8.620/9.120/0.500 ms\n"
    )
    parsed = parse_ping_output(out)
    assert parsed["transmitted"] == 2
    assert parsed["received"] == 2
    assert parsed["loss_pct"] == 0.0
    assert parsed["rtt_min_ms"] == 8.12
    assert parsed["rtt_avg_ms"] == 8.62
    assert parsed["rtt_max_ms"] == 9.12
    assert parsed["jitter_ms"] == 0.5


def test_parse_ping_output_bsd_macos_format():
    out = (
        "PING 1.1.1.1 (1.1.1.1): 56 data bytes\n"
        "64 bytes from 1.1.1.1: icmp_seq=0 ttl=57 time=10.123 ms\n"
        "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=14.789 ms\n\n"
        "--- 1.1.1.1 ping statistics ---\n"
        "4 packets transmitted, 3 packets received, 25.0% packet loss\n"
        "round-trip min/avg/max/stddev = 10.123/12.456/14.789/2.333 ms\n"
    )
    parsed = parse_ping_output(out)
    assert parsed["transmitted"] == 4
    assert parsed["received"] == 3
    assert parsed["loss_pct"] == 25.0
    assert parsed["rtt_min_ms"] == 10.123
    assert parsed["rtt_avg_ms"] == 12.456
    assert parsed["rtt_max_ms"] == 14.789
    assert parsed["jitter_ms"] == 2.333


def test_parse_ping_output_per_line_fallback():
    out = (
        "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time=10.0 ms\n"
        "64 bytes from 1.1.1.1: icmp_seq=2 ttl=57 time=20.0 ms\n"
        "2 packets transmitted, 2 received, 0% packet loss, time 200ms\n"
    )
    parsed = parse_ping_output(out)
    assert parsed["rtt_min_ms"] == 10.0
    assert parsed["rtt_avg_ms"] == 15.0
    assert parsed["rtt_max_ms"] == 20.0
    assert parsed["jitter_ms"] == 5.0

    single = "64 bytes from 1.1.1.1: icmp_seq=1 ttl=57 time<0.5 ms\n"
    parsed_single = parse_ping_output(single)
    assert parsed_single["rtt_min_ms"] == 0.5
    assert parsed_single["rtt_avg_ms"] == 0.5
    assert parsed_single["rtt_max_ms"] == 0.5
    assert parsed_single["jitter_ms"] == 0.0

    assert parse_ping_output("")["transmitted"] is None
    assert parse_ping_output(None)["transmitted"] is None  # type: ignore[arg-type]
    # 不正な小数点文字列（1.2.3 等）でも ValueError でクラッシュしないこと
    malformed = (
        "1 packets transmitted, 1 received, 1.2.3% packet loss\n"
        "rtt min/avg/max/mdev = 1.2.3/2.0/3.0/0.1 ms\n"
        "64 bytes from 1.1.1.1: time=1.2.3 ms\n"
    )
    parsed_bad = parse_ping_output(malformed)
    assert parsed_bad["rtt_avg_ms"] is None


# --- ping_detailed ---


def test_ping_detailed_flags_and_interval_clamping():
    stdout = (
        "4 packets transmitted, 4 received, 0% packet loss, time 600ms\n"
        "rtt min/avg/max/mdev = 1.0/2.0/3.0/0.5 ms\n"
    )
    with patch("router_monitor.probes.icmp.subprocess.run", return_value=_completed(0, stdout)) as mock_run:
        res = ping_detailed("1.1.1.1", count=4, timeout=2, interval_ms=50, ip_version=4, probe_type="icmp_v4")
        cmd = mock_run.call_args[0][0]
        assert cmd == ["ping", "-n", "-4", "-c", "4", "-W", "2", "-i", "0.2", "--", "1.1.1.1"]
        assert res.ok is True
        assert res.probe_type == "icmp_v4"
        assert res.latency_ms == 2.0
        assert res.jitter_ms == 0.5
        assert res.loss_pct == 0.0
        assert res.metadata["ip_version"] == 4

    with patch("router_monitor.probes.icmp.subprocess.run", return_value=_completed(0, stdout)) as mock_run:
        ping_detailed("2606:4700:4700::1111", count=1, timeout=3, interval_ms=500, ip_version=6, probe_type="icmp_v6")
        cmd = mock_run.call_args[0][0]
        assert cmd == ["ping", "-n", "-6", "-c", "1", "-W", "3", "--", "2606:4700:4700::1111"]


def test_ping_detailed_partial_loss_is_ok_true():
    stdout = (
        "4 packets transmitted, 3 received, 25% packet loss, time 605ms\n"
        "rtt min/avg/max/mdev = 5.0/6.0/7.0/0.8 ms\n"
    )
    with patch("router_monitor.probes.icmp.subprocess.run", return_value=_completed(0, stdout)):
        res = ping_detailed("192.168.0.1", count=4)
        assert res.ok is True
        assert res.loss_pct == 25.0
        assert res.transmitted == 4
        assert res.received == 3
        assert res.error is None


def test_ping_detailed_100_percent_loss_is_ok_false():
    stdout = "4 packets transmitted, 0 received, 100% packet loss, time 3055ms\n"
    with patch("router_monitor.probes.icmp.subprocess.run", return_value=_completed(1, stdout)):
        res = ping_detailed("192.0.2.1", count=4)
        assert res.ok is False
        assert res.probe_error is False
        assert res.loss_pct == 100.0
        assert res.transmitted == 4
        assert res.received == 0
        assert res.error == "100% packet loss"


def test_ping_detailed_rejects_invalid_host_and_ip_version():
    with patch("router_monitor.probes.icmp.subprocess.run") as mock_run:
        for bad_host in ("", "-c1", "--help", "1.1.1.1; rm -rf /", "host name"):
            res = ping_detailed(bad_host)
            assert res.ok is False
            assert res.probe_error is True
            assert res.loss_pct == 100.0
            assert res.error == "invalid host"

        res_ver = ping_detailed("1.1.1.1", ip_version=5)
        assert res_ver.ok is False
        assert res_ver.probe_error is True
        assert "invalid ip_version" in (res_ver.error or "")
        mock_run.assert_not_called()


def test_ping_detailed_timeout_and_errors_and_safe_env():
    with patch(
        "router_monitor.probes.icmp.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="ping", timeout=4.6),
    ) as mock_run:
        res = ping_detailed("1.1.1.1", count=4, timeout=2, interval_ms=200)
        assert res.ok is False
        assert res.probe_error is False
        assert res.loss_pct == 100.0
        assert res.received == 0
        assert "timeout" in (res.error or "").lower()
        assert mock_run.call_args.kwargs["timeout"] == pytest.approx(4.6)

    with patch("router_monitor.probes.icmp.subprocess.run", side_effect=FileNotFoundError()):
        res_missing = ping_detailed("1.1.1.1")
        assert res_missing.ok is False
        assert res_missing.probe_error is True
        assert res_missing.loss_pct == 100.0
        assert "not found" in (res_missing.error or "")

    with patch("router_monitor.probes.icmp.subprocess.run", side_effect=OSError("network down")):
        res_os = ping_detailed("1.1.1.1")
        assert res_os.ok is False
        assert res_os.probe_error is True
        assert res_os.error == "network down"

    with patch(
        "router_monitor.probes.icmp.subprocess.run",
        return_value=_completed(2, "", "ping: socket: Operation not permitted"),
    ):
        res_rc2 = ping_detailed("1.1.1.1")
        assert res_rc2.ok is False
        assert res_rc2.probe_error is True
        assert "Operation not permitted" in (res_rc2.error or "")

    with patch.dict(os.environ, {"DISCORD_WEBHOOK_URL": "https://secret.example/hook"}, clear=False):
        with patch("router_monitor.probes.icmp.subprocess.run", return_value=_completed(1, "")) as mock_run:
            ping_detailed("1.1.1.1")
            passed_env = mock_run.call_args.kwargs["env"]
            assert "DISCORD_WEBHOOK_URL" not in passed_env


# --- ping_targets_detailed ---


def test_ping_targets_detailed_empty_single_and_parallel():
    assert ping_targets_detailed([]) == {}

    ok_stdout = (
        "4 packets transmitted, 4 received, 0% packet loss, time 600ms\n"
        "rtt min/avg/max/mdev = 1.0/2.0/3.0/0.5 ms\n"
    )
    fail_stdout = "4 packets transmitted, 0 received, 100% packet loss, time 3000ms\n"

    def fake_run(cmd, **kwargs):
        host = cmd[-1]
        if host == "2606:4700:4700::1111":
            return _completed(1, fail_stdout)
        return _completed(0, ok_stdout)

    with patch("router_monitor.probes.icmp.subprocess.run", side_effect=fake_run):
        single = ping_targets_detailed([("icmp_router", "192.168.0.1", 4)])
        assert list(single.keys()) == [("icmp_router", "192.168.0.1")]
        assert single[("icmp_router", "192.168.0.1")].ok is True

        multi = ping_targets_detailed(
            [
                ("icmp_router", "192.168.0.1", 4),
                ("icmp_v4", "1.1.1.1", 4),
                ("icmp_v6", "2606:4700:4700::1111", 6),
                ("icmp_v4", "1.1.1.1", 4),
            ]
        )
        assert len(multi) == 3
        assert multi[("icmp_router", "192.168.0.1")].ok is True
        assert multi[("icmp_v4", "1.1.1.1")].ok is True
        assert multi[("icmp_v6", "2606:4700:4700::1111")].ok is False
