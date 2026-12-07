"""JSONL (events/reboots) から SQLite への移行ユーティリティ。再実行しても重複しない。"""

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union

from router_monitor.storage.sqlite_store import SqliteStore

_log = logging.getLogger(__name__)
_BATCH = 500


def _parse_ts(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _iter_records(path: Optional[Path], stats: Dict[str, int]) -> Iterator[Dict[str, Any]]:
    if path is None or not Path(path).is_file():
        return
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                stats["skipped_corrupt"] += 1
                continue
            if not isinstance(rec, dict):
                stats["skipped_corrupt"] += 1
                continue
            ts = _parse_ts(rec.get("timestamp", rec.get("ts")))
            if ts is None:
                stats["skipped_corrupt"] += 1
                continue
            rec["_ts"] = ts
            yield rec


def _num(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _ping_samples(rec: Dict[str, Any], *, router_target: str = "router") -> List[Dict[str, Any]]:
    ts = rec["_ts"]
    iso = rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None
    out = []
    for key, okkey, ptype, target in (
            ("router_ping_ms", "router_ok", "icmp_router", router_target),
            ("external_ping_ms", "external_ok", "icmp_v4", rec.get("external_host") or "external")):
        if okkey not in rec:
            continue
        ok = bool(rec[okkey])
        out.append({"ts": ts, "ts_iso": iso, "probe_type": ptype, "target": str(target),
                    "ok": ok, "latency_ms": _num(rec.get(key)),
                    "loss_pct": 0.0 if ok else 100.0})
    return out


def migrate_jsonl_to_sqlite(
    events_path: Optional[Union[str, Path]],
    reboots_path: Optional[Union[str, Path]],
    db_path: Union[str, Path],
    *,
    router_target: str = "router",
) -> Dict[str, int]:
    stats = {"samples": 0, "events": 0, "reboots": 0, "skipped_corrupt": 0, "skipped_duplicate": 0}
    ev_p = Path(events_path) if events_path else None
    rb_p = Path(reboots_path) if reboots_path else None
    with SqliteStore(db_path) as store:
        # existing keys for idempotency (tuple key avoids delimiter collision on '|')
        seen_samples = {
            (r["ts"], r["probe_type"], r["target"])
            for r in store._query("SELECT ts, probe_type, target FROM probe_samples")
        }
        seen_events = {
            (r["ts"], r["event"])
            for r in store._query("SELECT ts, event FROM events")
        }
        seen_reboots = {r["ts"] for r in store._query("SELECT ts FROM reboots")}

        samples: List[Dict[str, Any]] = []
        events: List[Dict[str, Any]] = []
        reboots: List[Dict[str, Any]] = []

        def flush() -> None:
            if samples or events or reboots:
                store.record_cycle_batch(samples, events, reboots)
                samples.clear()
                events.clear()
                reboots.clear()

        for rec in _iter_records(ev_p, stats):
            ts, name = rec["_ts"], rec.get("event")
            if not isinstance(name, str):
                stats["skipped_corrupt"] += 1
                continue
            if name == "ping_cycle":
                for s in _ping_samples(rec, router_target=router_target):
                    key = (s["ts"], s["probe_type"], s["target"])
                    if key in seen_samples:
                        stats["skipped_duplicate"] += 1
                        continue
                    seen_samples.add(key)
                    samples.append(s)
                    stats["samples"] += 1
            else:
                if (ts, name) in seen_events:
                    stats["skipped_duplicate"] += 1
                    continue
                seen_events.add((ts, name))
                fields = {k: v for k, v in rec.items() if k not in ("timestamp", "ts", "event", "_ts")}
                events.append({"ts": ts, "ts_iso": rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None,
                               "event": name, "fields": fields})
                stats["events"] += 1
            if len(samples) + len(events) >= _BATCH:
                flush()

        for rec in _iter_records(rb_p, stats):
            if rec["_ts"] in seen_reboots:
                stats["skipped_duplicate"] += 1
                continue
            seen_reboots.add(rec["_ts"])
            extra = {k: v for k, v in rec.items()
                     if k not in ("timestamp", "ts", "event", "_ts", "attempt",
                                  "off_duration_seconds", "reason")}
            att, off = rec.get("attempt"), rec.get("off_duration_seconds")
            reboots.append({
                "ts": rec["_ts"],
                "ts_iso": rec.get("timestamp") if isinstance(rec.get("timestamp"), str) else None,
                "attempt": int(att) if isinstance(att, (int, float)) and not isinstance(att, bool) else None,
                "off_duration_seconds": int(off) if isinstance(off, (int, float)) and not isinstance(off, bool) else None,
                "reason": rec.get("reason") if isinstance(rec.get("reason"), str) else None,
                "extra": extra or None})
            stats["reboots"] += 1
            if len(reboots) >= _BATCH:
                flush()
        flush()
    return stats


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Import JSONL logs into SQLite")
    ap.add_argument("--events", default="data/events.jsonl")
    ap.add_argument("--reboots", default="data/reboots.jsonl")
    ap.add_argument("--db", default="data/monitor.db")
    args = ap.parse_args(argv)
    result = migrate_jsonl_to_sqlite(args.events, args.reboots, args.db)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
