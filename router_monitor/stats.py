"""
reboots.jsonl イベントログから、再起動の統計情報（本日 / 今月 / 累計）を
算出します。個別の統計ストレージはなく、数値は常にログ（単一の信頼できる情報源）から
再計算されます。
"""

from datetime import date as ddate, datetime
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from router_monitor.logging_utils import (
    _collect_rotated_backups,
    _iter_single_jsonl_reverse,
    load_jsonl_reverse,
    read_jsonl_reverse_iter,
)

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


def _is_non_bool_non_negative_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _extract_report_ping_stats(entry: dict) -> Optional[Dict[str, int]]:
    """`daily_stability_report` レコードから必須統計キーを抽出し互換辞書を返す。不足時は None。"""
    total = entry.get("total_cycles")
    if not _is_non_bool_non_negative_int(total):
        return None
    # 標準形式（main.py 出力）: total_cycles, router_false, external_false
    rf = entry.get("router_false")
    ef = entry.get("external_false")
    if _is_non_bool_non_negative_int(rf) and _is_non_bool_non_negative_int(ef):
        return {"total_cycles": total, "router_false": rf, "external_false": ef}
    # 拡張レポート形式: total_cycles, router_ok, router_fail, external_ok, external_fail
    r_ok = entry.get("router_ok")
    r_fail = entry.get("router_fail")
    e_ok = entry.get("external_ok")
    e_fail = entry.get("external_fail")
    if (
        _is_non_bool_non_negative_int(r_ok)
        and _is_non_bool_non_negative_int(r_fail)
        and _is_non_bool_non_negative_int(e_ok)
        and _is_non_bool_non_negative_int(e_fail)
    ):
        return {"total_cycles": total, "router_false": r_fail, "external_false": e_fail}
    return None


def _find_daily_report_stats(state_path: Path, date_str: str) -> Optional[Dict[str, int]]:
    """`state_events.jsonl` 等から指定過去日の `daily_stability_report` 集計を高速検索する。"""
    if not state_path.exists() and not _collect_rotated_backups(state_path):
        return None
    for entry in read_jsonl_reverse_iter(
        state_path,
        raw_filter=lambda b: b'"daily_stability_report"' in b,
    ):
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


def format_daily_stability_message(
    ping_stats: Dict[str, int],
    date: datetime,
    reboot_count: int = 0,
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
    return (
        f"📊 {date_str} 通信安定レポート {stability}\n"
        f"監視: {total}回 / "
        f"{reboot_str}"
        f"ルーター応答失敗: {rf}回 ({r_pct:.1f}%) / "
        f"外部疎通失敗: {ef}回 ({e_pct:.1f}%)"
    )