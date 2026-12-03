"""
Web ダッシュボードのアプリケーションサービス層。

HTTP トランスポート（ソケット・ヘッダ・認証・圧縮）から分離された、
ログ集計・イベント検索・キャッシュ・ETag 生成・メタデータ構築ロジックを提供する。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
from pathlib import Path
import threading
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

MAX_EVENTS_LIMIT = 1000
MAX_EVENTS_SCAN = DEFAULT_MAX_EVENTS_SCAN
DEFAULT_EVENTS_LIMIT = 200
DEFAULT_REBOOTS_LIMIT = 200
MAX_REBOOTS_LIMIT = 1000
MAX_FILTER_LEN = 200
DEFAULT_CACHE_SIZE = 128
VALID_EVENT_MODES = frozenset({"important", "notable", "all"})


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
    """スレッドセーフな上限サイズ付き LRU キャッシュ。"""

    def __init__(self, max_size: int = DEFAULT_CACHE_SIZE) -> None:
        self._max_size = max(1, max_size)
        self._data: OrderedDict[Any, Any] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any) -> Tuple[bool, Any]:
        with self._lock:
            if key not in self._data:
                return False, None
            self._data.move_to_end(key)
            return True, self._data[key]

    def set(self, key: Any, value: Any) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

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
        max_events_scan: Optional[int] = None,
        max_events_limit: int = MAX_EVENTS_LIMIT,
        max_reboots_limit: int = MAX_REBOOTS_LIMIT,
        default_reboots_limit: int = DEFAULT_REBOOTS_LIMIT,
    ) -> None:
        self.config = config
        self.cache = BoundedLRUCache(max_size=cache_size)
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

        ping_key = ("summary_ping", date_str, events_fp)
        hit, ping = self.cache.get(ping_key)
        if not hit:
            ping = get_daily_ping_stats(self.config.logging.events_path, target_dt)
            self.cache.set(ping_key, ping)

        reboot_key = ("summary_reboot", date_str, reboots_fp)
        hit, reboot = self.cache.get(reboot_key)
        if not hit:
            reboot = get_reboot_stats(self.config.logging.reboots_path, target_dt)
            self.cache.set(reboot_key, reboot)

        monitor_key = ("summary_monitor", events_fp, self.config.interval_seconds)
        hit, cached_monitor = self.cache.get(monitor_key)
        if not hit:
            monitor = get_latest_ping_status(
                self.config.logging.events_path,
                interval_seconds=self.config.interval_seconds,
                now=ref_now,
            )
            self.cache.set(monitor_key, monitor)
        else:
            monitor = _recompute_monitor_liveness(cached_monitor, self.config.interval_seconds, ref_now)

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
        cache_key = ("events", mode, limit, max_scan, ev_filter, q_arg.lower(), events_fp, state_fp)
        hit, cached = self.cache.get(cache_key)
        if hit:
            events, payload_bytes, etag, truncated = cached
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
            self.cache.set(cache_key, (events, payload_bytes, etag, truncated))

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
        cache_key = ("reboots", limit, reboots_fp)
        hit, cached = self.cache.get(cache_key)
        if hit:
            reboots, payload_bytes, etag = cached
        else:
            reboots, _ = load_jsonl_reverse_with_meta(self.config.logging.reboots_path, limit=limit)
            payload_bytes = json.dumps(reboots, ensure_ascii=False, default=str).encode("utf-8")
            etag = compute_etag(payload_bytes)
            self.cache.set(cache_key, (reboots, payload_bytes, etag))

        return ServiceResponse(data=reboots, payload_bytes=payload_bytes, etag=etag)
