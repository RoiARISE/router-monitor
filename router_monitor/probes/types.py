"""
ネットワーク品質プローブの共通データ型定義。
"""

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class ProbeResult:
    """単一プローブ実行結果を表す不変データクラス。"""

    probe_type: str
    target: str
    ok: bool
    latency_ms: Optional[float] = None
    rtt_min_ms: Optional[float] = None
    rtt_max_ms: Optional[float] = None
    jitter_ms: Optional[float] = None
    loss_pct: Optional[float] = None
    status_code: Optional[int] = None
    error: Optional[str] = None
    transmitted: Optional[int] = None
    received: Optional[int] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    ts: Optional[float] = None
    ts_iso: Optional[str] = None
    probe_error: bool = False

    def to_sample_dict(
        self,
        *,
        ts: Optional[float] = None,
        ts_iso: Optional[str] = None,
    ) -> Dict[str, Any]:
        """SQLite `probe_samples` テーブルのカラム互換辞書を返す。"""
        sample_ts = ts if ts is not None else (self.ts if self.ts is not None else time.time())
        if ts_iso is not None:
            sample_ts_iso = ts_iso
        elif self.ts_iso is not None:
            sample_ts_iso = self.ts_iso
        else:
            sample_ts_iso = datetime.fromtimestamp(sample_ts, tz=timezone.utc).astimezone().isoformat()

        return {
            "ts": float(sample_ts),
            "ts_iso": sample_ts_iso,
            "probe_type": self.probe_type,
            "target": self.target,
            "ok": 1 if self.ok else 0,
            "latency_ms": self.latency_ms,
            "rtt_min_ms": self.rtt_min_ms,
            "rtt_max_ms": self.rtt_max_ms,
            "jitter_ms": self.jitter_ms,
            "loss_pct": self.loss_pct,
            "status_code": self.status_code,
            "error": self.error,
        }
