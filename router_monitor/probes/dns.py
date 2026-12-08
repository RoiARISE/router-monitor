"""
純 Python RFC 1035 UDP DNS 解決プローブ（標準ライブラリ `socket` のみ使用）。
"""

import concurrent.futures
import ipaddress
import secrets
import socket
import struct
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from router_monitor.probes.types import ProbeResult

_QTYPE_MAP: Dict[str, int] = {"A": 1, "AAAA": 28}
_QCLASS_IN = 1
_MAX_POINTER_JUMPS = 32


def _now_timestamps() -> Tuple[float, str]:
    now = time.time()
    return now, datetime.fromtimestamp(now, tz=timezone.utc).astimezone().isoformat()


def encode_dns_query(
    domain: str,
    record_type: str = "A",
    *,
    txid: Optional[int] = None,
) -> Tuple[int, bytes]:
    """RFC 1035 準拠の最小 DNS UDP クエリパケットを構築し、`(txid, packet)` を返す。"""
    rtype = record_type.upper()
    if rtype not in _QTYPE_MAP:
        raise ValueError(f"unsupported DNS record_type: {record_type!r}")
    if not isinstance(domain, str):
        raise ValueError("domain must be a string")

    cleaned = domain.strip().rstrip(".")
    if not cleaned or len(cleaned) > 253:
        raise ValueError(f"invalid domain: {domain!r}")

    labels = cleaned.split(".")
    encoded_labels = []
    for label in labels:
        raw = label.encode("ascii")
        if not (1 <= len(raw) <= 63):
            raise ValueError(f"invalid DNS label length in {domain!r}")
        encoded_labels.append(bytes([len(raw)]) + raw)

    query_id = secrets.randbelow(65536) if txid is None else (txid & 0xFFFF)
    header = struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
    question = b"".join(encoded_labels) + b"\x00" + struct.pack("!HH", _QTYPE_MAP[rtype], _QCLASS_IN)
    return query_id, header + question


def decode_dns_name(packet: bytes, offset: int) -> Tuple[str, int]:
    """DNS パケット内のドメイン名（圧縮ポインタ含む）をループ保護付きでデコードする。"""
    labels: List[str] = []
    seen_offsets: set[int] = set()
    next_offset = offset
    jumped = False
    jumps = 0
    pkt_len = len(packet)

    while offset < pkt_len:
        length = packet[offset]
        if length == 0:
            if not jumped:
                next_offset = offset + 1
            return ".".join(labels), next_offset

        if (length & 0xC0) == 0xC0:
            if offset + 1 >= pkt_len:
                raise ValueError("truncated DNS compression pointer")
            ptr = ((length & 0x3F) << 8) | packet[offset + 1]
            if ptr >= pkt_len or ptr in seen_offsets:
                raise ValueError("invalid or cyclic DNS compression pointer")
            jumps += 1
            if jumps > _MAX_POINTER_JUMPS:
                raise ValueError("too many DNS compression pointer jumps")
            seen_offsets.add(ptr)
            if not jumped:
                next_offset = offset + 2
                jumped = True
            offset = ptr
            continue

        if (length & 0xC0) != 0:
            raise ValueError("invalid DNS label prefix")

        offset += 1
        if offset + length > pkt_len:
            raise ValueError("truncated DNS label")
        labels.append(packet[offset : offset + length].decode("ascii", errors="replace"))
        offset += length

    raise ValueError("unterminated DNS name")


def parse_dns_response(
    data: bytes,
    expected_txid: int,
    expected_qtype: int,
) -> List[str]:
    """DNS 応答パケットを検証し、一致するレコードの IP アドレス文字列リストを返す。"""
    if len(data) < 12:
        raise ValueError("truncated DNS header")

    txid, flags, qdcount, ancount, _nscount, _arcount = struct.unpack("!HHHHHH", data[:12])
    if txid != expected_txid:
        raise ValueError(f"DNS transaction ID mismatch: expected {expected_txid}, got {txid}")
    if (flags & 0x8000) == 0:
        raise ValueError("DNS packet is not a response (QR=0)")
    if (flags & 0x0200) != 0:
        raise ValueError("DNS response truncated (TC=1)")
    rcode = flags & 0x0F
    if rcode != 0:
        raise ValueError(f"DNS error RCODE={rcode}")

    offset = 12
    for _ in range(qdcount):
        _, offset = decode_dns_name(data, offset)
        if offset + 4 > len(data):
            raise ValueError("truncated DNS question")
        offset += 4

    answers: List[str] = []
    for _ in range(ancount):
        _, offset = decode_dns_name(data, offset)
        if offset + 10 > len(data):
            raise ValueError("truncated DNS answer header")
        rtype, rclass, _ttl, rdlength = struct.unpack("!HHIH", data[offset : offset + 10])
        offset += 10
        if offset + rdlength > len(data):
            raise ValueError("truncated DNS answer rdata")
        rdata = data[offset : offset + rdlength]
        offset += rdlength

        if rclass == _QCLASS_IN and rtype == expected_qtype:
            if rtype == 1 and rdlength == 4:
                answers.append(str(ipaddress.IPv4Address(rdata)))
            elif rtype == 28 and rdlength == 16:
                answers.append(str(ipaddress.IPv6Address(rdata)))

    return answers


def _resolve_udp_target(
    server: str,
    port: int,
    *,
    timeout: float = 2.0,
) -> Tuple[int, Tuple[object, ...]]:
    try:
        addr = ipaddress.ip_address(server)
        if addr.version == 6:
            return socket.AF_INET6, (server, port, 0, 0)
        return socket.AF_INET, (server, port)
    except ValueError:
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(socket.getaddrinfo, server, port, type=socket.SOCK_DGRAM)
        try:
            infos = fut.result(timeout=max(0.1, float(timeout)))
        except concurrent.futures.TimeoutError as exc:
            fut.cancel()
            raise socket.timeout(f"DNS server resolution timeout for {server}") from exc
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if not infos:
            raise OSError(f"cannot resolve DNS server: {server}") from None
        family, _, _, _, sockaddr = infos[0]
        return family, sockaddr


def dns_query(
    server: str,
    domain: str,
    *,
    record_type: str = "A",
    port: int = 53,
    timeout: float = 2.0,
    probe_type: str = "dns_ext",
) -> ProbeResult:
    """指定した DNS サーバーへ UDP クエリを送信し、`ProbeResult` を返す。"""
    ts, ts_iso = _now_timestamps()
    rtype = record_type.upper()
    try:
        txid, query_pkt = encode_dns_query(domain, rtype)
        expected_qtype = _QTYPE_MAP[rtype]
        family, sockaddr = _resolve_udp_target(server, port, timeout=timeout)
    except Exception as exc:
        return ProbeResult(
            probe_type=probe_type,
            target=server,
            ok=False,
            error=str(exc),
            metadata={"domain": domain, "record_type": rtype, "answers": []},
            ts=ts,
            ts_iso=ts_iso,
        )

    sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        sock.settimeout(timeout)
        sock.connect(sockaddr)
        t0 = time.monotonic()
        sock.send(query_pkt)
        resp_data = sock.recv(4096)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
        answers = parse_dns_response(resp_data, txid, expected_qtype)
        ok = len(answers) > 0
        return ProbeResult(
            probe_type=probe_type,
            target=server,
            ok=ok,
            latency_ms=latency_ms,
            error=None if ok else "no matching DNS answers",
            metadata={"domain": domain, "record_type": rtype, "answers": answers},
            ts=ts,
            ts_iso=ts_iso,
        )
    except socket.timeout:
        return ProbeResult(
            probe_type=probe_type,
            target=server,
            ok=False,
            error=f"DNS timeout after {timeout}s",
            metadata={"domain": domain, "record_type": rtype, "answers": []},
            ts=ts,
            ts_iso=ts_iso,
        )
    except Exception as exc:
        return ProbeResult(
            probe_type=probe_type,
            target=server,
            ok=False,
            error=str(exc),
            metadata={"domain": domain, "record_type": rtype, "answers": []},
            ts=ts,
            ts_iso=ts_iso,
        )
    finally:
        sock.close()


def check_dns_targets(
    router_server: Optional[str],
    external_servers: Sequence[str],
    domain: str,
    *,
    timeout: float = 2.0,
    record_type: str = "A",
) -> List[ProbeResult]:
    """ルーター DNS と外部 DNS サーバー群を並列で問い合わせる。"""
    tasks: List[Tuple[str, str]] = []
    if router_server:
        tasks.append(("dns_router", router_server))
    for srv in external_servers:
        tasks.append(("dns_ext", srv))

    unique_tasks = list(dict.fromkeys(tasks))
    if not unique_tasks:
        return []
    if len(unique_tasks) == 1:
        ptype, srv = unique_tasks[0]
        return [
            dns_query(
                srv,
                domain,
                record_type=record_type,
                timeout=timeout,
                probe_type=ptype,
            )
        ]

    max_workers = min(len(unique_tasks), 8)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(
                dns_query,
                srv,
                domain,
                record_type=record_type,
                timeout=timeout,
                probe_type=ptype,
            )
            for ptype, srv in unique_tasks
        ]
        return [f.result() for f in futures]
