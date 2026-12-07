"""
HTTP/HTTPS L7 到達性・応答時間プローブ（既存 `requests` を使用）。
"""

import concurrent.futures
import time
from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests

from router_monitor.probes.types import ProbeResult

_MAX_BODY_BYTES = 65536


def _now_timestamps() -> Tuple[float, str]:
    now = time.time()
    return now, datetime.fromtimestamp(now, tz=timezone.utc).astimezone().isoformat()


def _is_http_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def http_check(
    url: str,
    *,
    name: Optional[str] = None,
    expected_status: Sequence[int] = (200, 204),
    timeout: float = 5.0,
    probe_type: str = "http",
) -> ProbeResult:
    """指定 URL へ HTTP GET を送信し、到達性・ステータス・応答時間を計測する。"""
    ts, ts_iso = _now_timestamps()
    target = name or url

    if not _is_http_url(url):
        return ProbeResult(
            probe_type=probe_type,
            target=target,
            ok=False,
            error=f"invalid HTTP URL: {url!r}",
            metadata={"url": url},
            ts=ts,
            ts_iso=ts_iso,
        )

    session = requests.Session()
    try:
        t0 = time.monotonic()
        deadline = t0 + timeout
        connect_timeout = min(5.0, float(timeout))
        with session.get(
            url,
            timeout=(connect_timeout, float(timeout)),
            allow_redirects=False,
            stream=True,
        ) as resp:
            read_bytes = 0
            raw_sock = getattr(getattr(resp.raw, "_fp", None), "fp", None)
            sock_obj = getattr(raw_sock, "raw", None)
            sock_handle = getattr(sock_obj, "_sock", None)
            for chunk in resp.iter_content(chunk_size=8192):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ProbeResult(
                        probe_type=probe_type,
                        target=target,
                        ok=False,
                        error=f"HTTP timeout after {timeout}s",
                        metadata={"url": url},
                        ts=ts,
                        ts_iso=ts_iso,
                    )
                if sock_handle is not None and hasattr(sock_handle, "settimeout"):
                    try:
                        sock_handle.settimeout(remaining)
                    except OSError:
                        pass
                if not chunk:
                    continue
                read_bytes += len(chunk)
                if read_bytes >= _MAX_BODY_BYTES:
                    break
            latency_ms = round((time.monotonic() - t0) * 1000.0, 3)
            ok = resp.status_code in expected_status
            return ProbeResult(
                probe_type=probe_type,
                target=target,
                ok=ok,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                error=None if ok else f"unexpected status {resp.status_code}",
                metadata={"url": url, "bytes_read": min(read_bytes, _MAX_BODY_BYTES)},
                ts=ts,
                ts_iso=ts_iso,
            )
    except requests.TooManyRedirects as exc:
        return ProbeResult(
            probe_type=probe_type,
            target=target,
            ok=False,
            error=f"too many redirects: {exc}",
            metadata={"url": url},
            ts=ts,
            ts_iso=ts_iso,
        )
    except requests.Timeout:
        return ProbeResult(
            probe_type=probe_type,
            target=target,
            ok=False,
            error=f"HTTP timeout after {timeout}s",
            metadata={"url": url},
            ts=ts,
            ts_iso=ts_iso,
        )
    except Exception as exc:
        return ProbeResult(
            probe_type=probe_type,
            target=target,
            ok=False,
            error=str(exc),
            metadata={"url": url},
            ts=ts,
            ts_iso=ts_iso,
        )
    finally:
        session.close()


def check_http_targets(
    targets: Sequence[Tuple[str, str]],
    *,
    expected_status: Sequence[int] = (200, 204),
    timeout: float = 5.0,
) -> List[ProbeResult]:
    """複数 `(name, url)` ターゲットの HTTP 到達性を並列チェックする。"""
    if not targets:
        return []
    if len(targets) == 1:
        name, url = targets[0]
        return [
            http_check(
                url,
                name=name,
                expected_status=expected_status,
                timeout=timeout,
            )
        ]

    max_workers = min(len(targets), 8)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(
                http_check,
                url,
                name=name,
                expected_status=expected_status,
                timeout=timeout,
            )
            for name, url in targets
        ]
        return [f.result() for f in futures]
