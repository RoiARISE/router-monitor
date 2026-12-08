"""
reboots.jsonl イベントログから、再起動の統計情報（本日 / 今月 / 累計）を
算出します。個別の統計ストレージはなく、数値は常にログ（単一の信頼できる情報源）から
再計算されます。
"""

import json
import math
from datetime import date as ddate
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from router_monitor.logging_utils import (
    _collect_rotated_backups,
    _iter_single_jsonl_reverse,
    load_jsonl_reverse,
    read_jsonl_reverse_iter,
)
from router_monitor.storage import SqliteStore

_PAST_DATE_BREAK_THRESHOLD = 5
_BOUNDARY_PEEK_BYTES = 16384
_BOUNDARY_SAMPLE_COUNT = 5
_LATEST_PING_MAX_SCAN = 200

STABILITY_GOOD_THRESHOLD: float = 99.5
STABILITY_WARN_THRESHOLD: float = 95.0
DEFAULT_MAX_EVENTS_SCAN: int = 50000
DEFAULT_MIN_DAILY_MAX_SCAN: int = 20000


def calc_success_rate(total_cycles: int, failure_count: int) -> Optional[float]:
    """総監視回数と失敗回数から成功率（0.0〜100.0%）を算出する。記録 0 件なら None。"""
    if total_cycles <= 0:
        return None
    clamped_failures = max(0, min(failure_count, total_cycles))
    return round((total_cycles - clamped_failures) / total_cycles * 100.0, 2)


def evaluate_stability(
    success_rate: Optional[float],
    total_cycles: int,
    *,
    reboot_count: int = 0,
) -> Tuple[str, str]:
    """通信安定性の評価レベルと日本語ラベル `(level, label)` を返す。

    Returns:
        ("none", "監視記録なし") : 監視記録が 0 件、または success_rate が None
        ("good", "安定")         : 成功率 >= STABILITY_GOOD_THRESHOLD かつ再起動 0 回
        ("warn", "不安定あり")   : 成功率 >= STABILITY_WARN_THRESHOLD（または再起動発生）
        ("bad",  "不安定")       : 成功率 < STABILITY_WARN_THRESHOLD
    """
    if total_cycles <= 0 or success_rate is None:
        return ("none", "監視記録なし")
    if success_rate < STABILITY_WARN_THRESHOLD:
        return ("bad", "不安定")
    if success_rate >= STABILITY_GOOD_THRESHOLD and reboot_count == 0:
        return ("good", "安定")
    return ("warn", "不安定あり")


def calc_daily_max_scan(interval_seconds: int) -> int:
    """監視間隔（秒）から日次レポート走査の安全な上限行数を算出する。"""
    interval = max(1, int(interval_seconds))
    return max(DEFAULT_MIN_DAILY_MAX_SCAN, int(86400 / interval) * 2 + 1000)


def _resolve_target_tz(ref: datetime):
    """基準 datetime のタイムゾーン（naive ならローカル TZ）を返す。"""
    return ref.tzinfo if ref.tzinfo is not None else datetime.now().astimezone().tzinfo


def _parse_entry_datetime(ts: object, target_tz) -> Optional[datetime]:
    """ISO 8601 タイムスタンプをパースし `target_tz` へ正規化する。"""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        normalized = ts[:-1] + "+00:00" if ts.endswith(("Z", "z")) else ts
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=target_tz)
    return parsed.astimezone(target_tz)


def _peek_file_date_bounds(path: Path, target_tz) -> Tuple[Optional[ddate], Optional[ddate]]:
    """
    JSONL ファイルの先頭・末尾チャンクのみを O(1) シークで覗き、
    複数行サンプルから安全な `(head_min_date, tail_max_date)` を返す。
    単発の時刻逆行行（1970-01-01 等）による誤スキップを防ぐため、
    最大 `_BOUNDARY_SAMPLE_COUNT` 件の有効タイムスタンプから判定する。
    """
    try:
        size = path.stat().st_size
        if size == 0:
            return None, None

        head_dates: List[ddate] = []
        tail_dates: List[ddate] = []

        with open(path, "rb") as f:
            head_chunk = f.read(min(size, _BOUNDARY_PEEK_BYTES))
            head_lines = head_chunk.split(b"\n")
            # ファイル末尾まで読めていない場合、最後の断片行は除外
            if size > _BOUNDARY_PEEK_BYTES and len(head_lines) > 1:
                head_lines = head_lines[:-1]
            for raw in head_lines:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    dt = _parse_entry_datetime(obj.get("timestamp"), target_tz)
                    if dt is not None:
                        head_dates.append(dt.date())
                        if len(head_dates) >= _BOUNDARY_SAMPLE_COUNT:
                            break

            tail_offset = max(0, size - _BOUNDARY_PEEK_BYTES)
            f.seek(tail_offset)
            tail_chunk = f.read(size - tail_offset)
            tail_lines = tail_chunk.split(b"\n")
            # 先頭途中から読んだ場合、最初の断片行は除外
            if tail_offset > 0 and len(tail_lines) > 1:
                tail_lines = tail_lines[1:]
            for raw in reversed(tail_lines):
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    dt = _parse_entry_datetime(obj.get("timestamp"), target_tz)
                    if dt is not None:
                        tail_dates.append(dt.date())
                        if len(tail_dates) >= _BOUNDARY_SAMPLE_COUNT:
                            break
    except OSError:
        return None, None

    head_min = min(head_dates) if head_dates else None
    tail_max = max(tail_dates) if tail_dates else None
    return head_min, tail_max


def _is_ping_cycle_raw(raw_line: bytes) -> bool:
    """`ping_cycle` を含まない行を `json.loads` 前にスキップする。"""
    return b'"ping_cycle"' in raw_line


def _as_non_bool_non_negative_int(val: Any) -> Optional[int]:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


def _extract_report_ping_stats(entry: dict) -> Optional[Dict[str, int]]:
    """`daily_stability_report` レコードから必須統計キーを抽出し互換辞書を返す。不足時は None。"""
    total = _as_non_bool_non_negative_int(entry.get("total_cycles"))
    if total is None:
        return None
    # 標準形式（main.py 出力）: total_cycles, router_false, external_false
    rf = _as_non_bool_non_negative_int(entry.get("router_false"))
    ef = _as_non_bool_non_negative_int(entry.get("external_false"))
    if rf is not None and ef is not None:
        return {"total_cycles": total, "router_false": rf, "external_false": ef}
    # 拡張レポート形式: total_cycles, router_ok, router_fail, external_ok, external_fail
    r_ok = _as_non_bool_non_negative_int(entry.get("router_ok"))
    r_fail = _as_non_bool_non_negative_int(entry.get("router_fail"))
    e_ok = _as_non_bool_non_negative_int(entry.get("external_ok"))
    e_fail = _as_non_bool_non_negative_int(entry.get("external_fail"))
    if r_ok is not None and r_fail is not None and e_ok is not None and e_fail is not None:
        return {"total_cycles": total, "router_false": r_fail, "external_false": e_fail}
    return None


def _find_daily_report_stats(
    state_path: Path,
    date_str: str,
    *,
    max_scan: int = 5000,
) -> Optional[Dict[str, int]]:
    """`state_events.jsonl` 等から指定過去日の `daily_stability_report` 集計を高速検索する。"""
    if not state_path.exists() and not _collect_rotated_backups(state_path):
        return None
    for idx, entry in enumerate(
        read_jsonl_reverse_iter(
            state_path,
            raw_filter=lambda b: b'"daily_stability_report"' in b,
        )
    ):
        if idx >= max_scan:
            break
        if entry.get("event") != "daily_stability_report":
            continue
        if entry.get("date") != date_str and entry.get("report_date") != date_str:
            continue
        extracted = _extract_report_ping_stats(entry)
        if extracted is not None:
            return extracted
    return None


def get_reboot_stats(reboots_path: Union[str, Path], now: Optional[datetime] = None) -> Dict[str, int]:
    now = now or datetime.now().astimezone()
    target_tz = _resolve_target_tz(now)
    target_date = now.date()
    target_year_month = (target_date.year, target_date.month)

    today_count = 0
    month_count = 0
    total_count = 0

    # reboots.jsonl はファイルサイズが小さいため全件走査でも問題ないが、
    # 逆順で読み込むことで新しい順に処理できる（今回は単なるカウントなので結果は同じ）
    for entry in read_jsonl_reverse_iter(reboots_path):
        total_count += 1
        dt = _parse_entry_datetime(entry.get("timestamp"), target_tz)
        if dt is None:
            continue
        entry_date = dt.date()
        if entry_date == target_date:
            today_count += 1
        if (entry_date.year, entry_date.month) == target_year_month:
            month_count += 1

    return {"today": today_count, "month": month_count, "total": total_count}


def format_stats_message(stats: Dict[str, int]) -> str:
    return f"本日: {stats['today']}回 / 今月: {stats['month']}回 / 総計: {stats['total']}回"


def get_daily_ping_stats(
    events_path: Union[str, Path],
    date: Optional[Union[datetime, ddate, str]] = None,
    *,
    state_events_path: Optional[Union[str, Path]] = None,
    today: Optional[ddate] = None,
) -> Dict[str, int]:
    """
    指定日の ping_cycle イベントを集計して通信安定性を返す。
    過去日については `state_events.jsonl` の `daily_stability_report` レコードが揃っていれば
    高速に優先参照し、該当なし・キー不足時は `events_path` の O(1) 境界シーク走査へフォールバックする。

    Returns:
        {
          "total_cycles" : その日の総監視回数,
          "router_false" : ルーター LAN ping が失敗した回数,
          "external_false": 外部疎通が失敗した回数,
        }
    """
    if date is None:
        ref_dt = datetime.now().astimezone()
        target_tz = _resolve_target_tz(ref_dt)
        target_date = ref_dt.date()
    elif isinstance(date, datetime):
        target_tz = _resolve_target_tz(date)
        target_date = date.date()
    elif isinstance(date, ddate):
        target_tz = datetime.now().astimezone().tzinfo
        target_date = date
    else:
        target_tz = datetime.now().astimezone().tzinfo
        target_date = ddate.fromisoformat(str(date)[:10])

    ref_today = today if today is not None else datetime.now(target_tz).date()
    p = Path(events_path)
    if target_date < ref_today:
        candidate_state = (
            Path(state_events_path)
            if state_events_path is not None
            else p.with_name("state_events.jsonl")
        )
        cached = _find_daily_report_stats(candidate_state, target_date.isoformat())
        if cached is not None:
            return cached

    total = 0
    router_false = 0
    external_false = 0
    consecutive_past = 0

    candidate_files = [p] + _collect_rotated_backups(p)
    seen_inodes: Set[Tuple[int, int]] = set()
    stop_scanning = False

    for file_path in candidate_files:
        if stop_scanning:
            break

        # O(1) 先頭・末尾日付チェックで対象日外の世代ファイルを丸ごとスキップする
        head_min, tail_max = _peek_file_date_bounds(file_path, target_tz)
        if tail_max is not None and tail_max < target_date:
            continue
        if head_min is not None and head_min > target_date:
            continue

        for entry in _iter_single_jsonl_reverse(
            file_path,
            seen_inodes=seen_inodes,
            raw_filter=_is_ping_cycle_raw,
        ):
            dt = _parse_entry_datetime(entry.get("timestamp"), target_tz)
            if dt is None:
                continue
            entry_date = dt.date()

            # 逆順に読み込んでいるため、指定日より前の日付が連続して現れたら打ち切る。
            # 単発の時刻逆行行（NTP 同期前の 1970-01-01 等）で早期終了しないよう連続件数でガードする。
            if entry_date < target_date:
                consecutive_past += 1
                if consecutive_past >= _PAST_DATE_BREAK_THRESHOLD:
                    stop_scanning = True
                    break
                continue

            consecutive_past = 0

            # 指定日より後の日付（未来）は無視して次へ
            if entry_date > target_date:
                continue

            if entry.get("event") == "ping_cycle":
                total += 1
                if not entry.get("router_ok", True):
                    router_false += 1
                if not entry.get("external_ok", True):
                    external_false += 1

    return {"total_cycles": total, "router_false": router_false, "external_false": external_false}


def get_latest_ping_status(
    events_path: Union[str, Path],
    interval_seconds: int = 30,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    `events_path` を逆順に最大 `_LATEST_PING_MAX_SCAN` 行まで走査し、
    最新の `ping_cycle` 1 件から監視稼働状態サマリを返す。
    """
    empty: Dict[str, Any] = {
        "last_ping_at": None,
        "age_seconds": None,
        "alive": False,
        "router_state": None,
        "upstream_state": None,
        "router_rtt_ms": None,
        "external_rtt_ms": None,
        "router_ok": None,
        "external_ok": None,
    }

    entries = load_jsonl_reverse(
        events_path,
        limit=1,
        predicate=lambda e: e.get("event") == "ping_cycle",
        max_scan=_LATEST_PING_MAX_SCAN,
    )
    if not entries:
        return empty

    latest = entries[0]
    ts = latest.get("timestamp")
    last_ping_at = ts if isinstance(ts, str) and ts else None

    now_dt = now or datetime.now().astimezone()
    target_tz = _resolve_target_tz(now_dt)
    now_aware = now_dt if now_dt.tzinfo is not None else now_dt.replace(tzinfo=target_tz)

    dt = _parse_entry_datetime(last_ping_at, target_tz)
    age_seconds: Optional[float] = None
    alive = False
    if dt is not None:
        age_seconds = max(0.0, round((now_aware - dt).total_seconds(), 2))
        alive = age_seconds <= max(interval_seconds * 3, 60)

    router_rtt = (
        latest.get("router_ping_ms")
        if "router_ping_ms" in latest
        else latest.get("router_rtt_ms")
    )
    external_rtt = (
        latest.get("external_ping_ms")
        if "external_ping_ms" in latest
        else latest.get("external_rtt_ms")
    )

    return {
        "last_ping_at": last_ping_at,
        "age_seconds": age_seconds,
        "alive": alive,
        "router_state": latest.get("router_state"),
        "upstream_state": latest.get("upstream_state"),
        "router_rtt_ms": float(router_rtt) if isinstance(router_rtt, (int, float)) and not isinstance(router_rtt, bool) else None,
        "external_rtt_ms": float(external_rtt) if isinstance(external_rtt, (int, float)) and not isinstance(external_rtt, bool) else None,
        "router_ok": latest.get("router_ok") if isinstance(latest.get("router_ok"), bool) else None,
        "external_ok": latest.get("external_ok") if isinstance(latest.get("external_ok"), bool) else None,
    }


def _nearest_rank_p95(sorted_vals: List[float]) -> Optional[float]:
    if not sorted_vals:
        return None
    idx = min(len(sorted_vals) - 1, max(0, math.ceil(0.95 * len(sorted_vals)) - 1))
    return round(sorted_vals[idx], 2)


def _agg_icmp_rows(rows: List[Tuple[Any, ...]]) -> Dict[str, Any]:
    samples = len(rows)
    ok_count = sum(1 for ok, _, _, _ in rows if ok)
    rtts = sorted(float(lat) for ok, lat, _, _ in rows if ok and lat is not None)
    losses = [float(loss) for _, _, loss, _ in rows if loss is not None]
    jitters = [float(jit) for ok, _, _, jit in rows if ok and jit is not None]
    return {
        "samples": samples,
        "ok_count": ok_count,
        "avg_rtt_ms": round(sum(rtts) / len(rtts), 2) if rtts else None,
        "p95_rtt_ms": _nearest_rank_p95(rtts),
        "avg_loss_pct": round(sum(losses) / len(losses), 2) if losses else None,
        "avg_jitter_ms": round(sum(jitters) / len(jitters), 2) if jitters else None,
    }


def _agg_service_rows(rows: List[Tuple[Any, ...]]) -> Dict[str, Any]:
    samples = len(rows)
    fail_count = sum(1 for ok, _, _, _ in rows if not ok)
    lats = [float(lat) for ok, lat, _, _ in rows if ok and lat is not None]
    return {
        "samples": samples,
        "fail_count": fail_count,
        "avg_ms": round(sum(lats) / len(lats), 2) if lats else None,
    }


def get_daily_quality_stats(
    db_path: Union[str, Path],
    target_date: Optional[Union[datetime, ddate, str]] = None,
) -> Dict[str, Any]:
    """SQLite DB から指定日（ローカル日付）の回線品質統計を読み取り専用で集計する。"""
    p = Path(db_path)
    if not p.exists():
        return {}

    if target_date is None:
        ref_dt = datetime.now().astimezone()
        target_tz = _resolve_target_tz(ref_dt)
        d = ref_dt.date()
    elif isinstance(target_date, datetime):
        target_tz = _resolve_target_tz(target_date)
        d = target_date.date()
    elif isinstance(target_date, ddate):
        target_tz = datetime.now().astimezone().tzinfo
        d = target_date
    else:
        target_tz = datetime.now().astimezone().tzinfo
        d = ddate.fromisoformat(str(target_date)[:10])

    start_dt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=target_tz)
    start_ts = start_dt.timestamp()
    end_ts = (start_dt + timedelta(days=1)).timestamp()

    try:
        with SqliteStore(p, read_only=True) as store:
            conn = store.connection
            sample_rows = conn.execute(
                "SELECT probe_type, ok, latency_ms, loss_pct, jitter_ms "
                "FROM probe_samples "
                "WHERE ts >= ? AND ts < ? AND probe_type IN ('icmp_v4', 'icmp_v6', 'dns_router', 'dns_ext', 'http')",
                (start_ts, end_ts),
            ).fetchall()

            grouped: Dict[str, List[Tuple[Any, ...]]] = {
                "icmp_v4": [],
                "icmp_v6": [],
                "dns_router": [],
                "dns_ext": [],
                "http": [],
            }
            for ptype, ok, lat, loss, jit in sample_rows:
                grouped[ptype].append((ok, lat, loss, jit))

            rollup_fallback: Dict[str, Dict[str, Any]] = {}
            if not sample_rows:
                # 生データ保持期間 (raw_retention_days) を超えた過去日は daily_rollups からフォールバック集計
                day_str = d.isoformat()
                for ptype in ("icmp_v4", "icmp_v6", "dns_router", "dns_ext", "http"):
                    r_rows = store.query_daily_rollups_aggregated(ptype, day_str)
                    day_row = next((r for r in r_rows if r.get("day") == day_str), None)
                    if day_row and int(day_row.get("samples") or 0) > 0:
                        samples_n = int(day_row["samples"])
                        ok_n = int(day_row.get("ok_count") or 0)
                        if ptype in ("icmp_v4", "icmp_v6"):
                            rollup_fallback[ptype] = {
                                "samples": samples_n,
                                "ok_count": ok_n,
                                "avg_rtt_ms": round(float(day_row["avg_latency_ms"]), 2)
                                if day_row.get("avg_latency_ms") is not None
                                else None,
                                "p95_rtt_ms": None,
                                "avg_loss_pct": round(float(day_row["avg_loss_pct"]), 2)
                                if day_row.get("avg_loss_pct") is not None
                                else None,
                                "avg_jitter_ms": round(float(day_row["avg_jitter_ms"]), 2)
                                if day_row.get("avg_jitter_ms") is not None
                                else None,
                            }
                        else:
                            rollup_fallback[ptype] = {
                                "samples": samples_n,
                                "ok_count": ok_n,
                                "success_rate": round((ok_n / samples_n) * 100.0, 2),
                                "avg_ms": round(float(day_row["avg_latency_ms"]), 2)
                                if day_row.get("avg_latency_ms") is not None
                                else None,
                            }

            inc_row = conn.execute(
                "SELECT COUNT(*) FROM incidents WHERE started_at >= ? AND started_at < ?",
                (start_ts, end_ts),
            ).fetchone()
            quality_incidents = int(inc_row[0]) if inc_row else 0

            wan_rows = conn.execute(
                "SELECT detected_at, detected_at_iso, ip_version, ip_address, previous_ip, source "
                "FROM wan_ip_history "
                "WHERE detected_at >= ? AND detected_at < ? AND previous_ip IS NOT NULL "
                "ORDER BY detected_at ASC",
                (start_ts, end_ts),
            ).fetchall()
            wan_ip_changes = [
                {
                    "detected_at": r[0],
                    "detected_at_iso": r[1],
                    "ip_version": r[2],
                    "ip_address": r[3],
                    "previous_ip": r[4],
                    "source": r[5],
                }
                for r in wan_rows
            ]
    except Exception:
        return {}

    icmp_v4 = rollup_fallback.get("icmp_v4") or _agg_icmp_rows(grouped["icmp_v4"])
    icmp_v6 = rollup_fallback.get("icmp_v6") or _agg_icmp_rows(grouped["icmp_v6"])
    dns_router = rollup_fallback.get("dns_router") or _agg_service_rows(grouped["dns_router"])
    dns_ext = rollup_fallback.get("dns_ext") or _agg_service_rows(grouped["dns_ext"])
    http_stats = rollup_fallback.get("http") or _agg_service_rows(grouped["http"])

    has_data = (
        any(sec["samples"] > 0 for sec in (icmp_v4, icmp_v6, dns_router, dns_ext, http_stats))
        or quality_incidents > 0
        or bool(wan_ip_changes)
    )
    return {
        "icmp_v4": icmp_v4,
        "icmp_v6": icmp_v6,
        "dns_router": dns_router,
        "dns_ext": dns_ext,
        "http": http_stats,
        "quality_incidents": quality_incidents,
        "wan_ip_changes": wan_ip_changes,
        "has_data": has_data,
    }


def _format_icmp_quality_line(label: str, sec: Dict[str, Any]) -> str:
    parts: List[str] = []
    if sec.get("avg_rtt_ms") is not None:
        parts.append(f"平均RTT {sec['avg_rtt_ms']:.1f}ms")
    if sec.get("p95_rtt_ms") is not None:
        parts.append(f"P95 {sec['p95_rtt_ms']:.1f}ms")
    if sec.get("avg_loss_pct") is not None:
        parts.append(f"ロス {sec['avg_loss_pct']:.1f}%")
    if not parts:
        parts.append(f"{sec.get('ok_count', 0)}/{sec.get('samples', 0)}成功")
    return f"{label}: " + " / ".join(parts)


def format_daily_stability_message(
    ping_stats: Dict[str, int],
    date: datetime,
    reboot_count: int = 0,
    quality_stats: Optional[Dict[str, Any]] = None,
) -> str:
    """日次安定レポートを通知向けテキストにフォーマットする。"""
    date_str = date.strftime("%Y/%m/%d")
    total = ping_stats["total_cycles"]

    if total == 0:
        return f"📊 {date_str} の通信記録がありません"

    rf = ping_stats["router_false"]
    ef = ping_stats["external_false"]
    r_pct = rf / total * 100
    e_pct = ef / total * 100

    stability = "✅ 安定" if rf == 0 and ef == 0 and reboot_count == 0 else "⚠️ 不安定あり"
    reboot_str = f"ルーター再起動: {reboot_count}回 / " if reboot_count > 0 else ""
    lines = [
        f"📊 {date_str} 通信安定レポート {stability}",
        f"監視: {total}回 / "
        f"{reboot_str}"
        f"ルーター応答失敗: {rf}回 ({r_pct:.1f}%) / "
        f"外部疎通失敗: {ef}回 ({e_pct:.1f}%)",
    ]

    if not quality_stats or not quality_stats.get("has_data"):
        return "\n".join(lines)

    v4 = quality_stats.get("icmp_v4") or {}
    if v4.get("samples", 0) > 0:
        lines.append(_format_icmp_quality_line("IPv4品質", v4))

    v6 = quality_stats.get("icmp_v6") or {}
    if v6.get("samples", 0) > 0:
        lines.append(_format_icmp_quality_line("IPv6品質", v6))

    dns_r = quality_stats.get("dns_router") or {}
    dns_e = quality_stats.get("dns_ext") or {}
    dns_parts: List[str] = []
    if dns_r.get("samples", 0) > 0:
        avg_r = f"{dns_r['avg_ms']:.1f}ms" if dns_r.get("avg_ms") is not None else "-"
        dns_parts.append(f"ルーター {avg_r} (失敗{dns_r.get('fail_count', 0)}回)")
    if dns_e.get("samples", 0) > 0:
        avg_e = f"{dns_e['avg_ms']:.1f}ms" if dns_e.get("avg_ms") is not None else "-"
        dns_parts.append(f"外部 {avg_e} (失敗{dns_e.get('fail_count', 0)}回)")
    if dns_parts:
        lines.append("DNS: " + " / ".join(dns_parts))

    http_s = quality_stats.get("http") or {}
    if http_s.get("samples", 0) > 0:
        avg_h = f"{http_s['avg_ms']:.1f}ms" if http_s.get("avg_ms") is not None else "-"
        lines.append(f"HTTP: 平均 {avg_h} (失敗{http_s.get('fail_count', 0)}回)")

    q_inc = quality_stats.get("quality_incidents", 0)
    if q_inc > 0:
        lines.append(f"品質インシデント: {q_inc}件")

    wan_changes = quality_stats.get("wan_ip_changes") or []
    if wan_changes:
        max_listed = 5
        change_strs = [
            f"IPv{c['ip_version']} {c['previous_ip']}→{c['ip_address']}"
            for c in wan_changes[:max_listed]
        ]
        summary_line = "WAN IP変更: " + ", ".join(change_strs)
        if len(wan_changes) > max_listed:
            summary_line += f" ほか {len(wan_changes) - max_listed} 件"
        lines.append(summary_line)

    return "\n".join(lines)
