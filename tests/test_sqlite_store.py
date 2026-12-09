import dataclasses
import json
import os
import stat
import threading

import pytest

from router_monitor.storage import SqliteStore
from router_monitor.storage.migrate_jsonl import main as migrate_main
from router_monitor.storage.migrate_jsonl import migrate_jsonl_to_sqlite

H = 3600
BASE = 1_700_000_000 // 86400 * 86400  # UTC midnight


def S(ts, ok=True, lat=10.0, ptype="icmp_v4", target="1.1.1.1", **kw):
    d = dict(ts=ts, probe_type=ptype, target=target, ok=ok, latency_ms=lat)
    d.update(kw)
    return d


@pytest.fixture
def store(tmp_path):
    s = SqliteStore(tmp_path / "m.db")
    yield s
    s.close()


def test_schema_and_pragmas(store, tmp_path):
    assert store.schema_version() == 1
    assert store.connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert store.connection.execute("PRAGMA cache_size").fetchone()[0] == -512
    names = {r[0] for r in store.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"probe_samples", "hourly_rollups", "daily_rollups", "incidents",
            "wan_ip_history", "reboots", "events"} <= names
    idx = {r[0] for r in store.connection.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert any("type_ts" in i for i in idx)
    assert stat.S_IMODE(os.stat(tmp_path / "m.db").st_mode) == 0o600


def test_reopen_keeps_data(tmp_path):
    with SqliteStore(tmp_path / "a.db") as s:
        s.insert_probe_samples([S(BASE)])
    with SqliteStore(tmp_path / "a.db") as s:
        assert len(s.get_latest_samples()) == 1


@dataclasses.dataclass
class Sample:
    ts: float
    probe_type: str
    target: str
    ok: bool
    latency_ms: float = None


def test_insert_dict_and_dataclass(store):
    n = store.insert_probe_samples([S(BASE), Sample(BASE + 1, "dns", "x", False)])
    assert n == 2
    rows = store.get_timeseries("dns", 0)
    assert rows[0]["ok"] == 0 and rows[0]["ts_iso"]


def test_insert_atomic_on_bad_sample(store):
    with pytest.raises(ValueError):
        store.insert_probe_samples([S(BASE), {"ts": 1}])
    assert store.get_timeseries("icmp_v4", 0) == []


def test_record_cycle_batch(store):
    r = store.record_cycle_batch(
        samples=[S(BASE)],
        events=[{"ts": BASE, "event": "x", "fields": {"a": 1}}],
        reboots=[{"ts": BASE, "attempt": 1, "off_duration_seconds": 30, "extra": {"k": 2}}])
    assert r == {"samples": 1, "events": 1, "reboots": 1}
    assert json.loads(store.get_events()[0]["fields_json"]) == {"a": 1}
    assert json.loads(store.get_reboots()[0]["extra_json"]) == {"k": 2}


def test_incidents(store):
    i = store.open_incident("loss", "router", "warn", started_at=BASE, peak_value=5)
    assert [x["id"] for x in store.get_open_incidents()] == [i]
    assert store.update_incident_peak(i, 3) is True
    assert store.get_incidents()[0]["peak_value"] == 5
    store.update_incident_peak(i, 9)
    assert store.resolve_incident(i, resolved_at=BASE + 60, summary="ok") is True
    assert store.resolve_incident(i) is False
    row = store.get_incidents()[0]
    assert row["peak_value"] == 9 and row["resolved_at"] == BASE + 60 and row["summary"] == "ok"
    assert store.get_open_incidents() == []


def test_wan_ip(store):
    assert store.record_wan_ip(4, "1.2.3.4", ts=BASE) is True
    assert store.record_wan_ip(4, "1.2.3.4", ts=BASE + 1) is False
    assert store.record_wan_ip(6, "::1", ts=BASE) is True
    assert store.record_wan_ip(4, "5.6.7.8", source="s", ts=BASE + 2) is True
    latest = store.get_latest_wan_ips()
    assert latest[4]["ip_address"] == "5.6.7.8" and latest[4]["previous_ip"] == "1.2.3.4"
    assert latest[6]["previous_ip"] is None
    assert len(store.get_wan_ip_history()) == 3


def test_hourly_rollups(store):
    lats = list(range(1, 21))  # 1..20
    store.insert_probe_samples(
        [S(BASE + i, lat=float(v), loss_pct=1.0, jitter_ms=2.0) for i, v in enumerate(lats)]
        + [S(BASE + 30, ok=False, lat=None, loss_pct=100.0)]
        + [S(BASE + H + 1, lat=50.0)])
    assert store.compute_hourly_rollups() == 2
    rows = store.get_timeseries("icmp_v4", BASE, use_rollups=True)
    r = rows[0]
    assert r["samples"] == 21 and r["ok_count"] == 20
    assert r["avg_latency_ms"] == pytest.approx(10.5)
    assert r["p95_latency_ms"] == 19.0 and r["max_latency_ms"] == 20.0
    assert r["avg_loss_pct"] == pytest.approx((20 + 100) / 21)
    assert r["avg_jitter_ms"] == 2.0
    assert rows[1]["bucket_ts"] == BASE + H
    # incremental recompute is idempotent
    store.compute_hourly_rollups(BASE + H)
    assert store.connection.execute("SELECT COUNT(*) FROM hourly_rollups").fetchone()[0] == 2


def test_daily_rollups(store):
    store.insert_probe_samples([S(BASE + 10, lat=10.0), S(BASE + 5 * H, lat=30.0),
                                S(BASE + 86400 + 1, lat=7.0)])
    assert store.compute_daily_rollups() == 2
    rows = store.connection.execute("SELECT * FROM daily_rollups ORDER BY day").fetchall()
    assert rows[0]["samples"] == 2 and rows[0]["avg_latency_ms"] == 20.0 and rows[0]["max_latency_ms"] == 30.0
    assert store.compute_daily_rollups(since_day=rows[1]["day"]) == 1


def test_purge_keeps_rollups(store):
    now = BASE + 100 * 86400
    store.insert_probe_samples([S(BASE + 10, lat=10.0), S(now - 10, lat=5.0)])
    assert store.purge_old_samples(30, now_ts=now) == 1
    assert len(store.get_timeseries("icmp_v4", 0)) == 1
    assert store.connection.execute("SELECT COUNT(*) FROM hourly_rollups").fetchone()[0] >= 1
    assert store.connection.execute("SELECT COUNT(*) FROM daily_rollups").fetchone()[0] >= 1
    assert store.purge_old_samples(30, now_ts=now) == 0


def test_latest_and_timeseries(store):
    store.insert_probe_samples([S(BASE, lat=1.0), S(BASE + 1, lat=2.0), S(BASE, ptype="dns", target="d")])
    lat = {(r["probe_type"], r["target"]): r["latency_ms"] for r in store.get_latest_samples()}
    assert lat == {("icmp_v4", "1.1.1.1"): 2.0, ("dns", "d"): 1.0 if False else 10.0}
    assert len(store.get_timeseries("icmp_v4", BASE, BASE)) == 1
    assert len(store.get_timeseries("icmp_v4", BASE)) == 2


def test_limits_order(store):
    store.record_cycle_batch(events=[{"ts": BASE + i, "event": "e"} for i in range(5)],
                             reboots=[{"ts": BASE + i} for i in range(5)])
    assert [e["ts"] for e in store.get_events(2)] == [BASE + 4, BASE + 3]
    assert len(store.get_reboots(3)) == 3


def test_thread_safety(store):
    def work(k):
        for i in range(25):
            store.insert_probe_samples([S(BASE + k * 100 + i)])
    ts = [threading.Thread(target=work, args=(k,)) for k in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(store.get_timeseries("icmp_v4", 0)) == 200


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs non-root POSIX")
def test_read_only_in_readonly_dir(tmp_path):
    d = tmp_path / "ro"
    d.mkdir()
    db = d / "m.db"
    with SqliteStore(db) as s:
        s.insert_probe_samples([S(BASE)])
        s.record_wan_ip(4, "1.1.1.1")
    os.chmod(db, 0o444)
    os.chmod(d, 0o555)
    try:
        with SqliteStore(db, read_only=True) as r:
            assert len(r.get_latest_samples()) == 1
            assert r.get_latest_wan_ips()[4]["ip_address"] == "1.1.1.1"
            assert r.connection.execute("PRAGMA cache_size").fetchone()[0] == -512
            with pytest.raises(RuntimeError):
                r.insert_probe_samples([S(BASE)])
        import sqlite3
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)
        assert c.execute("SELECT COUNT(*) FROM probe_samples").fetchone()[0] == 1
        c.close()
    finally:
        os.chmod(d, 0o755)


def test_read_only_missing_db(tmp_path):
    import sqlite3
    with pytest.raises(sqlite3.OperationalError):
        SqliteStore(tmp_path / "none.db", read_only=True)


# ---- migration ----
def _write_logs(tmp_path):
    ev = tmp_path / "events.jsonl"
    rb = tmp_path / "reboots.jsonl"
    ev.write_text("\n".join([
        json.dumps({"timestamp": "2026-11-30T19:05:12+09:00", "event": "monitor_started"}),
        json.dumps({"timestamp": "2026-11-30T19:05:42+09:00", "event": "ping_cycle", "router_ok": True,
                    "external_ok": False, "router_ping_ms": 3.3, "external_ping_ms": None,
                    "external_host": "8.8.8.8"}),
        "{not json", "", "[1,2]",
        json.dumps({"timestamp": "bad", "event": "x"}),
        json.dumps({"timestamp": "2026-11-30T19:06:00+09:00", "event": "router_down", "n": 3}),
    ]) + "\n")
    rb.write_text(json.dumps({"timestamp": "2026-06-21T01:33:42+09:00", "event": "reboot",
                              "attempt": 1, "off_duration_seconds": 30}) + "\n{broken\n")
    return ev, rb


def test_migrate(tmp_path):
    ev, rb = _write_logs(tmp_path)
    db = tmp_path / "x.db"
    st = migrate_jsonl_to_sqlite(ev, rb, db)
    assert st["samples"] == 2 and st["events"] == 2 and st["reboots"] == 1
    assert st["skipped_corrupt"] == 4
    with SqliteStore(db, read_only=True) as s:
        by = {r["probe_type"]: r for r in s.get_latest_samples()}
        assert by["icmp_router"]["latency_ms"] == 3.3 and by["icmp_router"]["ok"] == 1
        assert by["icmp_v4"]["ok"] == 0 and by["icmp_v4"]["target"] == "8.8.8.8"
        names = {e["event"] for e in s.get_events()}
        assert names == {"monitor_started", "router_down"}
        assert s.get_reboots()[0]["off_duration_seconds"] == 30
    # idempotent
    st2 = migrate_jsonl_to_sqlite(ev, rb, db)
    assert st2["samples"] == st2["events"] == st2["reboots"] == 0
    assert st2["skipped_duplicate"] == 5


def test_migrate_missing_files_and_cli(tmp_path, capsys):
    db = tmp_path / "y.db"
    assert migrate_jsonl_to_sqlite(tmp_path / "no", None, db)["samples"] == 0
    ev, rb = _write_logs(tmp_path)
    assert migrate_main(["--events", str(ev), "--reboots", str(rb), "--db", str(tmp_path / "z.db")]) == 0
    assert json.loads(capsys.readouterr().out)["reboots"] == 1


def test_rollups_not_corrupted_after_partial_purge(store):
    store.insert_probe_samples([S(BASE + i * 10, lat=10.0) for i in range(10)])
    store.compute_hourly_rollups()
    store.compute_daily_rollups()
    # cutoff mid-hour: deletes first 5 samples
    assert store.purge_old_samples(1, now_ts=BASE + 50 + 86400) == 5
    store.compute_hourly_rollups()
    store.compute_daily_rollups()
    assert store.connection.execute("SELECT samples FROM hourly_rollups").fetchone()[0] == 10
    assert store.connection.execute("SELECT samples FROM daily_rollups").fetchone()[0] == 10


def test_read_only_path_with_special_chars(tmp_path):
    d = tmp_path / "we?ird#dir%20"
    d.mkdir()
    with SqliteStore(d / "m.db") as s:
        s.insert_probe_samples([S(BASE)])
    with SqliteStore(d / "m.db", read_only=True) as r:
        assert len(r.get_latest_samples()) == 1


def test_sql_aggregation_query_helpers(store):
    store.insert_probe_samples(
        [S(BASE + 10, lat=10.0), S(BASE + 40, lat=20.0), S(BASE + 10, ptype="dns_ext", target="1.1.1.1", lat=30.0)]
    )
    latest = store.query_latest_by_probe(["icmp_v4", "dns_ext", "http"])
    assert set(latest.keys()) == {"icmp_v4", "dns_ext"}
    assert latest["icmp_v4"]["latency_ms"] == 20.0

    slots = store.query_status_bar_slots(BASE, BASE + 3600, 1800)
    assert slots[("icmp_v4", 0)]["samples"] == 2
    assert slots[("icmp_v4", 0)]["ok_count"] == 2
    assert slots[("icmp_v4", 0)]["avg_latency_ms"] == pytest.approx(15.0)

    # Empty window
    assert store.query_probe_samples_bucketed("icmp_v4", BASE + 7200, BASE + 10800) == []

    # Large span (> 30s/bucket) -> SQL bucketing <= max_points
    store.insert_probe_samples([S(BASE + 3600 + i * 60, lat=float(i % 10)) for i in range(600)])
    pts = store.query_probe_samples_bucketed("icmp_v4", BASE + 3600, BASE + 3600 + 600 * 60, max_points=50)
    assert 1 < len(pts) <= 50
    assert {"ts", "ts_iso", "latency_ms", "loss_pct", "jitter_ms", "ok"} <= set(pts[0].keys())


def test_sqlite_store_reentrant_transaction_uses_savepoint(tmp_path):
    db_path = tmp_path / "nested.db"
    with SqliteStore(db_path) as store:
        def _outer():
            store.insert_probe_samples(
                [{"ts": 1000.0, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": 1, "latency_ms": 5.0}]
            )
            # 内側トランザクションのロールバックが外側コミットを壊さないこと
            try:
                def _inner_fail():
                    store.insert_probe_samples(
                        [{"ts": 1001.0, "probe_type": "icmp_v4", "target": "8.8.8.8", "ok": 1, "latency_ms": 6.0}]
                    )
                    raise RuntimeError("inner rollback")

                store._transaction(_inner_fail)
            except RuntimeError:
                pass

        store._transaction(_outer)
        rows = store.get_latest_samples()
        assert [r["target"] for r in rows] == ["1.1.1.1"]


def test_sqlite_store_resolve_stale_open_incidents(tmp_path):
    db_path = tmp_path / "inc.db"
    with SqliteStore(db_path) as store:
        store.open_incident(kind="dns_ext_fail", target="1.1.1.1", severity="warn", started_at=1000.0, summary="slow")
        assert len(store.get_open_incidents()) == 1
        closed = store.resolve_stale_open_incidents(resolved_at=2000.0)
        assert closed == 1
        assert store.get_open_incidents() == []




def test_transaction_rolls_back_on_commit_failure_without_deadlock(tmp_path):
    """COMMIT 失敗時に ROLLBACK が発行され、次のトランザクションがデッドロックしないこと。"""
    import sqlite3

    store = SqliteStore(tmp_path / "commit_fail.db")
    try:
        orig_conn = store._conn

        class _CommitFailConn:
            def __init__(self, inner):
                self._inner = inner
                self.failed_once = False

            def execute(self, sql, *args, **kwargs):
                if sql == "COMMIT" and not self.failed_once:
                    self.failed_once = True
                    raise sqlite3.OperationalError("simulated disk full on COMMIT")
                return self._inner.execute(sql, *args, **kwargs)

            def executemany(self, sql, *args, **kwargs):
                return self._inner.executemany(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        store._conn = _CommitFailConn(orig_conn)  # type: ignore[assignment]
        with pytest.raises(sqlite3.OperationalError, match="simulated disk full"):
            store.insert_probe_samples([{"ts": 1000.0, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True}])
        # ロールバック済みのため、以降の書き込みが正常に成功すること
        store._conn = orig_conn
        assert store.insert_probe_samples([{"ts": 1001.0, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True}]) == 1
    finally:
        store.close()


def test_purge_old_samples_bounds_rollup_window_and_validates_args(tmp_path):
    """purge_old_samples が削除境界より新しい日次バケットまで再集計しないこと、および不正引数を拒否すること。"""
    store = SqliteStore(tmp_path / "bounded.db")
    try:
        now_ts = 1_750_000_000.0
        old_ts = now_ts - 35 * 86400
        recent_ts = now_ts - 3600
        store.insert_probe_samples([
            {"ts": old_ts, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True, "latency_ms": 10.0, "loss_pct": 0.0},
            {"ts": recent_ts, "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True, "latency_ms": 20.0, "loss_pct": 0.0},
        ])
        deleted = store.purge_old_samples(retention_days=30, now_ts=now_ts, vacuum=False)
        assert deleted == 1
        # 直近サンプル（削除対象外）の時刻は purge の境界集計に含まれない
        recent_bucket = int(recent_ts // 3600) * 3600
        rows = store.get_timeseries("icmp_v4", recent_bucket, recent_bucket, use_rollups=True)
        assert rows == []

        with pytest.raises(ValueError, match="slot_seconds"):
            store.query_status_bar_slots(0.0, 100.0, slot_seconds=0)
        with pytest.raises(ValueError, match="max_points"):
            store.query_probe_samples_bucketed("icmp_v4", 0.0, 100.0, max_points=0)
    finally:
        store.close()


def test_record_wan_ip_ignores_ipv6_same_64_rotation_and_records_prefix_change(tmp_path):
    store = SqliteStore(tmp_path / "wan.db")
    try:
        assert store.record_wan_ip(6, "2400:4051:2f60:cc00:7731:d2cd:729f:d18c", ts=1000.0) is True
        # Same /64 interface ID change must not insert a new row, but updates current ip_address in place
        assert store.record_wan_ip(6, "2400:4051:2f60:cc00:5061:59e2:2e45:6efc", ts=2000.0) is False
        assert len(store.get_wan_ip_history()) == 1
        latest_after_rot = store.get_latest_wan_ips()[6]
        assert latest_after_rot["ip_address"] == "2400:4051:2f60:cc00:5061:59e2:2e45:6efc"
        assert latest_after_rot["detected_at"] == 1000.0

        # Different /64 prefix must record a new row with previous_ip equal to latest observed address
        assert store.record_wan_ip(6, "2400:4051:2f60:cc01::abcd", ts=3000.0) is True
        hist = store.get_wan_ip_history()
        assert len(hist) == 2
        assert hist[0]["ip_address"] == "2400:4051:2f60:cc01::abcd"
        assert hist[0]["previous_ip"] == "2400:4051:2f60:cc00:5061:59e2:2e45:6efc"
    finally:
        store.close()


def test_get_daily_quality_stats_falls_back_to_daily_rollups_after_purge(tmp_path):
    """Gemini P3-1: raw_retention_days 超過で生データが削除された過去日でも daily_rollups から品質統計を返すこと。"""
    from datetime import datetime, timezone

    from router_monitor.stats import get_daily_quality_stats

    db_path = tmp_path / "rollup_fallback.db"
    old_dt = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
    now_ts = old_dt.timestamp() + 60 * 86400
    with SqliteStore(db_path) as st:
        st.insert_probe_samples([
            {"ts": old_dt.timestamp(), "probe_type": "icmp_v4", "target": "1.1.1.1", "ok": True, "latency_ms": 12.5, "loss_pct": 0.0, "jitter_ms": 1.2},
            {"ts": old_dt.timestamp() + 30, "probe_type": "dns_ext", "target": "1.1.1.1", "ok": True, "latency_ms": 18.0},
        ])
        assert st.purge_old_samples(retention_days=30, now_ts=now_ts, vacuum=False) == 2

    qstats = get_daily_quality_stats(db_path, old_dt)
    assert qstats["has_data"] is True
    assert qstats["icmp_v4"]["samples"] == 1
    assert qstats["icmp_v4"]["avg_rtt_ms"] == 12.5
    assert qstats["dns_ext"]["samples"] == 1
    assert qstats["dns_ext"]["avg_ms"] == 18.0


def test_sql_rollups_match_reference_aggregate_across_edge_cases(tmp_path):
    """SQL GROUP BY + nearest-rank P95 が旧 Python _aggregate() と全バケットで一致すること。"""
    import random
    from datetime import datetime, timezone

    from router_monitor.storage.sqlite_store import _aggregate

    rng = random.Random(42)
    db_path = tmp_path / "equiv.db"

    samples = []
    # P95 境界サイズ (0件ok, 1件, 19件, 20件, 21件, 37件) + 複数プローブ・複数日
    bucket_configs = [
        (BASE + 0 * H, "icmp_v4", "1.1.1.1", 0),   # all failures -> lat empty
        (BASE + 1 * H, "icmp_v4", "1.1.1.1", 1),
        (BASE + 2 * H, "icmp_v4", "1.1.1.1", 19),
        (BASE + 3 * H, "icmp_v4", "1.1.1.1", 20),
        (BASE + 4 * H, "icmp_v4", "1.1.1.1", 21),
        (BASE + 5 * H, "dns_ext", "8.8.8.8", 37),
        (BASE + 26 * H, "http", "https://example.net", 15),
    ]
    for b_ts, ptype, tgt, ok_n in bucket_configs:
        for i in range(ok_n):
            samples.append({
                "ts": b_ts + i * 10.0 + 0.5,
                "probe_type": ptype,
                "target": tgt,
                "ok": True,
                "latency_ms": round(rng.uniform(1.0, 250.0), 3) if i % 11 != 10 else None,
                "loss_pct": 0.0 if i % 5 != 0 else None,
                "jitter_ms": round(rng.uniform(0.1, 5.0), 3) if i % 3 != 0 else None,
            })
        # ok=False (with non-null latency_ms too, ensuring ok=0 latency is ignored)
        for j in range(3):
            samples.append({
                "ts": b_ts + 3000.0 + j,
                "probe_type": ptype,
                "target": tgt,
                "ok": False,
                "latency_ms": 999.0 if j == 0 else None,
                "loss_pct": 100.0,
                "jitter_ms": None,
            })

    # Reference Python grouping
    ref_hourly = {}
    ref_daily = {}
    for s in samples:
        row_tuple = (1 if s["ok"] else 0, s["latency_ms"], s["loss_pct"], s["jitter_ms"])
        hk = (int(s["ts"] // 3600) * 3600, s["probe_type"], s["target"])
        ref_hourly.setdefault(hk, []).append(row_tuple)
        day = datetime.fromtimestamp(s["ts"], tz=timezone.utc).strftime("%Y-%m-%d")
        dk = (day, s["probe_type"], s["target"])
        ref_daily.setdefault(dk, []).append(row_tuple)

    with SqliteStore(db_path) as st:
        st.insert_probe_samples(samples)
        assert st.compute_hourly_rollups() == len(ref_hourly)
        assert st.compute_daily_rollups() == len(ref_daily)

        for (b_ts, ptype, tgt), rows in ref_hourly.items():
            exp = _aggregate(rows)
            got = st.connection.execute(
                "SELECT samples, ok_count, avg_latency_ms, p95_latency_ms, "
                "max_latency_ms, avg_loss_pct, avg_jitter_ms "
                "FROM hourly_rollups WHERE bucket_ts=? AND probe_type=? AND target=?",
                (b_ts, ptype, tgt),
            ).fetchone()
            assert got["samples"] == exp[0]
            assert got["ok_count"] == exp[1]
            assert got["avg_latency_ms"] == pytest.approx(exp[2])
            assert got["p95_latency_ms"] == exp[3]
            assert got["max_latency_ms"] == exp[4]
            assert got["avg_loss_pct"] == pytest.approx(exp[5])
            assert got["avg_jitter_ms"] == pytest.approx(exp[6])

        for (day, ptype, tgt), rows in ref_daily.items():
            exp = _aggregate(rows)
            got = st.connection.execute(
                "SELECT samples, ok_count, avg_latency_ms, p95_latency_ms, "
                "max_latency_ms, avg_loss_pct, avg_jitter_ms "
                "FROM daily_rollups WHERE day=? AND probe_type=? AND target=?",
                (day, ptype, tgt),
            ).fetchone()
            assert got["samples"] == exp[0]
            assert got["ok_count"] == exp[1]
            assert got["avg_latency_ms"] == pytest.approx(exp[2])
            assert got["p95_latency_ms"] == exp[3]
            assert got["max_latency_ms"] == exp[4]
            assert got["avg_loss_pct"] == pytest.approx(exp[5])
            assert got["avg_jitter_ms"] == pytest.approx(exp[6])


def test_shrink_memory_and_storage_maintenance_trim(tmp_path, monkeypatch):
    """shrink_memory() が RW/RO/クローズ済みで安全に動作し、_run_storage_maintenance が呼ぶこと。"""
    import main as main_mod

    db_path = tmp_path / "maint.db"
    with SqliteStore(db_path) as st:
        st.insert_probe_samples([S(BASE + i, lat=float(i + 1)) for i in range(10)])
        st.shrink_memory()

    with SqliteStore(db_path, read_only=True) as ro:
        ro.shrink_memory()
    ro.shrink_memory()  # closed store is a safe no-op

    calls = []
    orig_shrink = SqliteStore.shrink_memory
    monkeypatch.setattr(
        SqliteStore,
        "shrink_memory",
        lambda self: (calls.append("shrink"), orig_shrink(self))[1],
    )
    monkeypatch.setattr(main_mod, "_trim_process_memory", lambda: calls.append("trim"))

    with SqliteStore(db_path) as st2:
        main_mod._run_storage_maintenance(st2, retention_days=30, since_ts=BASE, vacuum=False)

    assert "shrink" in calls
    assert "trim" in calls
