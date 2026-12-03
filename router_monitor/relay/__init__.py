"""リレー制御の抽象プロトコルと Home Assistant 実装を公開するパッケージ。"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from router_monitor.relay.home_assistant import (
    HomeAssistantAuthError,
    HomeAssistantUnreachable,
    RelayController,
    RelayOperationFailed,
)


@runtime_checkable
class Relay(Protocol):
    """電源リレー実装が満たすべき最小インタフェース。"""

    def get_state(self) -> str: ...

    def turn_on(self) -> None: ...

    def turn_off(self) -> None: ...

    def ensure_on(self) -> bool: ...

    def power_cycle(self, off_duration: int | None = None) -> None: ...

    def close(self) -> None: ...


__all__ = [
    "Relay",
    "RelayController",
    "RelayOperationFailed",
    "HomeAssistantUnreachable",
    "HomeAssistantAuthError",
]
