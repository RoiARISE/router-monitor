"""品質評価エンジンの純粋データスナップショット型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional


@dataclass(frozen=True)
class RuleSignal:
    """単一品質ルールの現在状態を表す不変データ。"""

    kind: str
    active: bool
    degraded_since: Optional[float]
    duration_seconds: float
    consecutive_bad: int
    peak_value: Optional[float]
    summary: str


@dataclass(frozen=True)
class QualitySignals:
    """全品質ルールの集約スナップショット（将来の再起動条件拡張用フック）。"""

    updated_at: float
    suppressed: bool
    rules: Dict[str, RuleSignal] = field(default_factory=dict)

    def _is_active(self, key: str) -> bool:
        sig = self.rules.get(key)
        return bool(sig is not None and sig.active)

    @property
    def router_dns_ok(self) -> bool:
        return not self._is_active("dns_router_fail")

    @property
    def ext_v4_ok(self) -> bool:
        return not (self._is_active("external_v4_quality") or self._is_active("ipv4_only_down"))

    @property
    def ext_v6_ok(self) -> bool:
        return not (self._is_active("external_v6_quality") or self._is_active("ipv6_only_down"))

    @property
    def http_ok(self) -> bool:
        return not self._is_active("http_fail")

    @property
    def any_active(self) -> bool:
        return any(r.active for r in self.rules.values())
