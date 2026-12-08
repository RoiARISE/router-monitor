"""
UPSTREAM_NORMAL -> UPSTREAM_DOWN -> UPSTREAM_NORMAL

router_ok が True であるものの、external_ok が False の状態が
`fail_threshold` 回連続した場合にトリガーされます。リレーの操作は行わず、
ログ出力と通知のみを行います。
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Optional

from router_monitor.logging_utils import noop_event_logger
from router_monitor.state_machines.presenter import (
    format_upstream_down,
    format_upstream_recovered,
)
from router_monitor.types import EventLogger, NotifyFn

if TYPE_CHECKING:
    from router_monitor.config import Config


def effective_upstream_reboot_after(
    normal_seconds: int,
    limited_seconds: Optional[int],
    limited_active: bool,
) -> int:
    """上流長時間不通による再起動待機秒数を一元算出する。

    `normal_seconds <= 0` の場合は上流再起動機能が無効のため `0` を返す。
    `limited_active=True`（NetworkManager が `limited`）かつ `limited_seconds > 0` の場合は
    短縮待機秒数を返し、それ以外は `normal_seconds` を返す。
    """
    if normal_seconds <= 0:
        return 0
    if limited_active and limited_seconds is not None and limited_seconds > 0:
        return limited_seconds
    return normal_seconds


class UpstreamState(str, Enum):
    NORMAL = "UPSTREAM_NORMAL"
    DOWN = "UPSTREAM_DOWN"


class UpstreamStateMachine:
    def __init__(
        self,
        fail_threshold: int = 6,
        upstream_reboot_after_seconds: int = 0,
        upstream_reboot_after_seconds_limited: Optional[int] = None,
        logger: Optional[EventLogger] = None,
        notifier: Optional[NotifyFn] = None,
    ) -> None:
        self.fail_threshold = fail_threshold
        self.upstream_reboot_after_seconds = upstream_reboot_after_seconds
        self.upstream_reboot_after_seconds_limited = upstream_reboot_after_seconds_limited
        self.log: EventLogger = logger or noop_event_logger
        self.notify: NotifyFn = notifier or (lambda msg: None)

        self.state = UpstreamState.NORMAL
        self.fail_count = 0
        self._notified = False

    @classmethod
    def from_config(
        cls,
        cfg: Config,
        *,
        logger: Optional[EventLogger] = None,
        notifier: Optional[NotifyFn] = None,
    ) -> UpstreamStateMachine:
        """設定オブジェクトから UpstreamStateMachine を構築するファクトリ。"""
        return cls(
            fail_threshold=cfg.thresholds.fail_threshold,
            upstream_reboot_after_seconds=cfg.thresholds.upstream_reboot_after_seconds,
            upstream_reboot_after_seconds_limited=cfg.thresholds.upstream_reboot_after_seconds_limited,
            logger=logger,
            notifier=notifier,
        )

    def tick(
        self,
        router_ok: bool,
        external_ok: bool,
        nm_connectivity: Optional[str] = None,
        *,
        partial_upstream_ok: bool = False,
    ) -> None:
        if router_ok and not external_ok and not partial_upstream_ok:
            self.fail_count += 1
            if self.fail_count >= self.fail_threshold and self.state != UpstreamState.DOWN:
                self.state = UpstreamState.DOWN
                self.log("upstream_down", router_ok=True, external_ok=False)
                if not self._notified:
                    effective_wait = effective_upstream_reboot_after(
                        self.upstream_reboot_after_seconds,
                        self.upstream_reboot_after_seconds_limited,
                        nm_connectivity == "limited",
                    )
                    self.notify(format_upstream_down(effective_wait))
                    self._notified = True
        elif external_ok:
            if self.state == UpstreamState.DOWN:
                self.log("upstream_recovered")
                self.notify(format_upstream_recovered())
            self.state = UpstreamState.NORMAL
            self.fail_count = 0
            self._notified = False
        elif router_ok and partial_upstream_ok:
            # IPv4 のみ不通だが IPv6 が正常な片系断では、完全上流断 (UPSTREAM_DOWN) に遷移させず
            # QualityEvaluator の専用ルール (ipv4_only_down) に委ねる。
            self.fail_count = 0
        else:
            # router_ok=False, external_ok=False（ルーターも落ちて全断となった場合）
            # 上流回線が復旧したわけではなく、ルーター障害に悪化した（判定不能）状態。
            # 「上流が復旧した」という誤通知は送らず、ルーター側のステートマシンに処理を委ねる。
            if self.state == UpstreamState.DOWN:
                self.log("upstream_state_indeterminate_router_down")
            self.state = UpstreamState.NORMAL
            self.fail_count = 0
            self._notified = False
