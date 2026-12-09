"""SQLite ストレージ層（標準ライブラリのみ）。

systemd の ProtectSystem=strict 下の読み取り専用プロセス (dashboard) でも動くよう
WAL は使わず journal_mode=DELETE を使用する。読み取りは mode=ro URI で開く。
"""

import dataclasses
import json
import logging
import math
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple, Union
from urllib.parse import quote

from router_monitor.netutil import wan_ip_change_key

_log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

# SQLite の既定ページキャッシュ (約 2 MiB/接続) は、ダッシュボードのように
# リクエストごとに接続を開閉する用途では glibc アリーナに残りやすい。
# 読み書きとも小さめの固定値にして、プロセス常駐メモリを抑える。
SQLITE_CACHE_SIZE_KIB = -512

_SCHEMA = """
CREATE TABLE IF NOT EXISTS probe_samples(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, ts_iso TEXT NOT NULL,
  probe_type TEXT NOT NULL, target TEXT NOT NULL, ok INTEGER NOT NULL,
  latency_ms REAL, rtt_min_ms REAL, rtt_max_ms REAL, jitter_ms REAL,
  loss_pct REAL, status_code INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS idx_probe_samples_type_ts ON probe_samples(probe_type, ts);
CREATE INDEX IF NOT EXISTS idx_probe_samples_ts ON probe_samples(ts);
CREATE TABLE IF NOT EXISTS hourly_rollups(
  bucket_ts INTEGER NOT NULL, probe_type TEXT NOT NULL, target TEXT NOT NULL,
  samples INTEGER NOT NULL, ok_count INTEGER NOT NULL,
  avg_latency_ms REAL, p95_latency_ms REAL, max_latency_ms REAL,
  avg_loss_pct REAL, avg_jitter_ms REAL,
  PRIMARY KEY (bucket_ts, probe_type, target));
CREATE TABLE IF NOT EXISTS daily_rollups(
  day TEXT NOT NULL, probe_type TEXT NOT NULL, target TEXT NOT NULL,
  samples INTEGER NOT NULL, ok_count INTEGER NOT NULL,
  avg_latency_ms REAL, p95_latency_ms REAL, max_latency_ms REAL,
  avg_loss_pct REAL, avg_jitter_ms REAL,
  PRIMARY KEY (day, probe_type, target));
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at REAL NOT NULL, started_at_iso TEXT NOT NULL,
  resolved_at REAL, resolved_at_iso TEXT,
  kind TEXT NOT NULL, target TEXT NOT NULL, severity TEXT NOT NULL,
  peak_value REAL, summary TEXT);
CREATE INDEX IF NOT EXISTS idx_incidents_started_at ON incidents(started_at);
CREATE INDEX IF NOT EXISTS idx_incidents_resolved_at ON incidents(resolved_at);
CREATE TABLE IF NOT EXISTS wan_ip_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  detected_at REAL NOT NULL, detected_at_iso TEXT NOT NULL,
  ip_version INTEGER NOT NULL, ip_address TEXT NOT NULL,
  previous_ip TEXT, source TEXT);
CREATE INDEX IF NOT EXISTS idx_wan_ip_history_detected_at ON wan_ip_history(detected_at);
CREATE TABLE IF NOT EXISTS reboots(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, ts_iso TEXT NOT NULL,
  attempt INTEGER, off_duration_seconds INTEGER, reason TEXT, extra_json TEXT);
CREATE INDEX IF NOT EXISTS idx_reboots_ts ON reboots(ts);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, ts_iso TEXT NOT NULL,
  event TEXT NOT NULL, fields_json TEXT);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
"""

_SAMPLE_COLS = (
    "ts", "ts_iso", "probe_type", "target", "ok", "latency_ms", "rtt_min_ms",
    "rtt_max_ms", "jitter_ms", "loss_pct", "status_code", "error",
)
_ROLLUP_COLS = (
    "samples", "ok_count", "avg_latency_ms", "p95_latency_ms", "max_latency_ms",
    "avg_loss_pct", "avg_jitter_ms",
)


_UPSERT_SET = ",".join(f"{c}=excluded.{c}" for c in _ROLLUP_COLS)


def iso_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().isoformat()


def _as_dict(obj: Any) -> Dict[str, Any]:
    if isinstance(obj, Mapping):
        return dict(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    return {k: getattr(obj, k) for k in _SAMPLE_COLS if hasattr(obj, k)}


def _sample_row(obj: Any) -> Tuple[Any, ...]:
    d = _as_dict(obj)
    for req in ("ts", "probe_type", "target", "ok"):
        if d.get(req) is None:
            raise ValueError(f"probe sample missing required field: {req}")
    ts = float(d["ts"])
    d["ts"] = ts
    if not d.get("ts_iso"):
        d["ts_iso"] = iso_from_ts(ts)
    d["ok"] = 1 if d["ok"] else 0
    return tuple(d.get(c) for c in _SAMPLE_COLS)


def _p95(values: List[float]) -> Optional[float]:
    """Nearest-rank 95th percentile."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def _mean(values: List[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _aggregate(rows: List[Tuple[Any, ...]]) -> Tuple[Any, ...]:
    """rows: (ok, latency_ms, loss_pct, jitter_ms) -> rollup stat columns."""
    lat = [r[1] for r in rows if r[0] and r[1] is not None]
    loss = [r[2] for r in rows if r[2] is not None]
    jit = [r[3] for r in rows if r[3] is not None]
    return (
        len(rows), sum(1 for r in rows if r[0]), _mean(lat), _p95(lat),
        max(lat) if lat else None, _mean(loss), _mean(jit),
    )


class SqliteStore:
    def __init__(self, path: Union[str, Path], read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        self._lock = threading.RLock()
        self._closed = False
        self._tx_depth = 0
        if read_only:
            uri = "file:" + quote(str(self.path.absolute())) + "?mode=ro"
            self._conn = sqlite3.connect(
                uri, uri=True, timeout=5.0,
                check_same_thread=False,
            )
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute(f"PRAGMA cache_size={SQLITE_CACHE_SIZE_KIB}")
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY, 0o600)
                os.close(fd)
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            self._conn = sqlite3.connect(
                str(self.path), timeout=5.0, check_same_thread=False,
                isolation_level=None,
            )
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA journal_mode=DELETE")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(f"PRAGMA cache_size={SQLITE_CACHE_SIZE_KIB}")
            self._init_schema()
        self._conn.row_factory = sqlite3.Row

    # ---- lifecycle ----
    def _init_schema(self) -> None:
        with self._lock:
            ver = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if ver > SCHEMA_VERSION:
                raise RuntimeError(f"database schema {ver} is newer than supported {SCHEMA_VERSION}")
            self._conn.executescript(_SCHEMA)
            if ver < SCHEMA_VERSION:
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def __enter__(self) -> "SqliteStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def schema_version(self) -> int:
        with self._lock:
            return self._conn.execute("PRAGMA user_version").fetchone()[0]

    def shrink_memory(self) -> None:
        """SQLite 接続が保持しているヒープ・ページキャッシュの余剰メモリを解放する。"""
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.execute("PRAGMA shrink_memory")
            except sqlite3.Error as exc:
                _log.debug("sqlite shrink_memory skipped/failed: %s", exc)

    def _write(self) -> None:
        if self.read_only:
            raise RuntimeError("store opened read-only")

    def _query(self, sql: str, params: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    # ---- inserts ----
    def _insert_samples(self, samples: Iterable[Any]) -> int:
        rows = [_sample_row(s) for s in samples]
        if rows:
            self._conn.executemany(
                f"INSERT INTO probe_samples({','.join(_SAMPLE_COLS)}) "
                f"VALUES ({','.join('?' * len(_SAMPLE_COLS))})", rows)
        return len(rows)

    @staticmethod
    def _event_row(ev: Any) -> Tuple[Any, ...]:
        d = _as_dict(ev)
        ts = float(d["ts"])
        fields = d.get("fields")
        if fields is None:
            fields = {k: v for k, v in d.items() if k not in ("ts", "ts_iso", "event")}
        return (ts, d.get("ts_iso") or iso_from_ts(ts), d["event"],
                json.dumps(fields, ensure_ascii=False, default=str) if fields else None)

    @staticmethod
    def _reboot_row(rb: Any) -> Tuple[Any, ...]:
        d = _as_dict(rb)
        ts = float(d["ts"])
        extra = d.get("extra")
        if extra is None:
            extra = d.get("extra_json")
        if extra is not None and not isinstance(extra, str):
            extra = json.dumps(extra, ensure_ascii=False, default=str)
        return (ts, d.get("ts_iso") or iso_from_ts(ts), d.get("attempt"),
                d.get("off_duration_seconds"), d.get("reason"), extra)

    def _insert_events(self, events: Iterable[Any]) -> int:
        rows = [self._event_row(e) for e in events]
        if rows:
            self._conn.executemany(
                "INSERT INTO events(ts, ts_iso, event, fields_json) VALUES (?,?,?,?)", rows)
        return len(rows)

    def _insert_reboots(self, reboots: Iterable[Any]) -> int:
        rows = [self._reboot_row(r) for r in reboots]
        if rows:
            self._conn.executemany(
                "INSERT INTO reboots(ts, ts_iso, attempt, off_duration_seconds, reason, extra_json) "
                "VALUES (?,?,?,?,?,?)", rows)
        return len(rows)

    def _transaction(self, fn: Any) -> Any:
        self._write()
        with self._lock:
            if self._tx_depth == 0:
                self._conn.execute("BEGIN IMMEDIATE")
                self._tx_depth = 1
                try:
                    result = fn()
                except BaseException:
                    try:
                        self._conn.execute("ROLLBACK")
                    finally:
                        self._tx_depth = 0
                    raise
                try:
                    self._conn.execute("COMMIT")
                except BaseException:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    self._tx_depth = 0
                return result

            sp_name = f"rm_sp_{self._tx_depth}"
            self._conn.execute(f"SAVEPOINT {sp_name}")
            self._tx_depth += 1
            try:
                result = fn()
            except BaseException:
                try:
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                finally:
                    self._tx_depth -= 1
                raise
            try:
                self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except BaseException:
                try:
                    self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except sqlite3.Error:
                    pass
                raise
            finally:
                self._tx_depth -= 1
            return result

    def insert_probe_samples(self, samples: Iterable[Any]) -> int:
        samples = list(samples)
        return self._transaction(lambda: self._insert_samples(samples))

    def record_cycle_batch(self, samples: Iterable[Any] = (), events: Iterable[Any] = (),
                           reboots: Iterable[Any] = ()) -> Dict[str, int]:
        """events: dict with ts, event and either 'fields' or extra keys.
        reboots: dict with ts, attempt, off_duration_seconds, reason, extra."""
        samples, events, reboots = list(samples), list(events), list(reboots)
        def run() -> Dict[str, int]:
            return {"samples": self._insert_samples(samples),
                    "events": self._insert_events(events),
                    "reboots": self._insert_reboots(reboots)}
        return self._transaction(run)

    # ---- incidents ----
    def open_incident(self, kind: str, target: str, severity: str,
                      started_at: Optional[float] = None, peak_value: Optional[float] = None,
                      summary: Optional[str] = None) -> int:
        import time
        ts = time.time() if started_at is None else float(started_at)
        def run() -> int:
            cur = self._conn.execute(
                "INSERT INTO incidents(started_at, started_at_iso, kind, target, severity, "
                "peak_value, summary) VALUES (?,?,?,?,?,?,?)",
                (ts, iso_from_ts(ts), kind, target, severity, peak_value, summary))
            return int(cur.lastrowid or 0)
        return self._transaction(run)

    def resolve_incident(self, incident_id: int, resolved_at: Optional[float] = None,
                         summary: Optional[str] = None,
                         peak_value: Optional[float] = None) -> bool:
        import time
        ts = time.time() if resolved_at is None else float(resolved_at)
        def run() -> bool:
            cur = self._conn.execute(
                "UPDATE incidents SET resolved_at=?, resolved_at_iso=?, "
                "summary=COALESCE(?, summary), "
                "peak_value=CASE WHEN ? IS NULL THEN peak_value "
                "WHEN peak_value IS NULL OR ? > peak_value THEN ? ELSE peak_value END "
                "WHERE id=? AND resolved_at IS NULL",
                (ts, iso_from_ts(ts), summary, peak_value, peak_value, peak_value, incident_id))
            return cur.rowcount > 0
        return self._transaction(run)

    def update_incident_peak(self, incident_id: int, peak_value: float,
                             summary: Optional[str] = None) -> bool:
        """Raise peak_value if larger than the stored one."""
        def run() -> bool:
            cur = self._conn.execute(
                "UPDATE incidents SET peak_value=CASE WHEN peak_value IS NULL OR ? > peak_value "
                "THEN ? ELSE peak_value END, summary=COALESCE(?, summary) WHERE id=?",
                (peak_value, peak_value, summary, incident_id))
            return cur.rowcount > 0
        return self._transaction(run)

    def get_open_incidents(self) -> List[Dict[str, Any]]:
        return self._query("SELECT * FROM incidents WHERE resolved_at IS NULL ORDER BY started_at DESC, id DESC")

    def resolve_stale_open_incidents(
        self,
        *,
        summary: str = "監視プロセス再起動によりクローズ",
        resolved_at: Optional[float] = None,
    ) -> int:
        """前回プロセスから残留した未解決インシデントを一括クローズして件数を返す。"""
        import time

        ts = time.time() if resolved_at is None else float(resolved_at)

        def run() -> int:
            cur = self._conn.execute(
                "UPDATE incidents SET resolved_at=?, resolved_at_iso=?, "
                "summary=CASE WHEN summary IS NULL OR summary='' THEN ? "
                "ELSE summary || ' / ' || ? END "
                "WHERE resolved_at IS NULL",
                (ts, iso_from_ts(ts), summary, summary),
            )
            return int(cur.rowcount)

        return self._transaction(run)

    def get_incidents(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self._query("SELECT * FROM incidents ORDER BY started_at DESC, id DESC LIMIT ?", (limit,))

    # ---- WAN IP ----
    def record_wan_ip(self, ip_version: int, ip_address: str, source: Optional[str] = None,
                      ts: Optional[float] = None) -> bool:
        import time
        t = time.time() if ts is None else float(ts)
        def run() -> bool:
            row = self._conn.execute(
                "SELECT id, ip_address FROM wan_ip_history WHERE ip_version=? "
                "ORDER BY id DESC LIMIT 1", (ip_version,)).fetchone()
            if row is not None and (
                wan_ip_change_key(row[1], ip_version)
                == wan_ip_change_key(ip_address, ip_version)
            ):
                if row[1] != ip_address:
                    # 同一 /64 内の RFC 4941 ローテーション等: 変更履歴(detected_at/previous_ip)は変えず現在アドレスのみ更新
                    self._conn.execute(
                        "UPDATE wan_ip_history SET ip_address=? WHERE id=?",
                        (ip_address, row[0]),
                    )
                return False
            self._conn.execute(
                "INSERT INTO wan_ip_history(detected_at, detected_at_iso, ip_version, "
                "ip_address, previous_ip, source) VALUES (?,?,?,?,?,?)",
                (t, iso_from_ts(t), ip_version, ip_address,
                 row[1] if row is not None else None, source))
            return True
        return self._transaction(run)

    def get_latest_wan_ips(self) -> Dict[int, Dict[str, Any]]:
        out: Dict[int, Dict[str, Any]] = {}
        for r in self._query(
                "SELECT * FROM wan_ip_history WHERE id IN "
                "(SELECT MAX(id) FROM wan_ip_history GROUP BY ip_version)"):
            out[r["ip_version"]] = r
        return out

    def get_wan_ip_history(self, limit: int = 20) -> List[Dict[str, Any]]:
        return self._query("SELECT * FROM wan_ip_history ORDER BY id DESC LIMIT ?", (limit,))

    # ---- rollups ----
    def _query_p95_latency(
        self,
        probe_type: str,
        target: str,
        low_ts: float,
        high_ts: Optional[float],
        lat_count: int,
    ) -> Optional[float]:
        """[low_ts, high_ts) 内の有効 RTT (ok!=0 AND latency_ms IS NOT NULL) から nearest-rank P95 を取得する。"""
        if lat_count <= 0:
            return None
        offset = max(0, math.ceil(0.95 * lat_count) - 1)
        if high_ts is not None:
            row = self._conn.execute(
                "SELECT latency_ms FROM probe_samples "
                "WHERE probe_type = ? AND target = ? AND ts >= ? AND ts < ? "
                "AND ok != 0 AND latency_ms IS NOT NULL "
                "ORDER BY latency_ms ASC LIMIT 1 OFFSET ?",
                (probe_type, target, low_ts, high_ts, offset),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT latency_ms FROM probe_samples "
                "WHERE probe_type = ? AND target = ? AND ts >= ? "
                "AND ok != 0 AND latency_ms IS NOT NULL "
                "ORDER BY latency_ms ASC LIMIT 1 OFFSET ?",
                (probe_type, target, low_ts, offset),
            ).fetchone()
        return float(row[0]) if row is not None and row[0] is not None else None

    def compute_hourly_rollups(
        self,
        since_ts: Optional[float] = None,
        until_ts: Optional[float] = None,
    ) -> int:
        """Recompute hourly buckets (UTC-aligned epoch hours) from raw samples; returns bucket count."""
        start = 0 if since_ts is None else int(since_ts // 3600) * 3600
        end = float(until_ts) if until_ts is not None else None

        def run() -> int:
            # CAST(x AS INTEGER) は 0 方向切り捨てのため、負の epoch でも床関数と一致するよう調整
            bucket_expr = (
                "CASE WHEN ts >= 0 OR CAST(ts / 3600.0 AS INTEGER) * 3600.0 = ts "
                "THEN CAST(ts / 3600.0 AS INTEGER) * 3600 "
                "ELSE (CAST(ts / 3600.0 AS INTEGER) - 1) * 3600 END"
            )
            where_sql = "WHERE ts >= ? AND ts < ?" if end is not None else "WHERE ts >= ?"
            params: Tuple[Any, ...] = (start, end) if end is not None else (start,)
            agg_rows = self._conn.execute(
                f"SELECT {bucket_expr} AS bucket_ts, probe_type, target, "
                "COUNT(*), "
                "SUM(CASE WHEN ok != 0 THEN 1 ELSE 0 END), "
                "AVG(CASE WHEN ok != 0 THEN latency_ms END), "
                "COUNT(CASE WHEN ok != 0 THEN latency_ms END), "
                "MAX(CASE WHEN ok != 0 THEN latency_ms END), "
                "AVG(loss_pct), AVG(jitter_ms) "
                f"FROM probe_samples {where_sql} "
                "GROUP BY bucket_ts, probe_type, target",
                params,
            ).fetchall()
            for r in agg_rows:
                b_ts = int(r[0])
                ptype = str(r[1])
                target = str(r[2])
                samples_n = int(r[3])
                ok_cnt = int(r[4] or 0)
                avg_lat = float(r[5]) if r[5] is not None else None
                lat_cnt = int(r[6] or 0)
                max_lat = float(r[7]) if r[7] is not None else None
                avg_loss = float(r[8]) if r[8] is not None else None
                avg_jit = float(r[9]) if r[9] is not None else None

                low_ts = max(float(start), float(b_ts))
                bucket_end = float(b_ts + 3600)
                high_ts: Optional[float] = min(bucket_end, end) if end is not None else bucket_end
                p95_lat = self._query_p95_latency(ptype, target, low_ts, high_ts, lat_cnt)

                self._conn.execute(
                    f"INSERT INTO hourly_rollups(bucket_ts, probe_type, target, "
                    f"{','.join(_ROLLUP_COLS)}) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    f"ON CONFLICT DO UPDATE SET {_UPSERT_SET} WHERE excluded.samples >= samples",
                    (b_ts, ptype, target, samples_n, ok_cnt, avg_lat, p95_lat, max_lat, avg_loss, avg_jit),
                )
            return len(agg_rows)

        return self._transaction(run)

    def compute_daily_rollups(
        self,
        since_day: Optional[str] = None,
        until_day: Optional[str] = None,
    ) -> int:
        """Recompute daily rollups (UTC dates 'YYYY-MM-DD') from raw samples.
        `until_day` is exclusive (if set, only samples strictly before `until_day` 00:00 UTC are scanned).
        """
        start = 0.0
        if since_day:
            start = datetime.strptime(since_day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        end: Optional[float] = None
        if until_day:
            end = datetime.strptime(until_day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()

        def run() -> int:
            where_sql = "WHERE ts >= ? AND ts < ?" if end is not None else "WHERE ts >= ?"
            params: Tuple[Any, ...] = (start, end) if end is not None else (start,)
            agg_rows = self._conn.execute(
                "SELECT strftime('%Y-%m-%d', ts, 'unixepoch') AS day, probe_type, target, "
                "COUNT(*), "
                "SUM(CASE WHEN ok != 0 THEN 1 ELSE 0 END), "
                "AVG(CASE WHEN ok != 0 THEN latency_ms END), "
                "COUNT(CASE WHEN ok != 0 THEN latency_ms END), "
                "MAX(CASE WHEN ok != 0 THEN latency_ms END), "
                "AVG(loss_pct), AVG(jitter_ms) "
                f"FROM probe_samples {where_sql} "
                "GROUP BY day, probe_type, target",
                params,
            ).fetchall()
            for r in agg_rows:
                day_str = str(r[0])
                ptype = str(r[1])
                target = str(r[2])
                samples_n = int(r[3])
                ok_cnt = int(r[4] or 0)
                avg_lat = float(r[5]) if r[5] is not None else None
                lat_cnt = int(r[6] or 0)
                max_lat = float(r[7]) if r[7] is not None else None
                avg_loss = float(r[8]) if r[8] is not None else None
                avg_jit = float(r[9]) if r[9] is not None else None

                day_start = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
                low_ts = max(start, day_start)
                day_end = day_start + 86400.0
                high_ts: Optional[float] = min(day_end, end) if end is not None else day_end
                p95_lat = self._query_p95_latency(ptype, target, low_ts, high_ts, lat_cnt)

                self._conn.execute(
                    f"INSERT INTO daily_rollups(day, probe_type, target, "
                    f"{','.join(_ROLLUP_COLS)}) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    f"ON CONFLICT DO UPDATE SET {_UPSERT_SET} WHERE excluded.samples >= samples",
                    (day_str, ptype, target, samples_n, ok_cnt, avg_lat, p95_lat, max_lat, avg_loss, avg_jit),
                )
            return len(agg_rows)

        return self._transaction(run)

    def purge_old_samples(
        self,
        retention_days: int,
        now_ts: Optional[float] = None,
        vacuum: bool = True,
        *,
        events_retention_days: int = 180,
        hourly_rollup_retention_days: int = 365,
    ) -> int:
        """Roll up boundary buckets, then delete expired raw samples (and long-expired events/rollups)."""
        import time
        now = time.time() if now_ts is None else now_ts
        cutoff = now - retention_days * 86400
        self._write()
        with self._lock:
            old = self._conn.execute("SELECT MIN(ts) FROM probe_samples").fetchone()[0]
            deleted_samples = 0
            if old is not None and old < cutoff:
                # これから削除される [old, cutoff) が属する時間バケット・日付のみを退避集計する（30日全走査を回避）
                hourly_until = float((int(cutoff // 3600) + 1) * 3600)
                cutoff_day = datetime.fromtimestamp(cutoff, tz=timezone.utc).date()
                daily_until = (cutoff_day + timedelta(days=1)).strftime("%Y-%m-%d")
                self.compute_hourly_rollups(old, until_ts=hourly_until)
                self.compute_daily_rollups(
                    datetime.fromtimestamp(old, tz=timezone.utc).strftime("%Y-%m-%d"),
                    until_day=daily_until,
                )
                deleted_samples = int(
                    self._transaction(
                        lambda: self._conn.execute(
                            "DELETE FROM probe_samples WHERE ts < ?", (cutoff,)
                        ).rowcount
                    )
                )

            deleted_aux = 0
            if events_retention_days > 0:
                ev_cutoff = now - events_retention_days * 86400
                deleted_aux += int(
                    self._transaction(
                        lambda: self._conn.execute(
                            "DELETE FROM events WHERE ts < ?", (ev_cutoff,)
                        ).rowcount
                    )
                )
            if hourly_rollup_retention_days > 0:
                hr_cutoff = int(now - hourly_rollup_retention_days * 86400)
                deleted_aux += int(
                    self._transaction(
                        lambda: self._conn.execute(
                            "DELETE FROM hourly_rollups WHERE bucket_ts < ?", (hr_cutoff,)
                        ).rowcount
                    )
                )

            if vacuum and (deleted_samples or deleted_aux):
                try:
                    self._conn.execute("VACUUM")
                except sqlite3.Error as exc:
                    _log.debug("sqlite VACUUM skipped/failed: %s", exc)
            return deleted_samples

    # ---- queries ----
    def get_latest_samples(self) -> List[Dict[str, Any]]:
        """Most recent sample per (probe_type, target)."""
        return self._query(
            "SELECT * FROM probe_samples WHERE id IN "
            "(SELECT MAX(id) FROM probe_samples GROUP BY probe_type, target) "
            "ORDER BY probe_type, target")

    def query_latest_by_probe(self, probe_types: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """Most recent sample per probe_type, aggregating redundant multi-target probes in the latest cycle."""
        redundant_probes = frozenset({"icmp_v4", "icmp_v6", "dns_ext", "http"})
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            for ptype in probe_types:
                latest_row = self._conn.execute(
                    "SELECT * FROM probe_samples WHERE probe_type=? "
                    "ORDER BY ts DESC, id DESC LIMIT 1",
                    (ptype,),
                ).fetchone()
                if latest_row is None:
                    continue
                if ptype not in redundant_probes:
                    out[ptype] = dict(latest_row)
                    continue
                latest_ts = float(latest_row["ts"])
                window_rows = self._conn.execute(
                    "SELECT * FROM probe_samples WHERE probe_type=? AND ts>=? "
                    "ORDER BY ts DESC, id DESC LIMIT 32",
                    (ptype, latest_ts - 5.0),
                ).fetchall()
                per_target: Dict[str, Dict[str, Any]] = {}
                for r in window_rows:
                    tgt = str(r["target"])
                    if tgt not in per_target:
                        per_target[tgt] = dict(r)
                if len(per_target) <= 1:
                    out[ptype] = dict(latest_row)
                    continue
                group = list(per_target.values())
                ok_rows = [r for r in group if r.get("ok")]
                if ok_rows:
                    base = dict(ok_rows[0])
                    lats = [float(r["latency_ms"]) for r in ok_rows if r.get("latency_ms") is not None]
                    losses = [float(r["loss_pct"]) for r in ok_rows if r.get("loss_pct") is not None]
                    jits = [float(r["jitter_ms"]) for r in ok_rows if r.get("jitter_ms") is not None]
                    base["ok"] = 1
                    base["latency_ms"] = round(sum(lats) / len(lats), 3) if lats else None
                    base["loss_pct"] = round(sum(losses) / len(losses), 2) if losses else None
                    base["jitter_ms"] = round(sum(jits) / len(jits), 3) if jits else None
                    base["error"] = None
                    out[ptype] = base
                else:
                    out[ptype] = dict(latest_row)
        return out

    def query_status_bar_slots(
        self,
        start_ts: float,
        end_ts: float,
        slot_seconds: int = 1800,
    ) -> Dict[Tuple[str, int], Dict[str, Any]]:
        """Aggregate 24h status bar slots in SQL using the (ts) index."""
        if slot_seconds <= 0:
            raise ValueError("slot_seconds must be positive")
        out: Dict[Tuple[str, int], Dict[str, Any]] = {}
        with self._lock:
            cur = self._conn.execute(
                "SELECT probe_type, "
                "CAST((ts - ?) / ? AS INTEGER) AS slot_idx, "
                "COUNT(*) AS samples, "
                "SUM(CASE WHEN ok != 0 THEN 1 ELSE 0 END) AS ok_count, "
                "AVG(latency_ms) AS avg_latency_ms, "
                "AVG(loss_pct) AS avg_loss_pct "
                "FROM probe_samples WHERE ts >= ? AND ts < ? "
                "GROUP BY probe_type, slot_idx",
                (start_ts, slot_seconds, start_ts, end_ts),
            )
            for ptype, slot_idx, samples, ok_cnt, avg_lat, avg_loss in cur:
                out[(ptype, int(slot_idx))] = {
                    "samples": int(samples),
                    "ok_count": int(ok_cnt or 0),
                    "avg_latency_ms": float(avg_lat) if avg_lat is not None else None,
                    "avg_loss_pct": float(avg_loss) if avg_loss is not None else None,
                }
        return out

    def query_probe_samples_bucketed(
        self,
        probe_type: str,
        start_ts: float,
        end_ts: float,
        max_points: int = 300,
    ) -> List[Dict[str, Any]]:
        """Return raw or SQL-bucketed timeseries points using the (probe_type, ts) index."""
        if max_points <= 0:
            raise ValueError("max_points must be positive")
        with self._lock:
            r_min = self._conn.execute(
                "SELECT ts FROM probe_samples WHERE probe_type=? AND ts>=? AND ts<=? "
                "ORDER BY ts ASC LIMIT 1",
                (probe_type, start_ts, end_ts),
            ).fetchone()
            if r_min is None:
                return []
            r_max = self._conn.execute(
                "SELECT ts FROM probe_samples WHERE probe_type=? AND ts>=? AND ts<=? "
                "ORDER BY ts DESC LIMIT 1",
                (probe_type, start_ts, end_ts),
            ).fetchone()
            min_ts = float(r_min[0])
            max_ts = float(r_max[0]) if r_max is not None else min_ts
            span = max_ts - min_ts
            bucket_sec = span / float(max_points) if max_points > 0 else 0.0
            redundant_ok_agg = (
                "MAX(CASE WHEN ok != 0 THEN 1 ELSE 0 END)"
                if probe_type in ("icmp_v4", "icmp_v6", "dns_ext", "http")
                else "MIN(CASE WHEN ok != 0 THEN 1 ELSE 0 END)"
            )
            if bucket_sec <= 30.0:
                # 同一サイクル時刻の複数ターゲットを 1 点へ集約してノコギリ波・点数超過を防ぐ
                distinct_cycles = int(
                    self._conn.execute(
                        "SELECT COUNT(DISTINCT CAST(ts AS INTEGER)) "
                        "FROM probe_samples WHERE probe_type=? AND ts>=? AND ts<=?",
                        (probe_type, start_ts, end_ts),
                    ).fetchone()[0]
                )
                if distinct_cycles <= max_points:
                    rows = self._conn.execute(
                        f"SELECT AVG(ts), AVG(CASE WHEN ok != 0 THEN latency_ms END), "
                        f"AVG(loss_pct), AVG(jitter_ms), {redundant_ok_agg}, COUNT(*), MIN(ts_iso) "
                        f"FROM probe_samples WHERE probe_type=? AND ts>=? AND ts<=? "
                        f"GROUP BY CAST(ts AS INTEGER) ORDER BY 1",
                        (probe_type, start_ts, end_ts),
                    ).fetchall()
                    return [
                        {
                            "ts": float(avg_ts),
                            "ts_iso": first_iso if cnt == 1 and first_iso else iso_from_ts(float(avg_ts)),
                            "latency_ms": round(float(avg_lat), 3) if avg_lat is not None else None,
                            "loss_pct": round(float(avg_loss), 2) if avg_loss is not None else None,
                            "jitter_ms": round(float(avg_jit), 3) if avg_jit is not None else None,
                            "ok": bool(ok_val),
                        }
                        for avg_ts, avg_lat, avg_loss, avg_jit, ok_val, cnt, first_iso in rows
                    ]
                bucket_sec = max(1.0, span / float(max_points))

            rows = self._conn.execute(
                f"SELECT AVG(ts), AVG(CASE WHEN ok != 0 THEN latency_ms END), "
                f"AVG(loss_pct), AVG(jitter_ms), {redundant_ok_agg} "
                f"FROM probe_samples WHERE probe_type=? AND ts>=? AND ts<=? "
                f"GROUP BY MIN(?, CAST((ts - ?) / ? AS INTEGER)) "
                f"ORDER BY 1",
                (probe_type, start_ts, end_ts, max_points - 1, min_ts, bucket_sec),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for avg_ts, avg_lat, avg_loss, avg_jit, all_ok in rows:
                t_val = float(avg_ts)
                out.append(
                    {
                        "ts": t_val,
                        "ts_iso": iso_from_ts(t_val),
                        "latency_ms": round(float(avg_lat), 3) if avg_lat is not None else None,
                        "loss_pct": round(float(avg_loss), 2) if avg_loss is not None else None,
                        "jitter_ms": round(float(avg_jit), 3) if avg_jit is not None else None,
                        "ok": bool(all_ok),
                    }
                )
            return out

    def get_timeseries(self, probe_type: str, since_ts: float, until_ts: Optional[float] = None,
                       use_rollups: bool = False) -> List[Dict[str, Any]]:
        until = float("inf") if until_ts is None else until_ts
        if use_rollups:
            return self._query(
                "SELECT * FROM hourly_rollups WHERE probe_type=? AND bucket_ts>=? AND bucket_ts<=? "
                "ORDER BY bucket_ts, target", (probe_type, since_ts, until))
        return self._query(
            "SELECT * FROM probe_samples WHERE probe_type=? AND ts>=? AND ts<=? ORDER BY ts, id",
            (probe_type, since_ts, until))

    def query_hourly_rollups_aggregated(
        self,
        probe_type: str,
        since_ts: float,
        until_ts: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """複数ターゲットの hourly_rollups を bucket_ts ごとに加重平均集約して返す。"""
        until = float("inf") if until_ts is None else float(until_ts)
        return self._query(
            "SELECT bucket_ts, "
            "SUM(samples) AS samples, "
            "SUM(ok_count) AS ok_count, "
            "CASE WHEN SUM(CASE WHEN avg_latency_ms IS NOT NULL THEN ok_count ELSE 0 END) > 0 "
            "THEN SUM(CASE WHEN avg_latency_ms IS NOT NULL THEN avg_latency_ms * ok_count ELSE 0 END) "
            "/ SUM(CASE WHEN avg_latency_ms IS NOT NULL THEN ok_count ELSE 0 END) ELSE NULL END AS avg_latency_ms, "
            "CASE WHEN SUM(CASE WHEN avg_loss_pct IS NOT NULL THEN samples ELSE 0 END) > 0 "
            "THEN SUM(CASE WHEN avg_loss_pct IS NOT NULL THEN avg_loss_pct * samples ELSE 0 END) "
            "/ SUM(CASE WHEN avg_loss_pct IS NOT NULL THEN samples ELSE 0 END) ELSE NULL END AS avg_loss_pct, "
            "CASE WHEN SUM(CASE WHEN avg_jitter_ms IS NOT NULL THEN samples ELSE 0 END) > 0 "
            "THEN SUM(CASE WHEN avg_jitter_ms IS NOT NULL THEN avg_jitter_ms * samples ELSE 0 END) "
            "/ SUM(CASE WHEN avg_jitter_ms IS NOT NULL THEN samples ELSE 0 END) ELSE NULL END AS avg_jitter_ms "
            "FROM hourly_rollups "
            "WHERE probe_type=? AND bucket_ts>=? AND bucket_ts<=? "
            "GROUP BY bucket_ts ORDER BY bucket_ts",
            (probe_type, since_ts, until),
        )

    def query_daily_rollups_aggregated(
        self,
        probe_type: str,
        since_day: str,
    ) -> List[Dict[str, Any]]:
        """複数ターゲットの daily_rollups を day ごとに加重平均集約して返す。"""
        return self._query(
            "SELECT day, "
            "SUM(samples) AS samples, "
            "SUM(ok_count) AS ok_count, "
            "CASE WHEN SUM(CASE WHEN avg_latency_ms IS NOT NULL THEN ok_count ELSE 0 END) > 0 "
            "THEN SUM(CASE WHEN avg_latency_ms IS NOT NULL THEN avg_latency_ms * ok_count ELSE 0 END) "
            "/ SUM(CASE WHEN avg_latency_ms IS NOT NULL THEN ok_count ELSE 0 END) ELSE NULL END AS avg_latency_ms, "
            "CASE WHEN SUM(CASE WHEN avg_loss_pct IS NOT NULL THEN samples ELSE 0 END) > 0 "
            "THEN SUM(CASE WHEN avg_loss_pct IS NOT NULL THEN avg_loss_pct * samples ELSE 0 END) "
            "/ SUM(CASE WHEN avg_loss_pct IS NOT NULL THEN samples ELSE 0 END) ELSE NULL END AS avg_loss_pct, "
            "CASE WHEN SUM(CASE WHEN avg_jitter_ms IS NOT NULL THEN samples ELSE 0 END) > 0 "
            "THEN SUM(CASE WHEN avg_jitter_ms IS NOT NULL THEN avg_jitter_ms * samples ELSE 0 END) "
            "/ SUM(CASE WHEN avg_jitter_ms IS NOT NULL THEN samples ELSE 0 END) ELSE NULL END AS avg_jitter_ms "
            "FROM daily_rollups "
            "WHERE probe_type=? AND day>=? "
            "GROUP BY day ORDER BY day",
            (probe_type, since_day),
        )

    def query_reboots_range(self, since_ts: float, until_ts: float) -> List[Dict[str, Any]]:
        """指定期間の再起動履歴を昇順で返す。"""
        return self._query(
            "SELECT ts, ts_iso, reason FROM reboots WHERE ts >= ? AND ts <= ? ORDER BY ts",
            (since_ts, until_ts),
        )

    def get_reboots(self, limit: int = 200) -> List[Dict[str, Any]]:
        return self._query("SELECT * FROM reboots ORDER BY ts DESC, id DESC LIMIT ?", (limit,))

    def get_events(self, limit: int = 200) -> List[Dict[str, Any]]:
        return self._query("SELECT * FROM events ORDER BY ts DESC, id DESC LIMIT ?", (limit,))
