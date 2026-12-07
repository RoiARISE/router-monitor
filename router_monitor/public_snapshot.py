"""
公開ステータスページ向けのサニタイズ済みスナップショット生成・検証モジュール。

DashboardService（読み取り専用）からデータを取得し、厳格なホワイトリスト形式で
公開可能な情報のみを抽出する。送信前に必ず assert_snapshot_sanitized() で
IPアドレス・ホスト名・機密キー・ペイロードサイズ上限を検証する。
"""

from __future__ import annotations

import ipaddress
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlparse

from router_monitor.config import Config
from router_monitor.dashboard_service import DashboardService
from router_monitor.events import get_reboot_reason_meta
from router_monitor.storage.sqlite_store import SqliteStore, iso_from_ts

SCHEMA_VERSION = 1
DEFAULT_PUSH_INTERVAL_SECONDS = 180
DEFAULT_MAX_TIMESERIES_POINTS = 96
DEFAULT_MAX_INCIDENTS = 20
DEFAULT_MAX_REBOOTS = 20
MAX_SNAPSHOT_BYTES = 240 * 1024

ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "generated_at",
        "push_interval_seconds",
        "status",
        "quality",
        "history",
    }
)

# 公開プローブ名と DashboardService 内部プローブ名の対応表
PUBLIC_PROBE_MAP: Tuple[Tuple[str, str], ...] = (
    ("icmp_router", "icmp_lan"),
    ("icmp_v4", "icmp_ext_v4"),
    ("icmp_v6", "icmp_ext_v6"),
    ("dns_router", "dns_router"),
    ("dns_ext", "dns_ext"),
    ("http", "http_ext"),
)
PUBLIC_PROBE_KEYS: Tuple[str, ...] = tuple(pub for _, pub in PUBLIC_PROBE_MAP)

FORBIDDEN_KEYS = frozenset(
    {
        "wan_ip",
        "router_lan_ip",
        "entity_id",
        "target",
        "summary",
        "token",
        "password",
        "email",
        "webhook",
        "error",
        "detail",
        "host",
        "hostname",
        "ip",
        "ip_address",
        "previous_ip",
        "address",
    }
)

INCIDENT_KIND_LABELS: Dict[str, str] = {
    "router_lan_quality": "ルーターLAN品質劣化",
    "external_v4_quality": "外部IPv4品質劣化",
    "external_v6_quality": "外部IPv6品質劣化",
    "ipv4_only_down": "IPv4のみ疎通不良",
    "ipv6_only_down": "IPv6のみ疎通不良",
    "dns_router_fail": "ルーターDNS応答不良",
    "dns_ext_fail": "外部DNS応答不良",
    "http_fail": "HTTP疎通不良",
}
DEFAULT_INCIDENT_LABEL = "回線品質イベント"

# プライベート / CGNAT / リンクローカル / ULA / ループバック / 未指定 / 射影IPv6 検出用パターン
_IPV4_CANDIDATE_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_CANDIDATE_RE = re.compile(
    r"(?<![0-9a-fA-F:])(?:"
    r"(?:[0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}"
    r"|(?:[0-9a-fA-F]{1,4}:){6}(?:\d{1,3}\.){3}\d{1,3}"
    r"|(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4})*)?::"
    r"(?:[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{1,4})*)?(?::(?:\d{1,3}\.){3}\d{1,3})?"
    r")(?![0-9a-fA-F:])",
    re.IGNORECASE,
)


def _is_valid_ip_literal(raw_ip: str) -> bool:
    """有効な IPv4 または IPv6 リテラル文字列であれば True を返す。"""
    try:
        ipaddress.ip_address(raw_ip)
        return True
    except ValueError:
        return False


def _is_restricted_ip(raw_ip: str) -> bool:
    """RFC1918 / CGNAT / link-local / ULA / loopback / unspecified / IPv4-mapped に該当するか判定する。"""
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv4Address):
        cgnat = ipaddress.IPv4Network("100.64.0.0/10")
        return (
            addr.is_private
            or addr.is_link_local
            or addr.is_loopback
            or addr.is_unspecified
            or addr in cgnat
        )

    if addr.ipv4_mapped is not None:
        return True

    return addr.is_private or addr.is_link_local or addr.is_loopback or addr.is_unspecified


def _derive_monitor_state(monitor: Dict[str, Any]) -> str:
    if not monitor.get("alive") or monitor.get("last_ping_at") is None:
        return "offline"
    if monitor.get("router_ok") is False:
        return "down"
    if monitor.get("external_ok") is False:
        return "degraded"
    return "ok"


def _sanitize_latest_sample(sample: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(sample, dict):
        return None
    ts_val = sample.get("ts_iso")
    if not isinstance(ts_val, str) or not ts_val:
        raw_ts = sample.get("ts")
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
            ts_val = iso_from_ts(float(raw_ts))
        else:
            ts_val = None
    return {
        "ts": ts_val,
        "ok": bool(sample.get("ok")),
        "latency_ms": sample.get("latency_ms"),
        "loss_pct": sample.get("loss_pct"),
        "jitter_ms": sample.get("jitter_ms"),
    }


def _sanitize_status_bars(raw_bars: Dict[str, Any]) -> Dict[str, Any]:
    raw_series = raw_bars.get("series") if isinstance(raw_bars, dict) else {}
    if not isinstance(raw_series, dict):
        raw_series = {}

    series: Dict[str, List[Dict[str, Any]]] = {}
    for internal_key, public_key in PUBLIC_PROBE_MAP:
        slots = raw_series.get(internal_key)
        if not isinstance(slots, list):
            slots = []
        sanitized_slots: List[Dict[str, Any]] = []
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            sanitized_slots.append(
                {
                    "ts": slot.get("slot_start_iso"),
                    "status": slot.get("status", "none"),
                    "samples": int(slot.get("samples", 0) or 0),
                    "avg_latency_ms": slot.get("avg_latency_ms"),
                    "avg_loss_pct": slot.get("avg_loss_pct"),
                }
            )
        series[public_key] = sanitized_slots

    return {
        "slot_minutes": int(raw_bars.get("slot_minutes", 30) or 30),
        "slots_count": int(raw_bars.get("slots_count", 48) or 48),
        "series": series,
    }


def _sanitize_timeseries_points(
    points: List[Dict[str, Any]],
    max_points: int,
) -> List[Dict[str, Any]]:
    downsampled = DashboardService._downsample_points(points, max_points=max_points)
    out: List[Dict[str, Any]] = []
    for pt in downsampled:
        if not isinstance(pt, dict):
            continue
        ts_iso = pt.get("ts_iso")
        if not isinstance(ts_iso, str) or not ts_iso:
            raw_ts = pt.get("ts")
            if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
                ts_iso = iso_from_ts(float(raw_ts))
            else:
                ts_iso = None
        out.append(
            {
                "ts": ts_iso,
                "latency_ms": pt.get("latency_ms"),
                "loss_pct": pt.get("loss_pct"),
                "jitter_ms": pt.get("jitter_ms"),
                "ok": bool(pt.get("ok")),
            }
        )
    return out


def _sanitize_incident(row: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(row.get("kind") or "unknown")
    started_raw = row.get("started_at")
    resolved_raw = row.get("resolved_at")

    started_iso = row.get("started_at_iso")
    if not isinstance(started_iso, str) or not started_iso:
        started_iso = (
            iso_from_ts(float(started_raw))
            if isinstance(started_raw, (int, float)) and not isinstance(started_raw, bool)
            else None
        )

    ended_iso: Optional[str] = None
    duration_seconds: Optional[float] = None
    status = "open"
    if resolved_raw is not None:
        status = "resolved"
        ended_iso = row.get("resolved_at_iso")
        if not isinstance(ended_iso, str) or not ended_iso:
            if isinstance(resolved_raw, (int, float)) and not isinstance(resolved_raw, bool):
                ended_iso = iso_from_ts(float(resolved_raw))
        if (
            isinstance(started_raw, (int, float))
            and not isinstance(started_raw, bool)
            and isinstance(resolved_raw, (int, float))
            and not isinstance(resolved_raw, bool)
        ):
            duration_seconds = max(0.0, round(float(resolved_raw) - float(started_raw), 1))

    return {
        "started_at": started_iso,
        "ended_at": ended_iso,
        "duration_seconds": duration_seconds,
        "kind": kind,
        "label": INCIDENT_KIND_LABELS.get(kind, DEFAULT_INCIDENT_LABEL),
        "severity": str(row.get("severity") or "info"),
        "status": status,
    }


def _sanitize_reboot(entry: Dict[str, Any]) -> Dict[str, Any]:
    ts_iso = entry.get("timestamp") or entry.get("ts_iso")
    raw_reason = entry.get("reason")
    if isinstance(raw_reason, str) and raw_reason.strip():
        reason_code = raw_reason.strip()
    else:
        reason_code = "unknown"
    reason_meta = get_reboot_reason_meta(reason_code)
    return {
        "ts_iso": ts_iso if isinstance(ts_iso, str) else None,
        "reason_code": reason_code,
        "reason_label": reason_meta["short"],
    }


def collect_forbidden_values(config: Config) -> List[str]:
    """設定および SQLite (wan_ip_history) から公開禁止文字列を収集する。"""
    values: Set[str] = set()

    def _add(val: Optional[str]) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s:
                values.add(s)

    _add(config.ping_targets.router_lan_ip)
    _add(config.home_assistant.entity_id)
    _add(config.home_assistant.base_url)
    try:
        parsed_ha = urlparse(config.home_assistant.base_url)
        _add(parsed_ha.hostname)
    except ValueError:
        pass

    _add(config.home_assistant.token)
    _add(config.notify.discord_webhook_url)
    _add(config.notify.misskey_api_token)
    _add(config.notify.misskey_instance_url)

    # 監視先の独自ホスト名・URL 等も禁止値として収集し、将来の項目追加時にも漏洩を防ぐ
    for ext_host in config.ping_targets.external:
        _add(ext_host)
    qm = getattr(config, "quality_monitor", None)
    if qm is not None:
        dns_cfg = getattr(qm, "dns", None)
        if dns_cfg is not None:
            _add(getattr(dns_cfg, "query_domain", None))
            for srv in getattr(dns_cfg, "external_servers", ()):
                _add(srv)
        http_cfg = getattr(qm, "http", None)
        if http_cfg is not None:
            for tgt in getattr(http_cfg, "targets", ()):
                url_val = getattr(tgt, "url", None)
                _add(url_val)
                if isinstance(url_val, str) and url_val:
                    try:
                        _add(urlparse(url_val).hostname)
                    except ValueError:
                        pass

    st = config.storage
    if st.enabled and st.sqlite_path:
        db_file = Path(st.sqlite_path)
        wan_ip_cfg = getattr(getattr(config, "quality_monitor", None), "wan_ip", None)
        wan_ip_enabled = bool(wan_ip_cfg and getattr(wan_ip_cfg, "enabled", False))
        try:
            store = SqliteStore(st.sqlite_path, read_only=True)
            try:
                latest_wips = store.get_latest_wan_ips()
                for row in latest_wips.values():
                    _add(row.get("ip_address"))
                    _add(row.get("previous_ip"))
                for row in store.get_wan_ip_history(limit=500):
                    _add(row.get("ip_address"))
                    _add(row.get("previous_ip"))
            finally:
                store.close()
        except Exception as exc:
            if wan_ip_enabled and db_file.exists():
                raise RuntimeError(
                    f"WAN IP 履歴の検証用読み取りに失敗しました ({db_file}): {exc}"
                ) from exc
            # DB 未作成時や wan_ip 無効時は静的検査のみ続行する

    return sorted(values)


def _walk_collect_string_values(obj: Any, out: List[str]) -> None:
    """スナップショット内のリーフ文字列値のみを再帰的に収集する（JSON キー名は除外）。"""
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _walk_collect_string_values(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _walk_collect_string_values(item, out)


def _walk_check_forbidden_keys(obj: Any, path: str = "$") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = str(k).lower()
            if key_lower in FORBIDDEN_KEYS:
                raise ValueError(f"forbidden key detected at {path}.{k}")
            _walk_check_forbidden_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _walk_check_forbidden_keys(item, f"{path}[{idx}]")


def assert_snapshot_sanitized(
    snapshot: Dict[str, Any],
    *,
    forbidden_values: Optional[Iterable[str]] = None,
    max_bytes: int = MAX_SNAPSHOT_BYTES,
) -> None:
    """公開スナップショットに機密情報・禁止キー・プライベートIP・サイズ超過がないか厳格に検証する。"""
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a dict")

    keys = set(snapshot.keys())
    if keys != ALLOWED_TOP_LEVEL_KEYS:
        extra = sorted(keys - ALLOWED_TOP_LEVEL_KEYS)
        missing = sorted(ALLOWED_TOP_LEVEL_KEYS - keys)
        raise ValueError(
            f"snapshot top-level keys mismatch (extra={extra}, missing={missing})"
        )

    _walk_check_forbidden_keys(snapshot)

    serialized = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    payload_bytes = serialized.encode("utf-8")
    if len(payload_bytes) > max_bytes:
        raise ValueError(
            f"snapshot exceeds max size: {len(payload_bytes)} > {max_bytes} bytes"
        )

    if forbidden_values:
        leaf_strings: List[str] = []
        _walk_collect_string_values(snapshot, leaf_strings)
        leaf_strings_lower = [s.lower() for s in leaf_strings]
        for raw_val in forbidden_values:
            if not isinstance(raw_val, str):
                continue
            val = raw_val.strip()
            if not val:
                continue
            val_lower = val.lower()
            # 短い単純単語（例: HA ホスト名 "router" / "monitor" / "status"）は完全一致のみ検査し、
            # JSON キーや固定ラベルへの誤爆を防ぐ。トークン・URL・IP・ドット付きホスト名は部分一致で厳格拒否。
            is_short_word = len(val_lower) < 8 and not any(ch in val_lower for ch in (".", ":", "/", "@"))
            if is_short_word:
                if any(s == val_lower for s in leaf_strings_lower):
                    raise ValueError("forbidden value detected in serialized snapshot")
            else:
                if any(val_lower in s for s in leaf_strings_lower):
                    raise ValueError("forbidden value detected in serialized snapshot")

    # Worker 側と方針を統一し、公開スナップショットにはプライベート・グローバル問わず IP リテラル全般を許可しない
    for match in _IPV4_CANDIDATE_RE.finditer(serialized):
        candidate = match.group(0)
        if _is_valid_ip_literal(candidate):
            raise ValueError(f"restricted IPv4 literal detected in snapshot: {candidate}")

    for match in _IPV6_CANDIDATE_RE.finditer(serialized):
        candidate = match.group(0)
        if _is_valid_ip_literal(candidate):
            raise ValueError(f"restricted IPv6 literal detected in snapshot: {candidate}")


def build_public_snapshot(
    config: Config,
    *,
    service: Optional[DashboardService] = None,
    push_interval_seconds: int = DEFAULT_PUSH_INTERVAL_SECONDS,
    now: Optional[datetime] = None,
    max_timeseries_points: int = DEFAULT_MAX_TIMESERIES_POINTS,
    max_incidents: int = DEFAULT_MAX_INCIDENTS,
    max_reboots: int = DEFAULT_MAX_REBOOTS,
    sanitize: bool = True,
    extra_forbidden_values: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """DashboardService から公開用スナップショット（schema_version=1）を構築する。"""
    ref_now = now or datetime.now().astimezone()
    svc = service or DashboardService(config)

    summary_data = svc.get_summary(now=ref_now).data
    monitor = summary_data.get("monitor") or {}
    stability = summary_data.get("stability") or {}
    ping = summary_data.get("ping") or {}
    reboot = summary_data.get("reboot") or {}

    status_section: Dict[str, Any] = {
        "monitor_state": _derive_monitor_state(monitor),
        "router_ok": monitor.get("router_ok"),
        "external_ok": monitor.get("external_ok"),
        "stability_level": summary_data.get("stability_level"),
        "stability_label": summary_data.get("stability_label"),
        "today_date": summary_data.get("date"),
        "today_success_rate": stability.get("success_rate"),
        "today_cycles": int(ping.get("total_cycles", 0) or 0),
        "today_router_failures": int(ping.get("router_false", 0) or 0),
        "today_external_failures": int(ping.get("external_false", 0) or 0),
        "today_reboots": int(reboot.get("today", 0) or 0),
        "month_reboots": int(reboot.get("month", 0) or 0),
        "total_reboots": int(reboot.get("total", 0) or 0),
    }

    quality_overview = svc.get_quality_overview(now=ref_now).data
    raw_latest = quality_overview.get("latest") or {}
    latest_section: Dict[str, Optional[Dict[str, Any]]] = {
        public_key: _sanitize_latest_sample(raw_latest.get(internal_key))
        for internal_key, public_key in PUBLIC_PROBE_MAP
    }

    bars_section = _sanitize_status_bars(quality_overview.get("status_bars_24h") or {})

    timeseries_section: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
        "24h": {},
        "7d": {},
    }
    for range_key in ("24h", "7d"):
        for internal_key, public_key in PUBLIC_PROBE_MAP:
            ts_data = svc.get_quality_timeseries(
                internal_key,
                range_key,
                now=ref_now,
            ).data
            raw_points = ts_data.get("points") or []
            timeseries_section[range_key][public_key] = _sanitize_timeseries_points(
                raw_points,
                max_points=max_timeseries_points,
            )

    quality_section: Dict[str, Any] = {
        "available": bool(quality_overview.get("available")),
        "latest": latest_section,
        "status_bars_24h": bars_section,
        "timeseries": timeseries_section,
    }

    raw_incidents = svc.get_incidents(raw_limit=max_incidents).data
    if not isinstance(raw_incidents, list):
        raw_incidents = []
    recent_incidents = [
        _sanitize_incident(row)
        for row in raw_incidents[:max_incidents]
        if isinstance(row, dict)
    ]

    raw_reboots = svc.get_reboots(raw_limit=max_reboots).data
    if not isinstance(raw_reboots, list):
        raw_reboots = []
    recent_reboots = [
        _sanitize_reboot(entry)
        for entry in raw_reboots[:max_reboots]
        if isinstance(entry, dict)
    ]

    snapshot: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": ref_now.isoformat(),
        "push_interval_seconds": int(push_interval_seconds),
        "status": status_section,
        "quality": quality_section,
        "history": {
            "recent_incidents": recent_incidents,
            "recent_reboots": recent_reboots,
        },
    }

    if sanitize:
        forbidden = collect_forbidden_values(config)
        if extra_forbidden_values:
            forbidden.extend(str(v) for v in extra_forbidden_values if v)
        assert_snapshot_sanitized(snapshot, forbidden_values=forbidden)

    return snapshot
