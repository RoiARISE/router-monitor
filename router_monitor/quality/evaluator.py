"""回線品質評価・相関エンジン（ヒステリシス・根本原因抑制・インシデント管理）。"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Union

from router_monitor.config import Config, QualityThresholdsConfig
from router_monitor.logging_utils import EventLogger
from router_monitor.probes.types import ProbeResult
from router_monitor.quality.signals import QualitySignals, RuleSignal
from router_monitor.storage.sqlite_store import SqliteStore
from router_monitor.types import NotifierProtocol, NotifyFn

_log = logging.getLogger(__name__)

_RULE_LABELS: Dict[str, str] = {
    "router_lan_quality": "ルーター LAN 品質",
    "external_v4_quality": "外部 IPv4 品質",
    "external_v6_quality": "外部 IPv6 品質",
    "ipv4_only_down": "IPv4 のみ通信不能",
    "ipv6_only_down": "IPv6 のみ通信不能",
    "dns_router_fail": "ルーター DNS 異常",
    "dns_ext_fail": "外部 DNS 異常",
    "http_fail": "HTTP/HTTPS 到達性異常",
}


@dataclass
class _RuleState:
    active: bool = False
    degraded_since: Optional[float] = None
    consecutive_bad: int = 0
    consecutive_good: int = 0
    peak_value: Optional[float] = None
    incident_id: Optional[int] = None
    target: str = ""
    summary: str = "正常"
    degraded_summary: str = ""
    suppressed_notify: bool = False


@dataclass(frozen=True)
class _RuleEval:
    kind: str
    target: str
    bad: bool
    severity: str
    metric: Optional[float]
    summary: str


class QualityEvaluator:
    """プローブ結果を評価し、ヒステリシス付きでインシデントと通知を管理する。"""

    def __init__(
        self,
        thresholds: QualityThresholdsConfig,
        *,
        store: Optional[SqliteStore] = None,
        logger: Optional[EventLogger] = None,
        notifier: Optional[Union[NotifyFn, NotifierProtocol]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._thresholds = thresholds
        self._store = store
        self._logger = logger
        self._notifier = notifier
        self._clock = clock
        self._states: Dict[str, _RuleState] = {
            kind: _RuleState() for kind in _RULE_LABELS
        }

    @classmethod
    def from_config(
        cls,
        cfg: Config,
        *,
        store: Optional[SqliteStore] = None,
        logger: Optional[EventLogger] = None,
        notifier: Optional[Union[NotifyFn, NotifierProtocol]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> "QualityEvaluator":
        return cls(
            cfg.quality_monitor.thresholds,
            store=store,
            logger=logger,
            notifier=notifier,
            clock=clock,
        )

    # ---- ルール判定ヘルパー ----
    def _is_icmp_bad(self, r: ProbeResult, rtt_warn_ms: float, *, check_jitter: bool) -> bool:
        if getattr(r, "probe_error", False):
            return False
        if not r.ok:
            return True
        if r.loss_pct is not None and r.loss_pct >= self._thresholds.packet_loss_warn_pct:
            return True
        if r.latency_ms is not None and r.latency_ms >= rtt_warn_ms:
            return True
        if check_jitter and r.jitter_ms is not None and r.jitter_ms >= self._thresholds.jitter_warn_ms:
            return True
        return False

    @staticmethod
    def _icmp_metric(results: Sequence[ProbeResult]) -> Optional[float]:
        lats = [r.latency_ms for r in results if r.latency_ms is not None]
        return max(lats) if lats else None

    @staticmethod
    def _dns_or_http_metric(results: Sequence[ProbeResult]) -> Optional[float]:
        lats = [r.latency_ms for r in results if r.latency_ms is not None]
        return max(lats) if lats else None

    @staticmethod
    def _describe_icmp_bad(results: Sequence[ProbeResult]) -> str:
        parts: List[str] = []
        for r in results:
            if not r.ok:
                parts.append(f"{r.target}: 不通")
            else:
                segs = []
                if r.latency_ms is not None:
                    segs.append(f"RTT={r.latency_ms:.1f}ms")
                if r.loss_pct is not None and r.loss_pct > 0:
                    segs.append(f"loss={r.loss_pct:.0f}%")
                if r.jitter_ms is not None and r.jitter_ms > 0:
                    segs.append(f"jitter={r.jitter_ms:.1f}ms")
                parts.append(f"{r.target}({', '.join(segs) or '異常'})")
        return "; ".join(parts)

    def _eval_rules(self, results: Sequence[ProbeResult]) -> List[_RuleEval]:
        by_type: Dict[str, List[ProbeResult]] = {}
        for r in results:
            by_type.setdefault(r.probe_type, []).append(r)

        evals: List[_RuleEval] = []
        t = self._thresholds

        if "icmp_router" in by_type:
            rs = by_type["icmp_router"]
            bad = any(self._is_icmp_bad(r, t.router_rtt_warn_ms, check_jitter=False) for r in rs)
            sev = "critical" if any(not r.ok for r in rs) else "warn"
            evals.append(
                _RuleEval(
                    kind="router_lan_quality",
                    target=",".join(r.target for r in rs),
                    bad=bad,
                    severity=sev,
                    metric=self._icmp_metric(rs),
                    summary=self._describe_icmp_bad(rs) if bad else "正常",
                )
            )

        if "icmp_v4" in by_type:
            rs = by_type["icmp_v4"]
            bad = all(self._is_icmp_bad(r, t.external_rtt_warn_ms, check_jitter=True) for r in rs)
            sev = "critical" if all(not r.ok for r in rs) else "warn"
            evals.append(
                _RuleEval(
                    kind="external_v4_quality",
                    target=",".join(r.target for r in rs),
                    bad=bad,
                    severity=sev,
                    metric=self._icmp_metric(rs),
                    summary=self._describe_icmp_bad(rs) if bad else "正常",
                )
            )

        if "icmp_v6" in by_type:
            rs = by_type["icmp_v6"]
            bad = all(self._is_icmp_bad(r, t.external_rtt_warn_ms, check_jitter=True) for r in rs)
            sev = "critical" if all(not r.ok for r in rs) else "warn"
            evals.append(
                _RuleEval(
                    kind="external_v6_quality",
                    target=",".join(r.target for r in rs),
                    bad=bad,
                    severity=sev,
                    metric=self._icmp_metric(rs),
                    summary=self._describe_icmp_bad(rs) if bad else "正常",
                )
            )

        if "icmp_v4" in by_type and "icmp_v6" in by_type:
            v4 = by_type["icmp_v4"]
            v6 = by_type["icmp_v6"]
            v4_all_down = all(not r.ok for r in v4)
            v6_all_down = all(not r.ok for r in v6)
            v4_any_ok = any(r.ok for r in v4)
            v6_any_ok = any(r.ok for r in v6)
            evals.append(
                _RuleEval(
                    kind="ipv4_only_down",
                    target=",".join(r.target for r in v4),
                    bad=v4_all_down and v6_any_ok,
                    severity="critical",
                    metric=100.0 if (v4_all_down and v6_any_ok) else 0.0,
                    summary="IPv6 正常 / IPv4 のみ全ターゲット不通"
                    if (v4_all_down and v6_any_ok)
                    else "正常",
                )
            )
            evals.append(
                _RuleEval(
                    kind="ipv6_only_down",
                    target=",".join(r.target for r in v6),
                    bad=v6_all_down and v4_any_ok,
                    severity="warn",
                    metric=100.0 if (v6_all_down and v4_any_ok) else 0.0,
                    summary="IPv4 正常 / IPv6 のみ全ターゲット不通"
                    if (v6_all_down and v4_any_ok)
                    else "正常",
                )
            )

        if "dns_router" in by_type:
            rs = by_type["dns_router"]
            bad = all((not r.ok) or (r.latency_ms is not None and r.latency_ms >= t.dns_warn_ms) for r in rs)
            sev = "critical" if all(not r.ok for r in rs) else "warn"
            evals.append(
                _RuleEval(
                    kind="dns_router_fail",
                    target=",".join(r.target for r in rs),
                    bad=bad,
                    severity=sev,
                    metric=self._dns_or_http_metric(rs),
                    summary=self._describe_l7_bad(rs) if bad else "正常",
                )
            )

        if "dns_ext" in by_type:
            rs = by_type["dns_ext"]
            bad = all((not r.ok) or (r.latency_ms is not None and r.latency_ms >= t.dns_warn_ms) for r in rs)
            sev = "critical" if all(not r.ok for r in rs) else "warn"
            evals.append(
                _RuleEval(
                    kind="dns_ext_fail",
                    target=",".join(r.target for r in rs),
                    bad=bad,
                    severity=sev,
                    metric=self._dns_or_http_metric(rs),
                    summary=self._describe_l7_bad(rs) if bad else "正常",
                )
            )

        if "http" in by_type:
            rs = by_type["http"]
            bad = all((not r.ok) or (r.latency_ms is not None and r.latency_ms >= t.http_warn_ms) for r in rs)
            sev = "critical" if all(not r.ok for r in rs) else "warn"
            evals.append(
                _RuleEval(
                    kind="http_fail",
                    target=",".join(r.target for r in rs),
                    bad=bad,
                    severity=sev,
                    metric=self._dns_or_http_metric(rs),
                    summary=self._describe_l7_bad(rs) if bad else "正常",
                )
            )

        return evals

    @staticmethod
    def _describe_l7_bad(results: Sequence[ProbeResult]) -> str:
        parts: List[str] = []
        for r in results:
            if not r.ok:
                parts.append(f"{r.target}: {r.error or '失敗'}")
            elif r.latency_ms is not None:
                parts.append(f"{r.target}: {r.latency_ms:.0f}ms")
            else:
                parts.append(f"{r.target}: 異常")
        return "; ".join(parts)

    # ---- 副作用 (fail-safe) ----
    def _safe_open_incident(self, ev: _RuleEval, peak: Optional[float]) -> Optional[int]:
        if self._store is None:
            return None
        try:
            return self._store.open_incident(
                kind=ev.kind,
                target=ev.target,
                severity=ev.severity,
                peak_value=peak,
                summary=ev.summary,
            )
        except Exception as exc:
            _log.warning("open_incident failed: %s", exc)
            return None

    def _safe_update_peak(self, incident_id: Optional[int], peak: float, summary: str) -> None:
        if self._store is None or incident_id is None:
            return
        try:
            self._store.update_incident_peak(incident_id, peak, summary=summary)
        except Exception as exc:
            _log.warning("update_incident_peak failed: %s", exc)

    def _safe_resolve_incident(
        self, incident_id: Optional[int], summary: str, peak: Optional[float]
    ) -> None:
        if self._store is None or incident_id is None:
            return
        try:
            self._store.resolve_incident(incident_id, summary=summary, peak_value=peak)
        except Exception as exc:
            _log.warning("resolve_incident failed: %s", exc)

    def _safe_log(self, event: str, **fields: object) -> None:
        if self._logger is None:
            return
        try:
            self._logger(event, **fields)
        except Exception as exc:
            _log.warning("quality logger failed: %s", exc)

    def _safe_notify(self, message: str) -> None:
        if self._notifier is None:
            return
        try:
            send_fn = getattr(self._notifier, "send", None)
            if callable(send_fn):
                send_fn(message)
            else:
                self._notifier(message)  # type: ignore[operator]
        except Exception as exc:
            _log.warning("quality notifier failed: %s", exc)

    # ---- メイン評価 ----
    def evaluate(
        self,
        results: Sequence[ProbeResult],
        *,
        suppress: bool = False,
        deferred_notifications: Optional[List[str]] = None,
    ) -> QualitySignals:
        now = self._clock()
        if suppress:
            for st in self._states.values():
                if not st.active:
                    st.consecutive_bad = 0
                    st.consecutive_good = 0
                    st.peak_value = None
            return self._snapshot(now, suppressed=True)

        def _emit_or_defer(msg: str) -> None:
            if deferred_notifications is not None:
                deferred_notifications.append(msg)
            else:
                self._safe_notify(msg)

        evals = self._eval_rules(results)
        # IPv4/IPv6 片系のみ不通が同時発火している場合は、より具体的な ipv*_only_down に通知を集約する
        eval_by_kind = {ev.kind: ev for ev in evals}
        suppress_generic_v4 = bool(
            eval_by_kind.get("ipv4_only_down") and eval_by_kind["ipv4_only_down"].bad
        )
        suppress_generic_v6 = bool(
            eval_by_kind.get("ipv6_only_down") and eval_by_kind["ipv6_only_down"].bad
        )

        for ev in evals:
            st = self._states[ev.kind]
            st.target = ev.target
            if ev.bad:
                st.consecutive_good = 0
                st.consecutive_bad += 1
                prev_peak = st.peak_value
                if ev.metric is not None and (prev_peak is None or ev.metric > prev_peak):
                    st.peak_value = ev.metric
                st.summary = ev.summary

                if not st.active:
                    if st.consecutive_bad >= self._thresholds.consecutive_alert:
                        st.active = True
                        st.degraded_since = now
                        st.degraded_summary = ev.summary
                        skip_dup_notify = (
                            (ev.kind == "external_v4_quality" and suppress_generic_v4)
                            or (ev.kind == "external_v6_quality" and suppress_generic_v6)
                        )
                        st.suppressed_notify = skip_dup_notify
                        st.incident_id = self._safe_open_incident(ev, st.peak_value)
                        self._safe_log(
                            "quality_degraded",
                            kind=ev.kind,
                            target=ev.target,
                            severity=ev.severity,
                            peak_value=st.peak_value,
                            summary=ev.summary,
                        )
                        if not skip_dup_notify:
                            label = _RULE_LABELS.get(ev.kind, ev.kind)
                            _emit_or_defer(f"⚠️ 回線品質悪化 ({label}): {ev.summary}")
                elif (
                    ev.metric is not None
                    and st.peak_value is not None
                    and (prev_peak is None or st.peak_value > prev_peak)
                ):
                    st.degraded_summary = ev.summary
                    self._safe_update_peak(st.incident_id, st.peak_value, ev.summary)
            else:
                st.consecutive_bad = 0
                if st.active:
                    st.consecutive_good += 1
                    if st.consecutive_good >= self._thresholds.consecutive_recover:
                        duration = max(0.0, now - (st.degraded_since or now))
                        rec_summary = (
                            f"{st.degraded_summary} / 復旧 (継続 {duration:.0f}秒)"
                            if st.degraded_summary
                            else f"復旧 (継続 {duration:.0f}秒)"
                        )
                        self._safe_resolve_incident(st.incident_id, rec_summary, st.peak_value)
                        self._safe_log(
                            "quality_recovered",
                            kind=ev.kind,
                            target=ev.target,
                            duration_seconds=round(duration, 1),
                            peak_value=st.peak_value,
                            summary=rec_summary,
                        )
                        if not st.suppressed_notify:
                            label = _RULE_LABELS.get(ev.kind, ev.kind)
                            _emit_or_defer(f"✅ 回線品質復旧 ({label}): 継続 {duration:.0f}秒")
                        st.active = False
                        st.degraded_since = None
                        st.consecutive_good = 0
                        st.peak_value = None
                        st.incident_id = None
                        st.summary = "正常"
                        st.degraded_summary = ""
                        st.suppressed_notify = False
                else:
                    st.consecutive_good = 0
                    st.peak_value = None
                    st.summary = "正常"

        return self._snapshot(now, suppressed=False)

    def _snapshot(self, now: float, *, suppressed: bool) -> QualitySignals:
        rules: Dict[str, RuleSignal] = {}
        for kind, st in self._states.items():
            dur = (now - st.degraded_since) if (st.active and st.degraded_since is not None) else 0.0
            rules[kind] = RuleSignal(
                kind=kind,
                active=st.active,
                degraded_since=st.degraded_since,
                duration_seconds=max(0.0, dur),
                consecutive_bad=st.consecutive_bad,
                peak_value=st.peak_value,
                summary=st.summary,
            )
        return QualitySignals(updated_at=now, suppressed=suppressed, rules=rules)
