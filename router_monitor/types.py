"""
router-monitor 全体で共有するコールバック型エイリアス・プロトコル定義。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional, Protocol, Tuple

EventLogger = Callable[..., None]
NotifyFn = Callable[..., Any]
SleepFn = Callable[[float], None]
TimeFn = Callable[[], float]
HostLinkFn = Callable[[], bool]
ArpCheckFn = Callable[[str, str], Optional[bool]]
RebootLogFn = Callable[..., None]
PingResult = Tuple[bool, Optional[float]]
JsonDict = Dict[str, Any]


class RelayProtocol(Protocol):
    """電源制御リレー（RelayController 等）の最小プロトコル。"""

    def check_connectivity(self) -> None: ...
    def get_state(self) -> str: ...
    def ensure_on(self, sleep_fn: SleepFn = ...) -> None: ...
    def power_cycle(self, off_duration: int, sleep_fn: SleepFn = ...) -> None: ...
    def close(self) -> None: ...


class NotifierProtocol(Protocol):
    """通知ディスパッチャ（Notifier 等）の最小プロトコル。"""

    def send(
        self,
        message: str,
        force: bool = False,
        *,
        urgent: bool = False,
        defer_if_offline: bool = False,
        online: bool = True,
    ) -> bool: ...
    def flush_pending(self) -> int: ...
    def close(self) -> None: ...
