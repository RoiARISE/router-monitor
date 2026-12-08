import ipaddress
import socket
import struct
from typing import List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
import requests

from router_monitor.probes import (
    check_dns_targets,
    check_http_targets,
    check_wan_ips,
    decode_dns_name,
    dns_query,
    encode_dns_query,
    fetch_wan_ip,
    http_check,
    parse_dns_response,
    parse_wan_ip_response,
)


def _build_dns_response(
    query_pkt: bytes,
    *,
    txid: Optional[int] = None,
    flags: int = 0x8180,
    answers: Optional[List[Tuple[int, bytes]]] = None,
    use_pointer: bool = True,
) -> bytes:
    q_txid = struct.unpack("!H", query_pkt[:2])[0]
    resp_txid = q_txid if txid is None else txid
    question = query_pkt[12:]
    ans_list = answers or []
    header = struct.pack("!HHHHHH", resp_txid, flags, 1, len(ans_list), 0, 0)
    body = bytearray()
    for rtype, rdata in ans_list:
        if use_pointer:
            body.extend(b"\xc0\x0c")  # pointer to offset 12 (QNAME)
        else:
            body.extend(question[:-4])
        body.extend(struct.pack("!HHIH", rtype, 1, 60, len(rdata)))
        body.extend(rdata)
    return header + question + bytes(body)


# --- DNS tests ---


def test_encode_and_parse_dns_a_and_aaaa():
    txid, pkt_a = encode_dns_query("example.com", "A", txid=0x1234)
    assert txid == 0x1234
    resp_a = _build_dns_response(pkt_a, answers=[(1, ipaddress.IPv4Address("93.184.216.34").packed)])
    assert parse_dns_response(resp_a, 0x1234, 1) == ["93.184.216.34"]

    txid6, pkt_aaaa = encode_dns_query("example.com", "AAAA", txid=0x5678)
    resp_aaaa = _build_dns_response(
        pkt_aaaa,
        answers=[(28, ipaddress.IPv6Address("2606:2800:220:1:248:1893:25c8:1946").packed)],
    )
    assert parse_dns_response(resp_aaaa, txid6, 28) == ["2606:2800:220:1:248:1893:25c8:1946"]


def test_decode_dns_name_compression_and_loop_guard():
    # Cyclic pointer at offset 0 pointing to offset 0
    cyclic = b"\xc0\x00"
    with pytest.raises(ValueError, match="cyclic"):
        decode_dns_name(cyclic, 0)

    # Out-of-bounds pointer
    oob = b"\xc0\x50"
    with pytest.raises(ValueError, match="invalid or cyclic"):
        decode_dns_name(oob, 0)

    # Valid pointer chain: offset 0 = "com\0", offset 5 = "example" + ptr(0)
    pkt = b"\x03com\x00\x07example\xc0\x00"
    name, next_off = decode_dns_name(pkt, 5)
    assert name == "example.com"
    assert next_off == len(pkt)


def test_parse_dns_response_errors():
    txid, pkt = encode_dns_query("example.com", "A", txid=0x1111)

    # txid mismatch
    resp_bad_txid = _build_dns_response(pkt, txid=0x2222, answers=[(1, b"\x01\x01\x01\x01")])
    with pytest.raises(ValueError, match="transaction ID mismatch"):
        parse_dns_response(resp_bad_txid, txid, 1)

    # QR=0 (not a response)
    resp_qr0 = _build_dns_response(pkt, flags=0x0100)
    with pytest.raises(ValueError, match="not a response"):
        parse_dns_response(resp_qr0, txid, 1)

    # NXDOMAIN (RCODE=3)
    resp_nxdomain = _build_dns_response(pkt, flags=0x8183)
    with pytest.raises(ValueError, match="RCODE=3"):
        parse_dns_response(resp_nxdomain, txid, 1)

    # SERVFAIL (RCODE=2)
    resp_servfail = _build_dns_response(pkt, flags=0x8182)
    with pytest.raises(ValueError, match="RCODE=2"):
        parse_dns_response(resp_servfail, txid, 1)


def test_dns_query_mock_socket_v4_v6_and_timeout():
    sent_packets = []

    class FakeSock:
        def __init__(self, family, socktype):
            self.family = family
            self.timeout = None
            self.connected_addr = None
            self.closed = False

        def settimeout(self, t):
            self.timeout = t

        def connect(self, addr):
            self.connected_addr = addr

        def send(self, data):
            assert self.connected_addr is not None
            sent_packets.append((self.family, data, self.connected_addr))
            self._last_query = data
            return len(data)

        def recv(self, bufsize):
            if addr_mode == "timeout":
                raise socket.timeout("timed out")
            return _build_dns_response(
                self._last_query,
                answers=[(1, ipaddress.IPv4Address("1.2.3.4").packed)],
            )

        def close(self):
            self.closed = True

    addr_mode = "ok"
    with patch("router_monitor.probes.dns.socket.socket", side_effect=FakeSock):
        res_v4 = dns_query("1.1.1.1", "example.com", probe_type="dns_ext")
        assert res_v4.ok is True
        assert res_v4.probe_type == "dns_ext"
        assert res_v4.metadata["answers"] == ["1.2.3.4"]
        assert res_v4.latency_ms is not None and res_v4.latency_ms >= 0.0
        assert res_v4.ts_iso is not None

        res_v6 = dns_query("2606:4700:4700::1111", "example.com", probe_type="dns_ext")
        assert res_v6.ok is True
        assert sent_packets[-1][0] == socket.AF_INET6

        addr_mode = "timeout"
        res_to = dns_query("192.168.0.1", "example.com", timeout=1.5, probe_type="dns_router")
        assert res_to.ok is False
        assert "timeout" in (res_to.error or "").lower()


def test_check_dns_targets_parallel():
    with patch("router_monitor.probes.dns.dns_query") as mock_q:
        mock_q.side_effect = lambda srv, dom, **kw: MagicMock(probe_type=kw["probe_type"], target=srv, ok=True)
        results = check_dns_targets("192.168.0.1", ["1.1.1.1", "8.8.8.8"], "example.com")
        assert len(results) == 3
        assert [(r.probe_type, r.target) for r in results] == [
            ("dns_router", "192.168.0.1"),
            ("dns_ext", "1.1.1.1"),
            ("dns_ext", "8.8.8.8"),
        ]


# --- HTTP tests ---


def _mock_http_response(status_code: int, chunks: List[bytes]) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.iter_content.return_value = iter(chunks)
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def test_http_check_statuses_and_size_cap():
    session = MagicMock()
    session.get.return_value = _mock_http_response(204, [b"ok"])
    with patch("router_monitor.probes.http.requests.Session", return_value=session):
        res = http_check("https://clients3.google.com/generate_204", name="Google 204")
        assert res.ok is True
        assert res.target == "Google 204"
        assert res.status_code == 204
        assert session.get.call_args.kwargs["allow_redirects"] is False
        session.close.assert_called_once()

    # 302 redirect is not followed (SSRF prevention)
    session302 = MagicMock()
    session302.get.return_value = _mock_http_response(302, [])
    with patch("router_monitor.probes.http.requests.Session", return_value=session302):
        res302 = http_check("https://example.com")
        assert res302.ok is False
        assert res302.status_code == 302
        assert session302.get.call_args.kwargs["allow_redirects"] is False

    # 500 unexpected status
    session500 = MagicMock()
    session500.get.return_value = _mock_http_response(500, [b"err"])
    with patch("router_monitor.probes.http.requests.Session", return_value=session500):
        res500 = http_check("https://example.com")
        assert res500.ok is False
        assert res500.status_code == 500
        assert "500" in (res500.error or "")

    # Body read capped at 65536 bytes
    session_big = MagicMock()
    big_chunks = [b"x" * 16384 for _ in range(10)]
    session_big.get.return_value = _mock_http_response(200, big_chunks)
    with patch("router_monitor.probes.http.requests.Session", return_value=session_big):
        res_big = http_check("https://example.com")
        assert res_big.ok is True
        assert res_big.metadata["bytes_read"] == 65536


def test_http_check_errors_and_invalid_url():
    res_bad = http_check("ftp://example.com/file")
    assert res_bad.ok is False
    assert "invalid HTTP URL" in (res_bad.error or "")

    session_redir = MagicMock()
    session_redir.get.side_effect = requests.TooManyRedirects("too many")
    with patch("router_monitor.probes.http.requests.Session", return_value=session_redir):
        res_r = http_check("https://example.com")
        assert res_r.ok is False
        assert "redirects" in (res_r.error or "").lower()

    session_to = MagicMock()
    session_to.get.side_effect = requests.Timeout("timed out")
    with patch("router_monitor.probes.http.requests.Session", return_value=session_to):
        res_t = http_check("https://example.com", timeout=3.0)
        assert res_t.ok is False
        assert "timeout" in (res_t.error or "").lower()


def test_check_http_targets_parallel():
    session = MagicMock()
    session.get.side_effect = [
        _mock_http_response(200, [b"a"]),
        _mock_http_response(204, []),
    ]
    with patch("router_monitor.probes.http.requests.Session", return_value=session):
        results = check_http_targets(
            [("CF", "https://1.1.1.1/cdn-cgi/trace"), ("G", "https://clients3.google.com/generate_204")]
        )
        assert len(results) == 2
        assert all(r.ok for r in results)


# --- WAN IP tests ---


def test_parse_wan_ip_response_plain_trace_and_validation():
    assert parse_wan_ip_response("203.0.113.1\n", 4) == "203.0.113.1"
    assert parse_wan_ip_response("fl=12f\nip=203.0.113.5\nts=123\n", 4) == "203.0.113.5"
    assert parse_wan_ip_response("2001:db8::1\n", 6) == "2001:db8::1"
    assert parse_wan_ip_response("ip=2001:0db8::0001\n", 6) == "2001:db8::1"

    # Version mismatch / invalid payloads rejected
    assert parse_wan_ip_response("2001:db8::1", 4) is None
    assert parse_wan_ip_response("203.0.113.1", 6) is None
    assert parse_wan_ip_response("<html>error</html>", 4) is None
    assert parse_wan_ip_response("", 4) is None


def test_fetch_wan_ip_and_check_wan_ips():
    session_v4 = MagicMock()
    session_v4.get.return_value = _mock_http_response(200, [b"ip=198.51.100.42\n"])
    with patch("router_monitor.probes.wan_ip.requests.Session", return_value=session_v4):
        ip, err = fetch_wan_ip("https://1.1.1.1/cdn-cgi/trace", ip_version=4)
        assert (ip, err) == ("198.51.100.42", None)
        assert session_v4.get.call_args.kwargs["allow_redirects"] is False

    # Plaintext http:// URL is rejected for WAN IP probe
    ip_http, err_http = fetch_wan_ip("http://api.ipify.org", ip_version=4)
    assert ip_http is None
    assert "HTTPS" in (err_http or "")

    session_bad = MagicMock()
    session_bad.get.return_value = _mock_http_response(200, [b"not-an-ip"])
    with patch("router_monitor.probes.wan_ip.requests.Session", return_value=session_bad):
        ip, err = fetch_wan_ip("https://api.ipify.org", ip_version=4)
        assert ip is None
        assert "invalid IPv4" in (err or "")

    session_503 = MagicMock()
    session_503.get.return_value = _mock_http_response(503, [b"busy"])
    with patch("router_monitor.probes.wan_ip.requests.Session", return_value=session_503):
        ip, err = fetch_wan_ip("https://api.ipify.org", ip_version=4)
        assert (ip, err) == (None, "HTTP 503")

    with patch("router_monitor.probes.wan_ip.fetch_wan_ip") as mock_fetch:
        mock_fetch.side_effect = lambda url, ip_version=4, timeout=5.0: (
            ("198.51.100.1", None) if ip_version == 4 else ("2001:db8::9", None)
        )
        res = check_wan_ips("https://api.ipify.org", "https://api6.ipify.org")
        assert res == {4: ("198.51.100.1", None), 6: ("2001:db8::9", None)}
        assert check_wan_ips(None, None) == {}


def test_http_and_wan_ip_streaming_wall_clock_deadline():
    # Slow-drip HTTP response exceeds wall-clock deadline across chunks
    session_http = MagicMock()
    session_http.get.return_value = _mock_http_response(200, [b"part1", b"part2"])
    with (
        patch("router_monitor.probes.http.requests.Session", return_value=session_http),
        patch("router_monitor.probes.http.time.monotonic", side_effect=[100.0, 100.1, 106.0]),
    ):
        res = http_check("https://example.com", timeout=5.0)
        assert res.ok is False
        assert "timeout" in (res.error or "").lower()

    # Slow-drip WAN IP response exceeds wall-clock deadline
    session_wan = MagicMock()
    session_wan.get.return_value = _mock_http_response(200, [b"203.0.", b"113.1"])
    with (
        patch("router_monitor.probes.wan_ip.requests.Session", return_value=session_wan),
        patch("router_monitor.probes.wan_ip.time.monotonic", side_effect=[100.0, 106.0]),
    ):
        ip, err = fetch_wan_ip("https://api.ipify.org", ip_version=4, timeout=5.0)
        assert ip is None
        assert "timeout" in (err or "").lower()


def test_parse_dns_response_rejects_truncated_tc_flag():
    import struct

    # QR=1 (0x8000) | TC=1 (0x0200) -> 0x8200
    pkt = struct.pack("!HHHHHH", 0x1234, 0x8200, 0, 0, 0, 0)
    with pytest.raises(ValueError, match="truncated"):
        parse_dns_response(pkt, expected_txid=0x1234, expected_qtype=1)


def test_parse_wan_ip_response_skips_invalid_ip_line_and_falls_back():
    body = "ip=unknown\nip=203.0.113.42\n"
    assert parse_wan_ip_response(body, 4) == "203.0.113.42"


def test_wan_ip_change_key_v4_v6_prefix_and_invalid():
    from router_monitor.probes import wan_ip_change_key

    assert wan_ip_change_key("203.0.113.10", 4) == "203.0.113.10"
    assert wan_ip_change_key("203.0.113.11", 4) == "203.0.113.11"

    # IPv6 temporary address rotation within the same /64 shares the same key
    assert (
        wan_ip_change_key("2400:4051:2f60:cc00:5061:59e2:2e45:6efc", 6)
        == "2400:4051:2f60:cc00::/64"
    )
    assert (
        wan_ip_change_key("2400:4051:2f60:cc00:e8c9:9ff6:a21f:f258", 6)
        == "2400:4051:2f60:cc00::/64"
    )
    # Different /64 prefix produces a different key
    assert (
        wan_ip_change_key("2400:4051:2f60:cc01::1", 6)
        == "2400:4051:2f60:cc01::/64"
    )

    # Malformed input falls back to stripped string
    assert wan_ip_change_key(" not-an-ip ", 6) == "not-an-ip"


def test_dns_query_times_out_when_getaddrinfo_hangs():
    """Muse P1-5: ホスト名 DNS サーバー解決の getaddrinfo がハングしても timeout 以内に復帰すること。"""
    import time

    def slow_getaddrinfo(*args, **kwargs):
        time.sleep(2.0)
        return []

    t0 = time.monotonic()
    with patch("router_monitor.probes.dns.socket.getaddrinfo", side_effect=slow_getaddrinfo):
        res = dns_query("slow.dns.example", "example.com", timeout=0.2)
    elapsed = time.monotonic() - t0
    assert res.ok is False
    assert elapsed < 1.0
    assert "timeout" in (res.error or "").lower()
