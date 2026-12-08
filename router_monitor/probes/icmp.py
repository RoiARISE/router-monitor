"""
複数パケット ICMP プローブ（IPv4 / IPv6・パケロス・ジッター計測対応）。
"""

import concurrent.futures
import logging
import re
import statistics
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Sequence, Tuple

from router_monitor.checkers import _safe_subprocess_env, is_ping_network_error
from router_monitor.probes.types import ProbeResult

_log = logging.getLogger(__name__)

_STATS_RE = re.compile(
    r"(\d+)\s+packets\s+transmitted,\s+(\d+)\s+(?:packets\s+)?received,.*?(\d+(?:\.\d+)?)%\s+packet\s+loss"
)
_RTT_SUMMARY_RE = re.compile(
    r"(?:rtt|round-trip)\s+min/avg/max/(?:mdev|stddev)\s*=\s*"
    r"(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)\s*ms"
)
_RTT_LINE_RE = re.compile(r"\btime[=<]\s*(\d+(?:\.\d+)?)\s*ms")


def _safe_float(raw: str) -> Optional[float]:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None
_HOST_RE = re.compile(r"^[A-Za-z0-9.:_-]+$")
_MIN_INTERVAL_MS = 200


def _is_valid_host(host: object) -> bool:
    """ホスト名/IPアドレスの妥当性を検証する（オプション注入・制御文字防止）。"""
    if not isinstance(host, str) or not host or len(host) > 253:
        return False
    if host.startswith("-"):
        return False
    return bool(_HOST_RE.match(host))


def _now_timestamps() -> Tuple[float, str]:
    now = time.time()
    return now, datetime.fromtimestamp(now, tz=timezone.utc).astimezone().isoformat()


def parse_ping_output(output: str) -> Dict[str, Any]:
    """
    iputils Linux `ping`（および BSD/macOS 形式）の出力を解析する。

    戻り値キー:
      - transmitted: Optional[int]
      - received: Optional[int]
      - loss_pct: Optional[float]
      - rtt_min_ms: Optional[float]
      - rtt_avg_ms: Optional[float]
      - rtt_max_ms: Optional[float]
      - jitter_ms: Optional[float]
    """
    result: Dict[str, Any] = {
        "transmitted": None,
        "received": None,
        "loss_pct": None,
        "rtt_min_ms": None,
        "rtt_avg_ms": None,
        "rtt_max_ms": None,
        "jitter_ms": None,
    }
    if not isinstance(output, str) or not output:
        return result

    stats_match = _STATS_RE.search(output)
    if stats_match:
        result["transmitted"] = int(stats_match.group(1))
        result["received"] = int(stats_match.group(2))
        result["loss_pct"] = _safe_float(stats_match.group(3))

    summary_match = _RTT_SUMMARY_RE.search(output)
    if summary_match:
        result["rtt_min_ms"] = _safe_float(summary_match.group(1))
        result["rtt_avg_ms"] = _safe_float(summary_match.group(2))
        result["rtt_max_ms"] = _safe_float(summary_match.group(3))
        result["jitter_ms"] = _safe_float(summary_match.group(4))
        return result

    vals = [v for raw in _RTT_LINE_RE.findall(output) if (v := _safe_float(raw)) is not None]
    if vals:
        result["rtt_min_ms"] = min(vals)
        result["rtt_avg_ms"] = round(sum(vals) / len(vals), 3)
        result["rtt_max_ms"] = max(vals)
        result["jitter_ms"] = round(statistics.pstdev(vals), 3) if len(vals) > 1 else 0.0

    return result


def ping_detailed(
    host: str,
    *,
    count: int = 4,
    timeout: int = 2,
    interval_ms: int = 200,
    ip_version: Optional[int] = None,
    probe_type: str = "icmp",
) -> ProbeResult:
    """
    `host` へ複数パケットの ICMP echo を送信し、`ProbeResult` を返す。

    `received > 0` を `ok=True` として扱う（部分パケロスでは `ok=True` かつ `loss_pct > 0`）。
    """
    ts, ts_iso = _now_timestamps()
    meta: Dict[str, Any] = {"ip_version": ip_version} if ip_version is not None else {}

    if not _is_valid_host(host):
        return ProbeResult(
            probe_type=probe_type,
            target=host if isinstance(host, str) else "",
            ok=False,
            loss_pct=100.0,
            transmitted=count,
            received=0,
            error="invalid host",
            metadata=meta,
            ts=ts,
            ts_iso=ts_iso,
            probe_error=True,
        )

    if ip_version not in (None, 4, 6):
        return ProbeResult(
            probe_type=probe_type,
            target=host,
            ok=False,
            loss_pct=100.0,
            transmitted=count,
            received=0,
            error=f"invalid ip_version: {ip_version}",
            metadata=meta,
            ts=ts,
            ts_iso=ts_iso,
            probe_error=True,
        )

    safe_count = max(1, int(count))
    safe_timeout = max(1, int(timeout))
    clamped_interval_ms = max(_MIN_INTERVAL_MS, int(interval_ms))
    interval_sec = clamped_interval_ms / 1000.0

    cmd = ["ping", "-n"]
    if ip_version == 4:
        cmd.append("-4")
    elif ip_version == 6:
        cmd.append("-6")
    cmd.extend(["-c", str(safe_count), "-W", str(safe_timeout)])
    if safe_count > 1:
        interval_str = f"{interval_sec:.3f}".rstrip("0").rstrip(".")
        cmd.extend(["-i", interval_str])
    cmd.extend(["--", host])

    send_duration = (safe_count - 1) * interval_sec if safe_count > 1 else 0.0
    proc_timeout = max(float(safe_timeout + 2), send_duration + safe_timeout + 2.0)

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_safe_subprocess_env(),
            timeout=proc_timeout,
        )
    except subprocess.TimeoutExpired:
        return ProbeResult(
            probe_type=probe_type,
            target=host,
            ok=False,
            loss_pct=100.0,
            transmitted=safe_count,
            received=0,
            error=f"ping timeout after {proc_timeout:.1f}s",
            metadata=meta,
            ts=ts,
            ts_iso=ts_iso,
        )
    except FileNotFoundError:
        return ProbeResult(
            probe_type=probe_type,
            target=host,
            ok=False,
            loss_pct=100.0,
            transmitted=safe_count,
            received=0,
            error="'ping' command not found",
            metadata=meta,
            ts=ts,
            ts_iso=ts_iso,
            probe_error=True,
        )
    except Exception as exc:
        _log.debug("ping_detailed failed for %s: %s", host, exc)
        return ProbeResult(
            probe_type=probe_type,
            target=host,
            ok=False,
            loss_pct=100.0,
            transmitted=safe_count,
            received=0,
            error=str(exc),
            metadata=meta,
            ts=ts,
            ts_iso=ts_iso,
            probe_error=True,
        )

    parsed = parse_ping_output(proc.stdout or "")
    transmitted = parsed["transmitted"]
    received = parsed["received"]
    loss_pct = parsed["loss_pct"]

    if received is not None:
        ok = received > 0
    else:
        ok = proc.returncode == 0

    stderr_text = proc.stderr.strip() if isinstance(proc.stderr, str) else ""
    probe_error = (
        not ok
        and proc.returncode >= 2
        and transmitted is None
        and received is None
        and not is_ping_network_error(stderr_text)
    )

    if not ok and loss_pct is None:
        loss_pct = 100.0

    error: Optional[str] = None
    if not ok:
        if stderr_text:
            error = stderr_text
        elif received == 0:
            error = "100% packet loss"
        else:
            error = f"ping failed with exit code {proc.returncode}"

    return ProbeResult(
        probe_type=probe_type,
        target=host,
        ok=ok,
        latency_ms=parsed["rtt_avg_ms"],
        rtt_min_ms=parsed["rtt_min_ms"],
        rtt_max_ms=parsed["rtt_max_ms"],
        jitter_ms=parsed["jitter_ms"],
        loss_pct=loss_pct,
        error=error,
        transmitted=transmitted if transmitted is not None else safe_count,
        received=received if received is not None else (0 if not ok else None),
        metadata=meta,
        ts=ts,
        ts_iso=ts_iso,
        probe_error=probe_error,
    )


def ping_targets_detailed(
    targets: Sequence[Tuple[str, str, Optional[int]]],
    *,
    count: int = 4,
    timeout: int = 2,
    interval_ms: int = 200,
) -> Dict[Tuple[str, str], ProbeResult]:
    """
    複数ターゲット `(probe_type, host, ip_version)` へ並列で ping を実行し、
    `{(probe_type, host): ProbeResult}` を返す。
    """
    unique_targets = list(dict.fromkeys(targets))
    if not unique_targets:
        return {}

    if len(unique_targets) == 1:
        probe_type, host, ip_version = unique_targets[0]
        return {
            (probe_type, host): ping_detailed(
                host,
                count=count,
                timeout=timeout,
                interval_ms=interval_ms,
                ip_version=ip_version,
                probe_type=probe_type,
            )
        }

    max_workers = min(len(unique_targets), 8)
    results: Dict[Tuple[str, str], ProbeResult] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_key = {
            executor.submit(
                ping_detailed,
                host,
                count=count,
                timeout=timeout,
                interval_ms=interval_ms,
                ip_version=ip_version,
                probe_type=probe_type,
            ): (probe_type, host)
            for probe_type, host, ip_version in unique_targets
        }
        for future, key in future_to_key.items():
            results[key] = future.result()
    return results
