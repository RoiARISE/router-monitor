"""
Home Assistant の REST API を経由したリレー制御。

実際のハードウェア（BLE 接続の SwitchBot プラグミニ等）は
Home Assistant が管理している。このモジュールは HA に HTTP で
話しかけるだけで Bluetooth を直接操作しない。
これにより、監視プログラム本体が BLE スタックと疎結合に保たれる。

失敗モードは意図的に 3種類に区別している：
  - HomeAssistantUnreachable : HA 自体が応答しなかった（ネットワーク断 / HA 停止）。
  - HomeAssistantAuthError   : HA は応答したがトークンを拒否した（401 / 403）。
  - RelayOperationFailed     : HA への到達・認証は成功したが、リトライ後も
                               スイッチ操作が期待する状態にならなかった。

呼び出し元（RouterStateMachine.perform_power_cycle()）はこれらの例外を捕捉して
FAILED 状態へ遷移させる（OFF 後の ON 復旧失敗を示す on_recovery_failed=True が
付与されている場合は電源 OFF 放置とみなし、緊急通知および最優先の ensure_on()
再試行を行う）。ログ上でも 3種類の例外を区別することで原因調査を容易にしている。
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Optional, cast

import requests

from router_monitor.logging_utils import noop_event_logger

if TYPE_CHECKING:
    from router_monitor.config import Config


class HomeAssistantUnreachable(Exception):
    """HA 自体に到達できなかった場合の例外。"""

    on_recovery_failed: bool = False


class HomeAssistantAuthError(Exception):
    """HA に到達できたが認証に失敗した場合の例外。"""

    service_called: bool = False
    on_recovery_failed: bool = False


class RelayOperationFailed(Exception):
    """スイッチ操作が期待する状態にならなかった場合の例外。"""

    def __init__(
        self,
        message: str,
        *,
        last_state: str | None = None,
        service_called: bool = False,
        on_recovery_failed: bool = False,
    ) -> None:
        super().__init__(message)
        self.last_state: str | None = last_state
        self.service_called: bool = service_called
        self.on_recovery_failed: bool = on_recovery_failed


class RelayController:
    def __init__(
        self,
        base_url: str,
        token: str,
        entity_id: str,
        timeout_seconds: int = 10,
        retries: int = 3,
        retry_interval_seconds: int = 5,
        logger: Callable[..., None] | None = None,
        session: requests.Session | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        off_duration_seconds: int = 30,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.entity_id = entity_id
        self.timeout = timeout_seconds
        self.retries = retries
        self.retry_interval = retry_interval_seconds
        self.default_off_duration = off_duration_seconds
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        # logger が渡されない場合は共通のノーオプロガーを使用
        self.log: Callable[..., None] = logger or noop_event_logger
        self._sleep: Callable[[float], None] = sleep_fn or time.sleep
        self._session: requests.Session = session if session is not None else requests.Session()
        self._owns_session: bool = session is None

    @classmethod
    def from_config(
        cls,
        cfg: Config,
        *,
        logger: Callable[..., None] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        session: requests.Session | None = None,
        timeout: int | None = None,
    ) -> RelayController:
        """設定オブジェクトから RelayController を構築するファクトリ。"""
        ha = cfg.home_assistant
        effective_timeout = (
            timeout
            if timeout is not None
            else getattr(ha, "request_timeout_seconds", getattr(ha, "timeout_seconds", 10))
        )
        power_cycle_cfg = getattr(cfg, "power_cycle", None)
        default_off = getattr(power_cycle_cfg, "off_duration_seconds", 30)
        return cls(
            base_url=ha.base_url,
            token=ha.token,
            entity_id=ha.entity_id,
            timeout_seconds=effective_timeout,
            retries=ha.retries,
            retry_interval_seconds=ha.retry_interval_seconds,
            logger=logger,
            session=session,
            sleep_fn=sleep_fn,
            off_duration_seconds=default_off,
        )

    def close(self) -> None:
        """内部生成した requests.Session をクローズする（外部注入時は閉じない）。"""
        if self._owns_session:
            self._session.close()

    def _request_timeout(self) -> tuple[float, float]:
        """(connect_timeout, read_timeout) のタプルを返す。"""
        return (min(5, self.timeout), self.timeout)

    # -- 疎通・認証チェック -----------------------------------------------

    def check_connectivity(self) -> None:
        """
        認証済みの API パスが使用可能かどうかを確認する。
        問題がなければ正常終了し、失敗時は以下の例外を送出する：
          - HomeAssistantUnreachable
          - HomeAssistantAuthError

        /api/ ではなく実際の操作で使う states/{entity_id} エンドポイントを
        叩くことで、トークン期限切れやエンティティ名変更を
        実際の電源サイクル試行前に検知できる。
        """
        url = f"{self.base_url}/api/states/{self.entity_id}"
        try:
            resp = self._session.get(
                url,
                headers=self.headers,
                timeout=self._request_timeout(),
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise HomeAssistantUnreachable(str(exc)) from exc

        if resp.status_code in (401, 403):
            raise HomeAssistantAuthError(f"HA rejected token: HTTP {resp.status_code}")
        if resp.status_code == 404:
            raise HomeAssistantUnreachable(
                f"entity {self.entity_id} not found (HTTP 404) - check entity_id in config"
            )
        if not resp.ok or (300 <= resp.status_code < 400):
            raise HomeAssistantUnreachable(f"unexpected HTTP {resp.status_code} from HA")

    # -- 低レベルの状態取得・サービス呼び出し --------------------------------

    def get_state(self) -> str:
        """エンティティの現在状態（"on", "off", "unavailable" 等）を返す。"""
        url = f"{self.base_url}/api/states/{self.entity_id}"
        resp = self._session.get(
            url,
            headers=self.headers,
            timeout=self._request_timeout(),
            allow_redirects=False,
        )
        if resp.status_code in (401, 403):
            raise HomeAssistantAuthError(f"HA rejected token: HTTP {resp.status_code}")
        if 300 <= resp.status_code < 400:
            raise requests.HTTPError(
                f"unexpected HTTP {resp.status_code} from HA", response=resp
            )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("state"), str):
            raise ValueError(f"unexpected HA state payload: {type(data).__name__}")
        return data["state"]

    def _call_service(self, service: str) -> None:
        """HA の switch サービス（turn_on / turn_off）を呼び出す。"""
        url = f"{self.base_url}/api/services/switch/{service}"
        resp = self._session.post(
            url,
            headers=self.headers,
            json={"entity_id": self.entity_id},
            timeout=self._request_timeout(),
            allow_redirects=False,
        )
        if resp.status_code in (401, 403):
            raise HomeAssistantAuthError(f"HA rejected token: HTTP {resp.status_code}")
        if 300 <= resp.status_code < 400:
            raise requests.HTTPError(
                f"unexpected HTTP {resp.status_code} from HA", response=resp
            )
        resp.raise_for_status()

    # -- リトライ付き高レベル操作 -------------------------------------------

    def _set_state(
        self,
        target: str,
        sleep_fn: Callable[[float], None] | None = None,
        stop_event: Optional[threading.Event] = None,
        max_retries: Optional[int] = None,
    ) -> None:
        """
        target（"on" または "off"）になるまでリトライする。
        リトライ上限に達しても状態が一致しない場合は RelayOperationFailed を送出する。

        sleep_fn を差し替えることでテスト時に実際の待機をスキップできる。
        target == "off" の場合、stop_event がセットされていれば新規の OFF 試行や待機を即中断する。
        """
        effective_sleep = self._sleep if sleep_fn is None else sleep_fn
        service = "turn_on" if target == "on" else "turn_off"
        total_attempts = self.retries if max_retries is None else max(1, int(max_retries))
        interruptible = target == "off" and stop_event is not None

        def _wait(seconds: float) -> bool:
            if seconds <= 0:
                return False
            if interruptible and stop_event is not None and sleep_fn is None:
                return stop_event.wait(timeout=seconds)
            effective_sleep(seconds)
            return bool(interruptible and stop_event is not None and stop_event.is_set())

        last_error: Exception | None = None
        service_called = False
        last_state: str | None = None
        for attempt in range(1, total_attempts + 1):
            if interruptible and stop_event is not None and stop_event.is_set():
                raise RelayOperationFailed(
                    f"aborted setting {self.entity_id} to '{target}' due to stop signal",
                    last_state=last_state,
                    service_called=service_called,
                )
            last_state = None
            try:
                try:
                    self._call_service(service)
                except HomeAssistantAuthError as exc:
                    exc.service_called = service_called
                    raise
                except Exception:
                    service_called = True
                    raise
                service_called = True
                if _wait(2):
                    raise RelayOperationFailed(
                        f"aborted setting {self.entity_id} to '{target}' due to stop signal",
                        last_state=last_state,
                        service_called=service_called,
                    )
                try:
                    state = self.get_state()
                except HomeAssistantAuthError as exc:
                    exc.service_called = True
                    raise
                last_state = state
                if state == target:
                    self.log(
                        "relay_set_state_succeeded",
                        target=target,
                        attempt=attempt,
                    )
                    return
                last_error = RuntimeError(f"state is '{state}', expected '{target}'")
            except (requests.RequestException, KeyError, ValueError) as exc:
                last_error = exc

            self.log(
                "relay_set_state_attempt_failed",
                target=target,
                attempt=attempt,
                error=str(last_error),
            )
            if attempt < total_attempts:
                if _wait(self.retry_interval):
                    raise RelayOperationFailed(
                        f"aborted setting {self.entity_id} to '{target}' due to stop signal",
                        last_state=last_state,
                        service_called=service_called,
                    )

        raise RelayOperationFailed(
            f"failed to set {self.entity_id} to '{target}' after {total_attempts} attempts: {last_error}",
            last_state=last_state,
            service_called=service_called,
        )

    def turn_on(self, sleep_fn: Callable[[float], None] | None = None) -> None:
        """プラグを ON にして反映を確認する。"""
        self._set_state("on", sleep_fn=sleep_fn)

    def turn_off(self, sleep_fn: Callable[[float], None] | None = None) -> None:
        """プラグを OFF にして反映を確認する。"""
        self._set_state("off", sleep_fn=sleep_fn)

    def ensure_on(
        self,
        sleep_fn: Callable[[float], None] | None = None,
        *,
        max_retries: Optional[int] = None,
    ) -> bool:
        """プラグが ON 以外（off / unavailable / unknown 等）の場合に ON への復元を試行する（安全弁）。
        ON 状態を確認できた場合は True を返し、失敗時は例外を送出する。"""
        try:
            state = self.get_state()
            if state != "on":
                self.log("relay_unexpected_off_detected_recovering", state=state)
                self._set_state("on", sleep_fn=sleep_fn, max_retries=max_retries)
            return True
        except Exception as exc:
            self.log("relay_ensure_on_failed", error=str(exc))
            raise

    def power_cycle(
        self,
        off_duration: int | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        """
        プラグを OFF → 待機 → ON する電源サイクルを実行する。

        OFF を試みた後は、いかなる例外が発生した場合でもルーターが通電断のまま
        放置されるのを防ぐため、finally 節で必ず ON への復旧を試行する。
        ON 復旧にも失敗した場合は送出する例外へ on_recovery_failed=True を付与する。
        """
        effective_sleep = self._sleep if sleep_fn is None else sleep_fn
        effective_off = self.default_off_duration if off_duration is None else off_duration

        self.check_connectivity()
        off_succeeded = False
        needs_on_recovery = False
        orig_exc: BaseException | None = None
        try:
            try:
                self._set_state("off", sleep_fn=effective_sleep, stop_event=stop_event)
            except HomeAssistantAuthError as exc:
                orig_exc = exc
                if getattr(exc, "service_called", False):
                    needs_on_recovery = True
                raise
            except RelayOperationFailed as exc:
                orig_exc = exc
                if exc.service_called and exc.last_state != "on":
                    needs_on_recovery = True
                raise
            except BaseException as exc:
                orig_exc = exc
                needs_on_recovery = True
                raise
            off_succeeded = True
            needs_on_recovery = True
            if stop_event is not None and sleep_fn is None:
                stop_event.wait(timeout=effective_off)
            else:
                effective_sleep(effective_off)
        finally:
            if needs_on_recovery:
                try:
                    self._set_state("on", sleep_fn=effective_sleep)
                except Exception as on_exc:
                    self.log("relay_power_cycle_on_recovery_failed", error=str(on_exc))
                    if isinstance(
                        on_exc,
                        (RelayOperationFailed, HomeAssistantAuthError, HomeAssistantUnreachable),
                    ):
                        on_exc.on_recovery_failed = True
                    else:
                        cast(Any, on_exc).on_recovery_failed = True
                    if orig_exc is not None:
                        if isinstance(
                            orig_exc,
                            (RelayOperationFailed, HomeAssistantAuthError, HomeAssistantUnreachable),
                        ):
                            orig_exc.on_recovery_failed = True
                        else:
                            try:
                                cast(Any, orig_exc).on_recovery_failed = True
                            except Exception:
                                pass
                    if off_succeeded:
                        raise
