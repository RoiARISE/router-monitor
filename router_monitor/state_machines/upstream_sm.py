"""
UPSTREAM_NORMAL -> UPSTREAM_DOWN -> UPSTREAM_NORMAL

router_ok が True であるものの、external_ok が False の状態が
`fail_threshold` 回連続した場合にトリガーされます。リレーの操作は行わず、
ログ出力と通知のみを行います。
"""

from enum import Enum
from typing import Callable, Optional


class UpstreamState(str, Enum):
    NORMAL = "UPSTREAM_NORMAL"
    DOWN = "UPSTREAM_DOWN"


class UpstreamStateMachine:
    def __init__(
        self,
        fail_threshold: int = 6,
        upstream_reboot_after_seconds: int = 0,
        logger: Optional[Callable] = None,
        notifier: Optional[Callable] = None,
    ):
        self.fail_threshold = fail_threshold
        self.upstream_reboot_after_seconds = upstream_reboot_after_seconds
        self.log = logger or (lambda event, **kw: None)
        self.notify = notifier or (lambda msg: None)

        self.state = UpstreamState.NORMAL
        self.fail_count = 0
        self._notified = False

    def tick(self, router_ok: bool, external_ok: bool) -> None:
        if router_ok and not external_ok:
            self.fail_count += 1
            if self.fail_count >= self.fail_threshold and self.state != UpstreamState.DOWN:
                self.state = UpstreamState.DOWN
                self.log("upstream_down", router_ok=True, external_ok=False)
                if not self._notified:
                    if self.upstream_reboot_after_seconds > 0:
                        wait_min = max(1, self.upstream_reboot_after_seconds // 60)
                        msg = (
                            "⚠️ ルーターは生存していますが、"
                            f"外部回線が不通です。(継続時は約{wait_min}分後に再起動を試行します)"
                        )
                    else:
                        msg = (
                            "⚠️ ルーターは生存していますが、"
                            "上流回線が不通です。再起動は行いません。"
                        )
                    self.notify(msg)
                    self._notified = True
        elif external_ok:
            if self.state == UpstreamState.DOWN:
                self.log("upstream_recovered")
                self.notify("✅ 上流回線が復旧しました")
            self.state = UpstreamState.NORMAL
            self.fail_count = 0
            self._notified = False
        else:
            # router_ok=False, external_ok=False（ルーターも落ちて全断となった場合）
            # 上流回線が復旧したわけではなく、ルーター障害に悪化した（判定不能）状態。
            # 「上流が復旧した」という誤通知は送らず、ルーター側のステートマシンに処理を委ねる。
            if self.state == UpstreamState.DOWN:
                self.log("upstream_state_indeterminate_router_down")
            self.state = UpstreamState.NORMAL
            self.fail_count = 0
            self._notified = False