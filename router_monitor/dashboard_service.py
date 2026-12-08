"""
Web ダッシュボードのアプリケーションサービス層。

HTTP トランスポート（ソケット・ヘッダ・認証・圧縮）から分離された、
ログ集計・イベント検索・キャッシュ・ETag 生成・メタデータ構築ロジックを提供する。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from router_monitor.config import Config
from router_monitor.events import (
    DEFAULT_REBOOT_REASON_META,
    EVENT_BADGES,
    EVENT_META,
    REBOOT_REASON_META,
    get_event_label,
    is_notable_event,
)
from router_monitor.logging_utils import (
    _collect_rotated_backups,
    load_jsonl_reverse_with_meta,
    load_state_events_reverse,
)
from router_monitor.stats import (
    DEFAULT_MAX_EVENTS_SCAN,
    STABILITY_GOOD_THRESHOLD,
    STABILITY_WARN_THRESHOLD,
    _parse_entry_datetime,
    _resolve_target_tz,
    calc_success_rate,
    evaluate_stability,
    get_daily_ping_stats,
    get_latest_ping_status,
    get_reboot_stats,
)
from router_monitor.storage.sqlite_store import SqliteStore, iso_from_ts

MAX_EVENTS_LIMIT = 1000
MAX_EVENTS_SCAN = DEFAULT_MAX_EVENTS_SCAN
DEFAULT_EVENTS_LIMIT = 200
DEFAULT_REBOOTS_LIMIT = 200
MAX_REBOOTS_LIMIT = 1000
MAX_FILTER_LEN = 200
DEFAULT_CACHE_SIZE = 128
DEFAULT_CACHE_MAX_BYTES = 16 * 1024 * 1024
CACHE_ENTRY_OVERHEAD_BYTES = 256
VALID_EVENT_MODES = frozenset({"important", "notable", "all"})
QUALITY_PROBE_TYPES = (
    "icmp_router",
    "icmp_v4",
    "icmp_v6",
    "dns_router",
    "dns_ext",
    "http",
)
VALID_QUALITY_PROBES = frozenset(QUALITY_PROBE_TYPES)
QUALITY_RANGE_SECONDS: Dict[str, int] = {
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}
MAX_TIMESERIES_POINTS = 300
DEFAULT_INCIDENTS_LIMIT = 50
MAX_INCIDENTS_LIMIT = 500
DEFAULT_WAN_IP_LIMIT = 20
MAX_WAN_IP_LIMIT = 200

_log = logging.getLogger(__name__)


class ServiceValidationError(ValueError):
    """クライアント入力（クエリパラメータ等）のバリデーションエラー。"""


@dataclass(frozen=True)
class ServiceResponse:
    """サービス層が返すシリアライズ済み API 応答。"""

    data: Any
    payload_bytes: bytes
    etag: str
    extra_headers: Dict[str, str] = field(default_factory=dict)


class BoundedLRUCache:
    """スレッドセーフな上限サイズ付き LRU キャッシュ。

    ``max_size=0`` または ``max_bytes=0`` でキャッシュを無効化できる。
    エントリ数と概算バイト数の両方で上限を設け、巨大なイベント応答や
    品質時系列が単一エントリでメモリを占有し続けるのを防ぐ。
    """

    def __init__(
        self,
        max_size: int = DEFAULT_CACHE_SIZE,
        max_bytes: Optional[int] = DEFAULT_CACHE_MAX_BYTES,
    ) -> None:
        if max_size <= 0 or (max_bytes is not None and max_bytes <= 0):
            self._max_size = 0
        else:
            self._max_size = max_size
        self._max_bytes = max_bytes
        self._data: OrderedDict[Any, Any] = OrderedDict()
        self._sizes: Dict[Any, int] = {}
        self._total_bytes = 0
        self._lock = threading.Lock()

    def get(self, key: Any) -> Tuple[bool, Any]:
        with self._lock:
            if key not in self._data:
                return False, None
            self._data.move_to_end(key)
            return True, self._data[key]

    def set(self, key: Any, value: Any, size: int = 0) -> None:
        if self._max_size == 0:
            return
        entry_size = max(0, int(size))
        with self._lock:
            if key in self._data:
                self._total_bytes -= self._sizes.get(key, 0)
            self._data[key] = value
            self._sizes[key] = entry_size
            self._total_bytes += entry_size
            self._data.move_to_end(key)
            while len(self._data) > self._max_size or (
                self._max_bytes is not None and self._total_bytes > self._max_bytes
            ):
                oldest_key, _ = self._data.popitem(last=False)
                self._total_bytes -= self._sizes.pop(oldest_key, 0)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._sizes.clear()
            self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


def compute_etag(payload: bytes) -> str:
    """ペイロードバイト列から弱い ETag を算出する。"""
    digest = hashlib.sha256(payload).hexdigest()[:20]
    return f'W/"{digest}"'


def file_fingerprint(
    path: Optional[Union[str, Path]],
    *,
    include_rotated: bool = True,
) -> Tuple[Any, ...]:
    """ログファイルとローテーション世代の (st_mtime_ns, st_size, st_ino) フィンガープリントを返す。"""
    if path is None:
        return ()
    p = Path(path)
    items: List[Tuple[Any, ...]] = []
    try:
        st = p.stat()
        items.append((p.name, st.st_mtime_ns, st.st_size, st.st_ino))
    except OSError:
        items.append((p.name, None))

    if include_rotated:
        for backup in _collect_rotated_backups(p):
            try:
                bst = backup.stat()
                items.append((backup.name, bst.st_mtime_ns, bst.st_size, bst.st_ino))
            except OSError:
                items.append((backup.name, None))
    return tuple(items)


def _format_timezone(dt: datetime) -> str:
    tzname = dt.tzname()
    offset = dt.strftime("%z")
    if offset and len(offset) == 5:
        offset_fmt = f"UTC{offset[:3]}:{offset[3:]}"
    else:
        offset_fmt = ""
    if tzname and offset_fmt and tzname != offset_fmt:
        return f"{tzname} ({offset_fmt})"
    return tzname or offset_fmt or "local"


def build_meta_payload(
    refresh_interval_seconds: int = 30,
    *,
    max_events_scan: int = MAX_EVENTS_SCAN,
    max_events_limit: int = MAX_EVENTS_LIMIT,
    max_reboots_limit: int = MAX_REBOOTS_LIMIT,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """フロントエンドが利用する静的・設定メタデータ辞書を構築する。"""
    ref_dt = now or datetime.now().astimezone()
    event_labels = {k: v["label"] for k, v in EVENT_META.items()}
    important_events = [k for k in EVENT_META if k != "ping_cycle"]
    notable_events = list(EVENT_META.keys())
    return {
        "event_badges": dict(EVENT_BADGES),
        "event_labels": event_labels,
        "reboot_reasons": {
            "reasons": dict(REBOOT_REASON_META),
            "default": dict(DEFAULT_REBOOT_REASON_META),
        },
        "important_events": important_events,
        "notable_events": notable_events,
        "refresh_interval_seconds": refresh_interval_seconds,
        "timezone": _format_timezone(ref_dt),
        "max_events_scan": max_events_scan,
        "max_events_limit": max_events_limit,
        "max_reboots_limit": max_reboots_limit,
        "stability_thresholds": {
            "good": STABILITY_GOOD_THRESHOLD,
            "warn": STABILITY_WARN_THRESHOLD,
        },
    }


def _entry_matches_query(entry: Dict[str, Any], q_lower: str) -> bool:
    ev_name = str(entry.get("event") or "")
    if q_lower in ev_name.lower():
        return True
    label = get_event_label(ev_name)
    if q_lower in label.lower():
        return True
    reason = entry.get("reason")
    if isinstance(reason, str) and reason in REBOOT_REASON_META:
        if q_lower in REBOOT_REASON_META[reason]["short"].lower():
            return True
    for k, v in entry.items():
        if k in ("timestamp", "event"):
            continue
        if q_lower in str(k).lower():
            return True
        if v is not None and q_lower in str(v).lower():
            return True
    return False


def _build_event_filter_predicate(
    event_filter: str,
    q_filter: str,
) -> Optional[Callable[[Dict[str, Any]], bool]]:
    if not event_filter and not q_filter:
        return None
    q_lower = q_filter.lower()

    def _pred(entry: Dict[str, Any]) -> bool:
        if event_filter and entry.get("event") != event_filter:
            return False
        if q_lower and not _entry_matches_query(entry, q_lower):
            return False
        return True

    return _pred


def _recompute_monitor_liveness(
    cached_monitor: Dict[str, Any],
    interval_seconds: int,
    now: datetime,
) -> Dict[str, Any]:
    """キャッシュ済み最新 ping 情報から現在時刻基準の age_seconds / alive を再計算する。"""
    result = dict(cached_monitor)
    last_ping_at = result.get("last_ping_at")
    if not last_ping_at:
        result["age_seconds"] = None
        result["alive"] = False
        return result

    target_tz = _resolve_target_tz(now)
    now_aware = now if now.tzinfo is not None else now.replace(tzinfo=target_tz)
    dt = _parse_entry_datetime(last_ping_at, target_tz)
    if dt is None:
        result["age_seconds"] = None
        result["alive"] = False
        return result

    age_seconds = max(0.0, round((now_aware - dt).total_seconds(), 2))
    result["age_seconds"] = age_seconds
    result["alive"] = age_seconds <= max(interval_seconds * 3, 60)
    return result


def _parse_positive_limit(raw_limit: Union[int, str], max_limit: int) -> int:
    if isinstance(raw_limit, bool):
        raise ServiceValidationError("invalid limit")
    if isinstance(raw_limit, int):
        limit = raw_limit
    else:
        try:
            limit = int(str(raw_limit))
        except ValueError as exc:
            raise ServiceValidationError("invalid limit") from exc
    if limit <= 0:
        raise ServiceValidationError("limit must be positive")
    return min(limit, max_limit)


class DashboardService:
    """ログ集計・フィルタリング・LRU キャッシュ・ETag 生成を担うサービス層。"""

    def __init__(
        self,
        config: Config,
        *,
        cache_size: int = DEFAULT_CACHE_SIZE,
        cache_max_bytes: Optional[int] = DEFAULT_CACHE_MAX_BYTES,
        cache_data: bool = True,
        max_events_scan: Optional[int] = None,
        max_events_limit: int = MAX_EVENTS_LIMIT,
        max_reboots_limit: int = MAX_REBOOTS_LIMIT,
        default_reboots_limit: int = DEFAULT_REBOOTS_LIMIT,
    ) -> None:
        self.config = config
        self.cache = BoundedLRUCache(max_size=cache_size, max_bytes=cache_max_bytes)
        # HTTP 応答では payload_bytes / etag だけ使うため、ダッシュボードでは
        # Python の dict ツリーをキャッシュに残さない (cache_data=False)。
        self.cache_data = cache_data
        self._max_events_scan_override = max_events_scan
        self.max_events_limit = max_events_limit
        self.max_reboots_limit = max_reboots_limit
        self.default_reboots_limit = default_reboots_limit

    @property
    def max_events_scan(self) -> int:
        if self._max_events_scan_override is not None:
            return self._max_events_scan_override
        return MAX_EVENTS_SCAN

    def clear_cache(self) -> None:
        self.cache.clear()

    @staticmethod
    def _cache_entry_size(payload_bytes: bytes) -> int:
        return len(payload_bytes) + CACHE_ENTRY_OVERHEAD_BYTES

    def _response_data_for_cache(self, data: Any) -> Any:
        return data if self.cache_data else None

    def get_meta(self, *, now: Optional[datetime] = None) -> ServiceResponse:
        meta = build_meta_payload(
            refresh_interval_seconds=self.config.interval_seconds,
            max_events_scan=self.max_events_scan,
            max_events_limit=self.max_events_limit,
            max_reboots_limit=self.max_reboots_limit,
            now=now,
        )
        payload_bytes = json.dumps(meta, ensure_ascii=False, default=str).encode("utf-8")
        etag = compute_etag(payload_bytes)
        return ServiceResponse(data=meta, payload_bytes=payload_bytes, etag=etag)

    def get_summary(
        self,
        raw_date: Optional[str] = None,
        *,
        now: Optional[datetime] = None,
    ) -> ServiceResponse:
        ref_now = now or datetime.now().astimezone()
        date_arg = (raw_date or "").strip()
        if date_arg:
            if len(date_arg) != 10:
                raise ServiceValidationError("invalid date, expected YYYY-MM-DD")
            try:
                parsed_d = datetime.strptime(date_arg, "%Y-%m-%d").date()
            except ValueError as exc:
                raise ServiceValidationError("invalid date, expected YYYY-MM-DD") from exc
            target_dt = datetime(parsed_d.year, parsed_d.month, parsed_d.day, tzinfo=ref_now.tzinfo)
        else:
            target_dt = ref_now

        date_str = target_dt.date().isoformat()
        events_fp = file_fingerprint(self.config.logging.events_path)
        reboots_fp = file_fingerprint(self.config.logging.reboots_path)

        ping_key = ("summary_ping", date_str)
        hit, cached_ping = self.cache.get(ping_key)
        if hit and cached_ping[0] == events_fp:
            ping = cached_ping[1]
        else:
            ping = get_daily_ping_stats(
                self.config.logging.events_path,
                target_dt,
                state_events_path=self.config.logging.state_events_path,
            )
            self.cache.set(ping_key, (events_fp, ping), size=1024)

        reboot_key = ("summary_reboot", date_str)
        hit, cached_reboot = self.cache.get(reboot_key)
        if hit and cached_reboot[0] == reboots_fp:
            reboot = cached_reboot[1]
        else:
            reboot = get_reboot_stats(self.config.logging.reboots_path, target_dt)
            self.cache.set(reboot_key, (reboots_fp, reboot), size=1024)

        monitor_key = ("summary_monitor", self.config.interval_seconds)
        hit, cached_monitor = self.cache.get(monitor_key)
        if hit and cached_monitor[0] == events_fp:
            monitor = _recompute_monitor_liveness(cached_monitor[1], self.config.interval_seconds, ref_now)
        else:
            monitor = get_latest_ping_status(
                self.config.logging.events_path,
                interval_seconds=self.config.interval_seconds,
                now=ref_now,
            )
            self.cache.set(monitor_key, (events_fp, monitor), size=1024)

        total_cycles = int(ping.get("total_cycles", 0))
        router_false = int(ping.get("router_false", 0))
        external_false = int(ping.get("external_false", 0))
        router_success_rate = calc_success_rate(total_cycles, router_false)
        external_success_rate = calc_success_rate(total_cycles, external_false)
        overall_success_rate = calc_success_rate(total_cycles, max(router_false, external_false))
        stability_level, stability_label = evaluate_stability(
            overall_success_rate,
            total_cycles,
            reboot_count=int(reboot.get("today", 0)),
        )

        summary_obj: Dict[str, Any] = {
            "date": date_str,
            "reboot": reboot,
            "ping": ping,
            "ping_today": ping,
            "monitor": monitor,
            "stability": {
                "level": stability_level,
                "label": stability_label,
                "success_rate": overall_success_rate,
                "router_success_rate": router_success_rate,
                "external_success_rate": external_success_rate,
            },
            "stability_level": stability_level,
            "stability_label": stability_label,
            "interval_seconds": self.config.interval_seconds,
            "last_updated": ref_now.isoformat(),
        }

        etag_basis = {
            "date": date_str,
            "reboot": reboot,
            "ping": ping,
            "interval_seconds": self.config.interval_seconds,
            "monitor": {k: v for k, v in monitor.items() if k != "age_seconds"},
        }
        etag = compute_etag(
            json.dumps(etag_basis, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        )
        payload_bytes = json.dumps(summary_obj, ensure_ascii=False, default=str).encode("utf-8")
        return ServiceResponse(data=summary_obj, payload_bytes=payload_bytes, etag=etag)

    def get_events(
        self,
        raw_limit: Union[int, str] = DEFAULT_EVENTS_LIMIT,
        *,
        raw_mode: Optional[str] = None,
        include_ping: Optional[Union[bool, str]] = None,
        event_filter: str = "",
        q_filter: str = "",
    ) -> ServiceResponse:
        limit = _parse_positive_limit(raw_limit, self.max_events_limit)

        mode_arg = (raw_mode or "").strip().lower()
        if mode_arg:
            if mode_arg not in VALID_EVENT_MODES:
                raise ServiceValidationError("invalid mode")
            mode = mode_arg
        elif include_ping is not None:
            if isinstance(include_ping, bool):
                inc = include_ping
            else:
                inc = str(include_ping).strip().lower() in ("1", "true", "yes")
            mode = "all" if inc else "notable"
        else:
            mode = "important"

        ev_filter = (event_filter or "").strip()
        q_arg = (q_filter or "").strip()
        if len(ev_filter) > MAX_FILTER_LEN or len(q_arg) > MAX_FILTER_LEN:
            raise ServiceValidationError("filter query too long")

        max_scan = self.max_events_scan
        events_fp = file_fingerprint(self.config.logging.events_path)
        state_fp = (
            file_fingerprint(self.config.logging.state_events_path)
            if mode == "important"
            else ()
        )
        cache_key = ("events", mode, limit, max_scan, ev_filter, q_arg.lower())
        hit, cached = self.cache.get(cache_key)
        if hit and cached[0] == events_fp and cached[1] == state_fp:
            events, payload_bytes, etag, truncated = cached[2], cached[3], cached[4], cached[5]
        else:
            extra_pred = _build_event_filter_predicate(ev_filter, q_arg)
            if mode == "important":
                events, truncated = load_state_events_reverse(
                    self.config.logging.events_path,
                    state_events_path=self.config.logging.state_events_path,
                    limit=limit,
                    predicate=extra_pred,
                    max_scan=max_scan,
                )
            elif mode == "notable":
                if extra_pred is None:
                    pred: Callable[[Dict[str, Any]], bool] = is_notable_event
                else:
                    pred = lambda e: is_notable_event(e) and extra_pred(e)  # noqa: E731
                events, truncated = load_jsonl_reverse_with_meta(
                    self.config.logging.events_path,
                    limit=limit,
                    predicate=pred,
                    max_scan=max_scan,
                )
            else:
                events, truncated = load_jsonl_reverse_with_meta(
                    self.config.logging.events_path,
                    limit=limit,
                    predicate=extra_pred,
                    max_scan=max_scan if extra_pred is not None else None,
                )
            payload_bytes = json.dumps(events, ensure_ascii=False, default=str).encode("utf-8")
            etag = compute_etag(payload_bytes + (b"|1" if truncated else b"|0"))
            self.cache.set(
                cache_key,
                (
                    events_fp,
                    state_fp,
                    self._response_data_for_cache(events),
                    payload_bytes,
                    etag,
                    truncated,
                ),
                size=self._cache_entry_size(payload_bytes),
            )

        extra_headers = {
            "X-Events-Truncated": "true" if truncated else "false",
            "X-Events-Max-Scan": str(max_scan),
        }
        return ServiceResponse(
            data=events,
            payload_bytes=payload_bytes,
            etag=etag,
            extra_headers=extra_headers,
        )

    def get_reboots(
        self,
        raw_limit: Optional[Union[int, str]] = None,
    ) -> ServiceResponse:
        effective_raw = self.default_reboots_limit if raw_limit is None else raw_limit
        limit = _parse_positive_limit(effective_raw, self.max_reboots_limit)

        reboots_fp = file_fingerprint(self.config.logging.reboots_path)
        cache_key = ("reboots", limit)
        hit, cached = self.cache.get(cache_key)
        if hit and cached[0] == reboots_fp:
            reboots, payload_bytes, etag = cached[1], cached[2], cached[3]
        else:
            reboots, _ = load_jsonl_reverse_with_meta(self.config.logging.reboots_path, limit=limit)
            payload_bytes = json.dumps(reboots, ensure_ascii=False, default=str).encode("utf-8")
            etag = compute_etag(payload_bytes)
            self.cache.set(
                cache_key,
                (reboots_fp, self._response_data_for_cache(reboots), payload_bytes, etag),
                size=self._cache_entry_size(payload_bytes),
            )

        return ServiceResponse(data=reboots, payload_bytes=payload_bytes, etag=etag)

    # ---- SQLite 読み取り専用 品質・インシデント・WAN IP API ----
    def _sqlite_path_and_fp(self) -> Tuple[Optional[Path], Optional[Tuple[Any, ...]]]:
        st = self.config.storage
        if not st.enabled or not st.sqlite_path:
            return None, None
        db_p = Path(st.sqlite_path)
        if not db_p.is_file():
            return None, None
        return db_p, file_fingerprint(db_p, include_rotated=False)

    def _open_ro_store(self, db_p: Optional[Path]) -> Optional[SqliteStore]:
        if db_p is None:
            return None
        try:
            return SqliteStore(db_p, read_only=True)
        except Exception as exc:
            _log.warning("read-only SqliteStore open failed (%s): %s", db_p, exc)
            return None

    def _probe_warn_ms(self, probe_type: str) -> float:
        thr = self.config.quality_monitor.thresholds
        if probe_type == "icmp_router":
            return float(thr.router_rtt_warn_ms)
        if probe_type in ("icmp_v4", "icmp_v6"):
            return float(thr.external_rtt_warn_ms)
        if probe_type in ("dns_router", "dns_ext"):
            return float(thr.dns_warn_ms)
        return float(thr.http_warn_ms)

    def _build_empty_bars_24h(self, slot_end: int) -> Dict[str, Any]:
        slot_sec = 1800
        start_ts = slot_end - 48 * slot_sec
        series: Dict[str, List[Dict[str, Any]]] = {}
        for ptype in QUALITY_PROBE_TYPES:
            series[ptype] = [
                {
                    "slot_start_iso": iso_from_ts(start_ts + i * slot_sec),
                    "status": "none",
                    "samples": 0,
                    "avg_latency_ms": None,
                    "avg_loss_pct": None,
                }
                for i in range(48)
            ]
        return {"slot_minutes": 30, "slots_count": 48, "series": series}

    @staticmethod
    def _downsample_points(points: List[Dict[str, Any]], max_points: int = MAX_TIMESERIES_POINTS) -> List[Dict[str, Any]]:
        if len(points) <= max_points:
            return points
        t0 = float(points[0]["ts"])
        t1 = float(points[-1]["ts"])
        span = max(1.0, t1 - t0)
        bucket_sec = span / float(max_points)
        buckets: Dict[int, List[Dict[str, Any]]] = {}
        for pt in points:
            idx = min(max_points - 1, max(0, int((float(pt["ts"]) - t0) / bucket_sec)))
            buckets.setdefault(idx, []).append(pt)
        out: List[Dict[str, Any]] = []
        for idx in sorted(buckets):
            grp = buckets[idx]
            lats = [p["latency_ms"] for p in grp if p.get("latency_ms") is not None]
            losses = [p["loss_pct"] for p in grp if p.get("loss_pct") is not None]
            jits = [p["jitter_ms"] for p in grp if p.get("jitter_ms") is not None]
            avg_ts = sum(float(p["ts"]) for p in grp) / len(grp)
            out.append(
                {
                    "ts": avg_ts,
                    "ts_iso": iso_from_ts(avg_ts),
                    "latency_ms": round(sum(lats) / len(lats), 3) if lats else None,
                    "loss_pct": round(sum(losses) / len(losses), 2) if losses else None,
                    "jitter_ms": round(sum(jits) / len(jits), 3) if jits else None,
                    "ok": all(bool(p.get("ok")) for p in grp),
                }
            )
        return out

    def get_quality_overview(self, *, now: Optional[datetime] = None) -> ServiceResponse:
        ref_now = now or datetime.now().astimezone()
        now_ts = ref_now.timestamp()
        slot_sec = 1800
        slot_end = (int(now_ts // slot_sec) + 1) * slot_sec
        start_ts = slot_end - 48 * slot_sec

        db_p, db_fp = self._sqlite_path_and_fp()
        storage_enabled = bool(self.config.storage.enabled)
        cache_key = ("quality_overview",)
        hit, cached = self.cache.get(cache_key)
        if (
            hit
            and cached[0] == db_fp
            and cached[1] == slot_end
            and cached[2] == storage_enabled
        ):
            return ServiceResponse(data=cached[3], payload_bytes=cached[4], etag=cached[5])

        latest: Dict[str, Optional[Dict[str, Any]]] = {p: None for p in QUALITY_PROBE_TYPES}
        wan_ip: Dict[str, Optional[Dict[str, Any]]] = {"v4": None, "v6": None}
        open_incidents: List[Dict[str, Any]] = []
        bars = self._build_empty_bars_24h(slot_end)
        available = False

        store = self._open_ro_store(db_p)
        if store is not None:
            try:
                available = True
                latest_by_probe = store.query_latest_by_probe(QUALITY_PROBE_TYPES)
                for ptype in QUALITY_PROBE_TYPES:
                    latest[ptype] = latest_by_probe.get(ptype)

                wips = store.get_latest_wan_ips()
                wan_ip = {"v4": wips.get(4), "v6": wips.get(6)}
                open_incidents = store.get_open_incidents()

                slot_aggs = store.query_status_bar_slots(start_ts, slot_end, slot_sec)
                loss_warn = float(self.config.quality_monitor.thresholds.packet_loss_warn_pct)
                for ptype in QUALITY_PROBE_TYPES:
                    warn_ms = self._probe_warn_ms(ptype)
                    for idx in range(48):
                        agg = slot_aggs.get((ptype, idx))
                        if not agg:
                            continue
                        n = agg["samples"]
                        ok_cnt = agg["ok_count"]
                        avg_lat = round(agg["avg_latency_ms"], 2) if agg["avg_latency_ms"] is not None else None
                        avg_loss = round(agg["avg_loss_pct"], 2) if agg["avg_loss_pct"] is not None else None
                        if ok_cnt == 0 or (ok_cnt / n) < 0.5:
                            status = "down"
                        elif (
                            ok_cnt < n
                            or (avg_loss is not None and avg_loss >= loss_warn)
                            or (avg_lat is not None and avg_lat >= warn_ms)
                        ):
                            status = "warn"
                        else:
                            status = "ok"
                        slot = bars["series"][ptype][idx]
                        slot["status"] = status
                        slot["samples"] = n
                        slot["avg_latency_ms"] = avg_lat
                        slot["avg_loss_pct"] = avg_loss
            finally:
                store.close()

        data: Dict[str, Any] = {
            "enabled": bool(self.config.storage.enabled),
            "available": available,
            "latest": latest,
            "wan_ip": wan_ip,
            "open_incidents": open_incidents,
            "status_bars_24h": bars,
        }
        payload_bytes = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        etag = compute_etag(payload_bytes)
        if not (db_p is not None and db_p.exists() and not available):
            self.cache.set(
                cache_key,
                (
                    db_fp,
                    slot_end,
                    storage_enabled,
                    self._response_data_for_cache(data),
                    payload_bytes,
                    etag,
                ),
                size=self._cache_entry_size(payload_bytes),
            )
        return ServiceResponse(data=data, payload_bytes=payload_bytes, etag=etag)

    def get_quality_timeseries(
        self,
        probe: str,
        range_str: str = "24h",
        *,
        now: Optional[datetime] = None,
    ) -> ServiceResponse:
        if probe not in VALID_QUALITY_PROBES:
            raise ServiceValidationError(f"invalid probe: {probe}")
        if range_str not in QUALITY_RANGE_SECONDS:
            raise ServiceValidationError(f"invalid range: {range_str}")

        ref_now = now or datetime.now().astimezone()
        now_ts = ref_now.timestamp()
        window_sec = QUALITY_RANGE_SECONDS[range_str]
        since_ts = now_ts - window_sec
        time_bucket = int(now_ts // 60)

        db_p, db_fp = self._sqlite_path_and_fp()
        cache_key = ("quality_ts", probe, range_str)
        hit, cached = self.cache.get(cache_key)
        if hit and cached[0] == db_fp and cached[1] == time_bucket:
            return ServiceResponse(data=cached[2], payload_bytes=cached[3], etag=cached[4])

        points: List[Dict[str, Any]] = []
        reboots: List[Dict[str, Any]] = []

        store = self._open_ro_store(db_p)
        store_opened = store is not None
        if store is not None:
            try:
                if range_str == "30d":
                    since_day = datetime.fromtimestamp(since_ts, tz=timezone.utc).strftime("%Y-%m-%d")
                    daily_rows = store.query_daily_rollups_aggregated(probe, since_day)
                    for r in daily_rows:
                        day_ts = datetime.strptime(r["day"], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
                        points.append(
                            {
                                "ts": day_ts,
                                "ts_iso": iso_from_ts(day_ts),
                                "latency_ms": round(float(r["avg_latency_ms"]), 3) if r["avg_latency_ms"] is not None else None,
                                "loss_pct": round(float(r["avg_loss_pct"]), 2) if r["avg_loss_pct"] is not None else None,
                                "jitter_ms": round(float(r["avg_jitter_ms"]), 3) if r["avg_jitter_ms"] is not None else None,
                                "ok": bool(r["ok_count"] > 0),
                            }
                        )
                    # ロールアップでカバーされていない先頭・末尾区間を raw samples で補完
                    if points:
                        merged: List[Dict[str, Any]] = []
                        first_ts = float(points[0]["ts"])
                        last_ts = float(points[-1]["ts"])
                        if first_ts - since_ts > 86400.0:
                            merged.extend(
                                store.query_probe_samples_bucketed(
                                    probe, since_ts, first_ts - 1.0, max_points=MAX_TIMESERIES_POINTS
                                )
                            )
                        merged.extend(points)
                        if now_ts - (last_ts + 86400.0) > 3600.0:
                            merged.extend(
                                store.query_probe_samples_bucketed(
                                    probe, last_ts + 86400.0, now_ts, max_points=MAX_TIMESERIES_POINTS
                                )
                            )
                        points = merged
                if range_str in ("7d", "30d") and not points:
                    rollup_rows = store.query_hourly_rollups_aggregated(probe, since_ts, now_ts)
                    for r in rollup_rows:
                        bts = float(r["bucket_ts"])
                        points.append(
                            {
                                "ts": bts,
                                "ts_iso": iso_from_ts(bts),
                                "latency_ms": round(float(r["avg_latency_ms"]), 3) if r["avg_latency_ms"] is not None else None,
                                "loss_pct": round(float(r["avg_loss_pct"]), 2) if r["avg_loss_pct"] is not None else None,
                                "jitter_ms": round(float(r["avg_jitter_ms"]), 3) if r["avg_jitter_ms"] is not None else None,
                                "ok": bool(r["ok_count"] > 0),
                            }
                        )
                    # 一部のみロールアップ済み（初回起動・移行直後等）のとき未カバー区間を raw samples で補完
                    if points:
                        merged_h: List[Dict[str, Any]] = []
                        first_ts = float(points[0]["ts"])
                        last_ts = float(points[-1]["ts"])
                        if first_ts - since_ts > 7200.0:
                            merged_h.extend(
                                store.query_probe_samples_bucketed(
                                    probe, since_ts, first_ts - 1.0, max_points=MAX_TIMESERIES_POINTS
                                )
                            )
                        merged_h.extend(points)
                        if now_ts - (last_ts + 3600.0) > 3600.0:
                            merged_h.extend(
                                store.query_probe_samples_bucketed(
                                    probe, last_ts + 3600.0, now_ts, max_points=MAX_TIMESERIES_POINTS
                                )
                            )
                        points = merged_h
                if not points:
                    points = store.query_probe_samples_bucketed(
                        probe, since_ts, now_ts, max_points=MAX_TIMESERIES_POINTS
                    )
                else:
                    points = self._downsample_points(points, MAX_TIMESERIES_POINTS)

                rb_rows = store.query_reboots_range(since_ts, now_ts)
                reboots = [
                    {"ts": r["ts"], "ts_iso": r["ts_iso"], "reason": r["reason"]}
                    for r in rb_rows
                ]
            finally:
                store.close()

        data = {"probe": probe, "range": range_str, "points": points, "reboots": reboots}
        payload_bytes = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        etag = compute_etag(payload_bytes)
        if not (db_p is not None and db_p.exists() and not store_opened):
            self.cache.set(
                cache_key,
                (
                    db_fp,
                    time_bucket,
                    self._response_data_for_cache(data),
                    payload_bytes,
                    etag,
                ),
                size=self._cache_entry_size(payload_bytes),
            )
        return ServiceResponse(data=data, payload_bytes=payload_bytes, etag=etag)

    def get_incidents(
        self,
        raw_limit: Optional[Union[int, str]] = None,
    ) -> ServiceResponse:
        effective = DEFAULT_INCIDENTS_LIMIT if raw_limit is None else raw_limit
        limit = _parse_positive_limit(effective, MAX_INCIDENTS_LIMIT)

        db_p, db_fp = self._sqlite_path_and_fp()
        cache_key = ("incidents", limit)
        hit, cached = self.cache.get(cache_key)
        if hit and cached[0] == db_fp:
            return ServiceResponse(data=cached[1], payload_bytes=cached[2], etag=cached[3])

        incidents: List[Dict[str, Any]] = []
        store = self._open_ro_store(db_p)
        store_opened = store is not None
        if store is not None:
            try:
                incidents = store.get_incidents(limit=limit)
            finally:
                store.close()

        payload_bytes = json.dumps(incidents, ensure_ascii=False, default=str).encode("utf-8")
        etag = compute_etag(payload_bytes)
        if not (db_p is not None and db_p.exists() and not store_opened):
            self.cache.set(
                cache_key,
                (
                    db_fp,
                    self._response_data_for_cache(incidents),
                    payload_bytes,
                    etag,
                ),
                size=self._cache_entry_size(payload_bytes),
            )
        return ServiceResponse(data=incidents, payload_bytes=payload_bytes, etag=etag)

    def get_wan_ip(
        self,
        raw_limit: Optional[Union[int, str]] = None,
    ) -> ServiceResponse:
        effective = DEFAULT_WAN_IP_LIMIT if raw_limit is None else raw_limit
        limit = _parse_positive_limit(effective, MAX_WAN_IP_LIMIT)

        db_p, db_fp = self._sqlite_path_and_fp()
        cache_key = ("wan_ip", limit)
        hit, cached = self.cache.get(cache_key)
        if hit and cached[0] == db_fp:
            return ServiceResponse(data=cached[1], payload_bytes=cached[2], etag=cached[3])

        latest: Dict[str, Optional[Dict[str, Any]]] = {"v4": None, "v6": None}
        history: List[Dict[str, Any]] = []
        store = self._open_ro_store(db_p)
        store_opened = store is not None
        if store is not None:
            try:
                wips = store.get_latest_wan_ips()
                latest = {"v4": wips.get(4), "v6": wips.get(6)}
                history = store.get_wan_ip_history(limit=limit)
            finally:
                store.close()

        data = {"latest": latest, "history": history}
        payload_bytes = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        etag = compute_etag(payload_bytes)
        if not (db_p is not None and db_p.exists() and not store_opened):
            self.cache.set(
                cache_key,
                (
                    db_fp,
                    self._response_data_for_cache(data),
                    payload_bytes,
                    etag,
                ),
                size=self._cache_entry_size(payload_bytes),
            )
        return ServiceResponse(data=data, payload_bytes=payload_bytes, etag=etag)
