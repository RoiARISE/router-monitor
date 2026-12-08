"""
ROUTER_NORMAL -> ROUTER_DOWN -> POWER_CYCLE_REQUEST
   -> POWER_CYCLE_WAIT -> VERIFYING -> ROUTER_NORMAL

電源サイクル失敗時:
  POWER_CYCLE_REQUEST -> FAILED
  FAILED -> (failed_resume_seconds 後) -> ROUTER_SUSPECT (監視再開、retry_count は維持)

設計上の注意:
- ROUTER_SUSPECT は FAILED からの復帰時にのみ経由する。
  通常の障害検知では ROUTER_NORMAL -> ROUTER_DOWN に直接遷移する。
- DOWN 状態で自然回復（router_ok=True, external_ok=True）を検知した場合は
  電源サイクルを行わず ROUTER_NORMAL へ直接戻る。
- VERIFYING 中に fail_threshold 回連続失敗、または verify_timeout_seconds を
  超過した場合は ROUTER_DOWN へ戻る。
- POWER_CYCLE_REQUEST で perform_power_cycle() が呼ばれないまま cooldown_seconds
  が経過した場合は FAILED へ遷移するタイムアウト安全弁を持つ。
- FAILED 通知は障害セッション中の最初の遷移時のみ送信し、重複を抑制する。
  _failed_notified フラグは _enter_normal() でリセットされる。
- retry_count は ROUTER_NORMAL に戻ったとき（または session_reset_seconds 経過時）に
  リセットされる（障害セッションの境界）。
"""

from __future__ import annotations

import inspect
import math
import time
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from router_monitor.logging_utils import noop_event_logger
from router_monitor.relay import Relay
from router_monitor.state_machines.presenter import (
    classify_relay_failure_reason,
    format_relay_stuck_off_detected,
    format_relay_stuck_off_recovered,
    format_router_failed,
    format_router_recovered,
)
from router_monitor.state_machines.upstream_sm import effective_upstream_reboot_after
from router_monitor.types import EventLogger, HostLinkFn, NotifyFn, TimeFn

if TYPE_CHECKING:
    from router_monitor.config import Config

_UNSET = object()


class RouterState(str, Enum):
    NORMAL = "ROUTER_NORMAL"
    SUSPECT = "ROUTER_SUSPECT"
    DOWN = "ROUTER_DOWN"
    POWER_CYCLE_REQUEST = "POWER_CYCLE_REQUEST"
    POWER_CYCLE_WAIT = "POWER_CYCLE_WAIT"
    VERIFYING = "VERIFYING"
    FAILED = "FAILED"


@dataclass(frozen=True)
class PowerCycleCommand:
    """ステートマシンが決定した電源サイクル実行コマンド（純粋データ表現）。"""

    off_duration_seconds: int
    reason: str
    attempt: int


class RouterStateMachine:
    def __init__(
        self,
        fail_threshold: int = 6,
        cooldown_seconds: int = 90,
        reboot_lock_seconds: int = 300,
        max_retry: int = 3,
        verify_success_required: int = 3,
        failed_resume_seconds: int = 300,
        off_duration_seconds: int = 30,
        upstream_reboot_after_seconds: int = 0,
        upstream_reboot_after_seconds_limited: int = 0,
        session_reset_seconds: int = 1800,
        interval_seconds: int = 30,
        verify_timeout_seconds: Optional[float] = None,
        host_link_ok: Optional[HostLinkFn] = None,
        connectivity: Optional[Callable[[], Optional[str]]] = None,
        relay: Optional[Relay] = None,
        logger: Optional[EventLogger] = None,
        notifier: Optional[NotifyFn] = None,
        clock: TimeFn = time.monotonic,
    ) -> None:
        self.fail_threshold = fail_threshold
        self.cooldown_seconds = cooldown_seconds
        self.reboot_lock_seconds = reboot_lock_seconds
        self.max_retry = max_retry
        self.verify_success_required = verify_success_required
        self.failed_resume_seconds = failed_resume_seconds
        self.off_duration_seconds = off_duration_seconds
        self.upstream_reboot_after_seconds = upstream_reboot_after_seconds
        self.upstream_reboot_after_seconds_limited = upstream_reboot_after_seconds_limited
        self.session_reset_seconds = session_reset_seconds
        self.interval_seconds = max(1, int(interval_seconds))
        if verify_timeout_seconds is None:
            self.verify_timeout_seconds: float = float(
                max(300, self.verify_success_required * self.interval_seconds * 4)
            )
        else:
            self.verify_timeout_seconds = float(verify_timeout_seconds)
        self.host_link_ok: HostLinkFn = host_link_ok or (lambda: True)
        self.connectivity: Callable[[], Optional[str]] = connectivity or (lambda: None)

        self.relay: Optional[Relay] = relay
        self.log: EventLogger = logger or noop_event_logger
        self.notify: NotifyFn = notifier or (lambda msg: None)
        self.clock: TimeFn = clock

        self.state = RouterState.NORMAL
        self.fail_count = 0
        self.verify_success_count = 0
        self.verify_fail_count = 0
        self.retry_count = 0
        self.relay_fail_count = 0
        self.last_reboot_time: Optional[float] = None
        self._cooldown_until: Optional[float] = None
        self._verifying_since: Optional[float] = None
        self._failed_since: Optional[float] = None
        # POWER_CYCLE_REQUEST タイムアウト検知用
        self._power_cycle_request_since: Optional[float] = None
        # FAILED 通知の重複抑制フラグ（障害セッション中 1 回のみ通知）
        self._failed_notified: bool = False
        # 実際に障害セッションを観測した場合のみ復旧通知を送るためのフラグ（再起動後の偽復旧通知を防止）
        self._notify_recovery_pending: bool = False
        # 外部不通の継続時間追跡用 (monotonic timestamp)
        self._external_down_since: Optional[float] = None
        # 1回の継続外部不通につき upstream_prolonged 再起動を最大1回に制限するフラグ
        self._upstream_reboot_attempted: bool = False
        # DOWN 状態での矛盾応答 (router_ok=False, external_ok=True) 連続回数
        self._down_contradictory_count: int = 0
        # 直近の power_cycle で ON 復旧失敗した直後か（シャットダウン時の二重全リトライ回避用）
        self.last_power_cycle_on_recovery_failed: bool = False
        # 電源サイクル実行中フラグ（SIGKILL/停電時の起動判定用）
        self.power_cycle_in_flight: bool = False
        # ON 確認失敗 (relay_stuck_off) により未計上のまま完了待ちとなっている電源サイクル理由
        self._unaccounted_power_cycle_reason: Optional[str] = None
        # 直近の stuck_off 復旧時に計上された再起動理由（main.py での reboots ログ記録用）
        self.last_recovered_reboot_reason: Optional[str] = None
        # 再起動の理由 ("router_unresponsive" または "upstream_prolonged")
        self.reboot_reason: str = "router_unresponsive"
        # 障害セッション開始時刻
        self._session_start_time: Optional[float] = None
        # 1 回の tick 内での connectivity() 重複呼び出しを避けるためのキャッシュ
        self._tick_connectivity: Any = _UNSET
        # OFF 後の ON 復旧失敗や起動時 ensure_on 失敗により、電源 OFF 放置の可能性がある状態
        self.relay_stuck_off: bool = False

        # 状態ごとの明示的ハンドラディスパッチテーブル
        self._handlers: Dict[RouterState, Callable[[bool, bool], None]] = {
            RouterState.NORMAL: self._handle_normal,
            RouterState.SUSPECT: self._handle_suspect,
            RouterState.DOWN: self._handle_down,
            RouterState.POWER_CYCLE_REQUEST: self._handle_power_cycle_request,
            RouterState.POWER_CYCLE_WAIT: self._handle_power_cycle_wait,
            RouterState.VERIFYING: self._handle_verifying,
            RouterState.FAILED: self._handle_failed,
        }

    @classmethod
    def from_config(
        cls,
        cfg: Config,
        *,
        relay: Optional[Relay] = None,
        host_link_ok: Optional[HostLinkFn] = None,
        connectivity: Optional[Callable[[], Optional[str]]] = None,
        logger: Optional[EventLogger] = None,
        notifier: Optional[NotifyFn] = None,
        clock: TimeFn = time.monotonic,
        verify_timeout_seconds: Optional[float] = None,
    ) -> RouterStateMachine:
        """設定オブジェクトから RouterStateMachine を構築するファクトリ。"""
        effective_verify_timeout = (
            verify_timeout_seconds
            if verify_timeout_seconds is not None
            else float(
                max(
                    300,
                    cfg.thresholds.verify_success_required * cfg.interval_seconds * 4,
                )
            )
        )
        return cls(
            fail_threshold=cfg.thresholds.fail_threshold,
            cooldown_seconds=cfg.thresholds.cooldown_seconds,
            reboot_lock_seconds=cfg.thresholds.reboot_lock_seconds,
            max_retry=cfg.thresholds.max_retry,
            verify_success_required=cfg.thresholds.verify_success_required,
            failed_resume_seconds=cfg.thresholds.failed_resume_seconds,
            off_duration_seconds=cfg.power_cycle.off_duration_seconds,
            upstream_reboot_after_seconds=cfg.thresholds.upstream_reboot_after_seconds,
            upstream_reboot_after_seconds_limited=cfg.thresholds.upstream_reboot_after_seconds_limited,
            session_reset_seconds=cfg.thresholds.session_reset_seconds,
            interval_seconds=cfg.interval_seconds,
            verify_timeout_seconds=effective_verify_timeout,
            host_link_ok=host_link_ok,
            connectivity=connectivity,
            relay=relay,
            logger=logger,
            notifier=notifier,
            clock=clock,
        )

    def _send_notify(self, message: str, *, urgent: bool = False) -> None:
        """notifier が urgent 引数を受け付ける場合は渡し、1 引数モックへも安全に送る。"""
        if not urgent:
            self.notify(message)
            return
        try:
            params = inspect.signature(self.notify).parameters
            accepts_urgent = "urgent" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            try:
                self.notify(message, urgent=True)
            except TypeError:
                self.notify(message)
            return

        if accepts_urgent:
            self.notify(message, urgent=True)
        else:
            self.notify(message)

    def _get_connectivity(self) -> Optional[str]:
        if self._tick_connectivity is _UNSET:
            self._tick_connectivity = self.connectivity()
        return self._tick_connectivity

    def _effective_upstream_wait(self) -> float:
        """NM が「？」(limited) のときは短縮待ち時間を、それ以外は通常待ち時間を返す。"""
        conn = self._get_connectivity()
        return float(
            effective_upstream_reboot_after(
                self.upstream_reboot_after_seconds,
                self.upstream_reboot_after_seconds_limited,
                conn == "limited",
            )
        )

    # -- public API -----------------------------------------------------

    def restore_last_reboot_elapsed(self, elapsed_seconds: float) -> None:
        """プロセス再起動前に実行された直近再起動からの経過秒数を反映し、
        reboot_lock_seconds をプロセス再起動跨ぎで維持する。"""
        if not math.isfinite(elapsed_seconds) or elapsed_seconds < 0:
            return
        self.last_reboot_time = self.clock() - float(elapsed_seconds)

    def export_persisted_state(self, now_epoch: Optional[float] = None) -> Dict[str, Any]:
        """クラッシュ・再起動跨ぎで引き継ぐべき重要状態を JSON シリアライズ可能な辞書へ出力する。"""
        epoch = time.time() if now_epoch is None else float(now_epoch)
        mono_now = self.clock()

        last_reboot_epoch: Optional[float] = None
        if self.last_reboot_time is not None:
            elapsed = max(0.0, mono_now - self.last_reboot_time)
            last_reboot_epoch = epoch - elapsed

        session_start_epoch: Optional[float] = None
        if self._session_start_time is not None:
            elapsed = max(0.0, mono_now - self._session_start_time)
            session_start_epoch = epoch - elapsed

        return {
            "version": 1,
            "saved_at_epoch": epoch,
            "state": self.state.value,
            "retry_count": int(self.retry_count),
            "relay_fail_count": int(self.relay_fail_count),
            "relay_stuck_off": bool(self.relay_stuck_off),
            "power_cycle_in_flight": bool(self.power_cycle_in_flight),
            "unaccounted_power_cycle_reason": self._unaccounted_power_cycle_reason,
            "last_reboot_epoch": last_reboot_epoch,
            "session_start_epoch": session_start_epoch,
        }

    def restore_persisted_state(
        self,
        data: Dict[str, Any],
        now_epoch: Optional[float] = None,
    ) -> bool:
        """永続化された状態辞書から安全に復元できる項目を反映する。

        NTP 逆行による未来時刻や破損値が含まれていても安全に無視・クランプする。
        少なくとも 1 つ以上の有効フィールドを復元できた場合に True を返す。
        """
        if not isinstance(data, dict):
            return False

        epoch = time.time() if now_epoch is None else float(now_epoch)
        if not math.isfinite(epoch):
            return False

        def _as_nonneg_int(val: Any) -> Optional[int]:
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
            return None

        def _elapsed_from_epoch(raw: Any) -> Optional[float]:
            if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                return None
            val = float(raw)
            if not math.isfinite(val):
                return None
            elapsed = epoch - val
            if elapsed < 0.0:
                return None
            return elapsed

        restored = False

        # 1. last_reboot_time (reboot_lock_seconds 内の場合のみ復元)
        reboot_elapsed = _elapsed_from_epoch(data.get("last_reboot_epoch"))
        if reboot_elapsed is not None:
            if self.reboot_lock_seconds > 0 and reboot_elapsed < self.reboot_lock_seconds:
                self.restore_last_reboot_elapsed(reboot_elapsed)
                restored = True

        # 2. _session_start_time (session_reset_seconds を超過していればセッション期限切れ扱い)
        session_expired = False
        session_elapsed = _elapsed_from_epoch(data.get("session_start_epoch"))
        if session_elapsed is not None:
            if self.session_reset_seconds > 0 and session_elapsed >= self.session_reset_seconds:
                session_expired = True
            else:
                self._session_start_time = self.clock() - session_elapsed
                restored = True

        # 3. retry_count / relay_fail_count
        if not session_expired:
            retry_val = _as_nonneg_int(data.get("retry_count"))
            if retry_val is not None:
                self.retry_count = retry_val
                restored = True
            relay_fail_val = _as_nonneg_int(data.get("relay_fail_count"))
            if relay_fail_val is not None:
                self.relay_fail_count = relay_fail_val
                restored = True

        # 4. relay_stuck_off / power_cycle_in_flight / unaccounted_power_cycle_reason (電源 OFF 放置フラグは最優先で復元)
        raw_stuck_off = data.get("relay_stuck_off")
        if isinstance(raw_stuck_off, bool):
            self.relay_stuck_off = raw_stuck_off
            restored = True
        raw_in_flight = data.get("power_cycle_in_flight")
        if isinstance(raw_in_flight, bool):
            self.power_cycle_in_flight = raw_in_flight
            restored = True
        raw_unaccounted = data.get("unaccounted_power_cycle_reason")
        if isinstance(raw_unaccounted, str) and raw_unaccounted.strip():
            self._unaccounted_power_cycle_reason = raw_unaccounted.strip()
            restored = True

        # 5. 非過渡状態 (FAILED) のみ安全に復元
        raw_state = data.get("state")
        if raw_state == RouterState.FAILED.value:
            if self.relay_stuck_off or self.retry_count > 0 or self.relay_fail_count > 0:
                self.state = RouterState.FAILED
                self._failed_since = self.clock()
                self._notify_recovery_pending = True
                restored = True
            else:
                self.log(
                    "persisted_failed_state_skipped",
                    reason="no_active_failure_counters",
                    session_expired=session_expired,
                )

        return restored

    def pending_power_cycle_command(self) -> Optional[PowerCycleCommand]:
        """POWER_CYCLE_REQUEST 状態であれば実行すべき電源サイクルコマンドを返す。"""
        if self.state != RouterState.POWER_CYCLE_REQUEST:
            return None
        return PowerCycleCommand(
            off_duration_seconds=self.off_duration_seconds,
            reason=self.reboot_reason,
            attempt=self.retry_count + 1,
        )

    def tick(
        self,
        router_ok: bool,
        external_ok: bool,
        *,
        connectivity: Any = _UNSET,
        partial_upstream_ok: bool = False,
    ) -> None:
        """監視サイクルごとに 1 回呼び出され、最新の ping 結果を受け取る。

        partial_upstream_ok=True（例: IPv4 のみ不通で IPv6 は正常）のときは、
        完全な上流断とはみなさず upstream_prolonged 再起動トリガーを抑止する。
        """
        if external_ok:
            self._external_down_since = None
            self._upstream_reboot_attempted = False
        elif partial_upstream_ok:
            self._external_down_since = None
        elif self._external_down_since is None:
            self._external_down_since = self.clock()

        self._tick_connectivity = connectivity
        try:
            handler = self._handlers.get(self.state)
            if handler is None:
                raise RuntimeError(f"no handler for state {self.state}")
            handler(router_ok, external_ok)
        finally:
            self._tick_connectivity = _UNSET

    # -- state handlers ---------------------------------------------------

    def _handle_normal(self, router_ok: bool, external_ok: bool) -> None:
        # 外部のみ不通が長時間継続しているかチェック (上流/WAN 不通による再起動トリガー)
        # ISP 障害時の延々たる再起動ループを防ぐため、1回の継続外部不通につき最大1回に制限する。
        if (
            router_ok
            and not external_ok
            and self.upstream_reboot_after_seconds > 0
            and self._external_down_since is not None
            and not self._upstream_reboot_attempted
        ):
            effective_wait = self._effective_upstream_wait()
            if (
                (self.clock() - self._external_down_since) >= effective_wait
                and self.host_link_ok()
            ):
                self.reboot_reason = "upstream_prolonged"
                self.log(
                    "upstream_prolonged_outage_detected",
                    elapsed_seconds=round(self.clock() - self._external_down_since, 1),
                    effective_wait=effective_wait,
                    connectivity=self._get_connectivity(),
                )
                self._enter_down()
                return

        # fail_threshold 到達時は DOWN 確定のみ行い、実際の電源サイクル要求は
        # 次 tick の _handle_down() で発行することで 2 イベントを分離して記録する。
        if router_ok and external_ok:
            if self.retry_count > 0 or self.relay_fail_count > 0:
                self._enter_normal()
            else:
                self.fail_count = 0
                self._session_start_time = None
            return
        if not router_ok and not external_ok:
            if not self.host_link_ok():
                self.fail_count = 0
                self.log("host_link_down_skipping_router_failure")
                return
            self.fail_count += 1
            if self.fail_count >= self.fail_threshold:
                self.reboot_reason = "router_unresponsive"
                self._enter_down()
        else:
            # router_ok=True, external_ok=False -> 上流障害
            # router_ok=False, external_ok=True -> 矛盾した読み取りのため無視
            self.fail_count = 0

    def _handle_suspect(self, router_ok: bool, external_ok: bool) -> None:
        if router_ok and external_ok:
            # FAILED から SUSPECT に復帰後、正常通信が確認できたら NORMAL に戻してセッションを閉じる
            self._enter_normal()
            return
        self._handle_normal(router_ok, external_ok)

    def _handle_down(self, router_ok: bool, external_ok: bool) -> None:
        # DOWN 確定後に自然回復した場合は無駄な電源サイクルを避けて NORMAL へ戻る
        if router_ok and external_ok:
            self.log("router_recovered_from_down_without_power_cycle")
            self._enter_normal()
            return

        # 矛盾状態（ルーター ping は失敗しているが外部通信は成功している）:
        # ルーターが実トラフィックを転送できているため電源サイクルを実行せず再観測する。
        # 長期滞留を防ぐため fail_threshold 回連続したら NORMAL へ戻す。
        if not router_ok and external_ok:
            self._down_contradictory_count += 1
            self.log(
                "contradictory_ping_in_down_skipping_power_cycle",
                consecutive_count=self._down_contradictory_count,
            )
            if self._down_contradictory_count >= self.fail_threshold:
                self._cancel_down_to_normal()
            return
        self._down_contradictory_count = 0

        # ルーター自身は応答しているが外部が不通の場合（上流回線の障害）:
        # upstream_prolonged が立っていない限り再起動は行わず NORMAL へ戻る。
        if router_ok and not external_ok:
            if self.reboot_reason != "upstream_prolonged":
                self.log("router_up_but_upstream_down_cancelling_power_cycle")
                self._cancel_down_to_normal()
                return

        # 理由を問わず、ホスト側 NIC リンク自体が落ちている場合は誤再起動を防止して中止
        if not self.host_link_ok():
            if self.reboot_reason == "upstream_prolonged":
                self.log("host_link_down_cancelling_upstream_power_cycle")
            else:
                self.log("host_link_down_cancelling_power_cycle", reason=self.reboot_reason)
            self._cancel_down_to_normal()
            return

        if self.relay_stuck_off:
            self.log("power_cycle_skipped_while_relay_stuck_off")
            return

        if self.retry_limit_reached:
            self.log("retry_limit_reached_skipping_power_cycle", retry_count=self.retry_count)
            self._enter_failed(reason="リトライ上限到達")
            return
        if self._can_reboot():
            self._enter_power_cycle_request()
        else:
            assert self.last_reboot_time is not None
            remaining = self.reboot_lock_seconds - (self.clock() - self.last_reboot_time)
            self.log("reboot_skipped_due_to_lock", remaining_seconds=round(remaining, 1))
            # DOWN に留まり、次の tick でロックを再確認する

    def _handle_power_cycle_request(self, router_ok: bool, external_ok: bool) -> None:
        # 本来 tick() がこの状態で呼ばれることはなく、呼び出し元が即座に
        # perform_power_cycle() を実行する想定。万一呼ばれないまま放置された場合の
        # タイムアウト安全弁（cooldown_seconds を上限として流用）。
        if self._power_cycle_request_since is None:
            return
        elapsed = self.clock() - self._power_cycle_request_since
        if elapsed >= self.cooldown_seconds:
            self.log("power_cycle_request_timed_out", elapsed_seconds=round(elapsed, 1))
            # 電源操作自体は実行されていないため retry_count ではなく relay_fail_count を加算する
            self.relay_fail_count += 1
            self._power_cycle_request_since = None
            self._enter_failed(reason="電源サイクル要求タイムアウト")

    def _handle_power_cycle_wait(self, router_ok: bool, external_ok: bool) -> None:
        if self._cooldown_until is None or self.clock() >= self._cooldown_until:
            self.state = RouterState.VERIFYING
            self.verify_success_count = 0
            self.verify_fail_count = 0
            self._verifying_since = self.clock()
            self.log("entered_verifying")

    def _handle_verifying(self, router_ok: bool, external_ok: bool) -> None:
        if router_ok and external_ok:
            self.verify_success_count += 1
            self.verify_fail_count = 0
            if self.verify_success_count >= self.verify_success_required:
                self._verifying_since = None
                self._enter_normal()
                return
        else:
            # 起動直後の単発失敗は許容しつつ、fail_threshold 回連続失敗したら DOWN へ戻す
            self.verify_success_count = 0
            self.verify_fail_count += 1
            if self.verify_fail_count >= self.fail_threshold:
                self.log(
                    "verifying_timed_out_returning_to_down",
                    consecutive_failures=self.verify_fail_count,
                )
                self.verify_fail_count = 0
                self._verifying_since = None
                if router_ok and not external_ok:
                    # ルーター自身は応答しており外部不通のみ継続している場合は、
                    # upstream_prolonged のまま連続再起動しないよう NORMAL へ戻す。
                    self._cancel_down_to_normal()
                else:
                    self._enter_down()
                return

        # 成功/失敗のフラッピングで VERIFYING に無限滞留するのを防ぐ滞在時間上限
        if self.verify_timeout_seconds > 0:
            if self._verifying_since is None:
                self._verifying_since = self.clock()
            elapsed = self.clock() - self._verifying_since
            if elapsed >= self.verify_timeout_seconds:
                self.log(
                    "verifying_duration_exceeded_returning_to_down",
                    elapsed_seconds=round(elapsed, 1),
                    timeout_seconds=self.verify_timeout_seconds,
                )
                self.verify_success_count = 0
                self.verify_fail_count = 0
                self._verifying_since = None
                if router_ok and not external_ok:
                    self._cancel_down_to_normal()
                else:
                    self._enter_down()

    def _effective_failed_resume_seconds(self) -> float:
        """リレー操作失敗が続いた場合は failed_resume_seconds を指数バックオフする（上限 3600 秒）。"""
        base = float(self.failed_resume_seconds)
        if self.relay_fail_count <= 1 or base <= 0:
            return base
        factor = min(2 ** (self.relay_fail_count - 1), 16)
        return min(base * factor, max(base, 3600.0))

    def _handle_failed(self, router_ok: bool, external_ok: bool) -> None:
        if router_ok and external_ok:
            self._enter_normal()
            return
        if self.relay_stuck_off:
            return
        required_wait = self._effective_failed_resume_seconds()
        if self._failed_since is None or (self.clock() - self._failed_since >= required_wait):
            # session_reset_seconds 経過している場合は retry_count をリセットして再試行を可能にする
            if (
                self.session_reset_seconds > 0
                and self._session_start_time is not None
                and (self.clock() - self._session_start_time) >= self.session_reset_seconds
            ):
                self.log(
                    "session_reset_after_sustained_outage",
                    elapsed_seconds=round(self.clock() - self._session_start_time, 1),
                    previous_retries=self.retry_count,
                )
                self.retry_count = 0
                self._session_start_time = self.clock()
                self._failed_notified = False

            self._external_down_since = None
            self.state = RouterState.SUSPECT
            self.fail_count = 0
            self.log("resumed_monitoring_from_failed", retry_count=self.retry_count)

    # -- transitions -------------------------------------------------------

    def _enter_down(self) -> None:
        if self._session_start_time is None:
            self._session_start_time = self.clock()
        self._verifying_since = None
        self._down_contradictory_count = 0
        self.state = RouterState.DOWN
        self.log("router_down_confirmed", fail_count=self.fail_count, reason=self.reboot_reason)

    def _can_reboot(self) -> bool:
        if self.last_reboot_time is None:
            return True
        return (self.clock() - self.last_reboot_time) >= self.reboot_lock_seconds

    def _enter_power_cycle_request(self) -> None:
        self.state = RouterState.POWER_CYCLE_REQUEST
        self._power_cycle_request_since = self.clock()
        self.log("power_cycle_request_started", attempt=self.retry_count + 1)

    def execute_power_cycle(
        self,
        command: Optional[PowerCycleCommand] = None,
        *,
        stop_event: Any = None,
    ) -> bool:
        """
        POWER_CYCLE_REQUEST 状態の保留コマンドを実行する。
        サイクル成功時は POWER_CYCLE_WAIT へ移行し True を、
        リレー操作失敗時は FAILED へ移行し False を返す。
        """
        resolved_cmd = command if command is not None else self.pending_power_cycle_command()
        if self.state != RouterState.POWER_CYCLE_REQUEST or resolved_cmd is None:
            raise RuntimeError("perform_power_cycle called outside POWER_CYCLE_REQUEST")

        self._power_cycle_request_since = None
        self.last_power_cycle_on_recovery_failed = False

        if self.relay_stuck_off:
            self.log("power_cycle_blocked_while_relay_stuck_off")
            self._enter_failed(suppress_notify=True)
            return False

        if self.relay is None:
            raise RuntimeError("relay is not configured")

        self.power_cycle_in_flight = True
        try:
            power_cycle_fn: Any = self.relay.power_cycle
            try:
                import inspect as _inspect

                accepts_stop = "stop_event" in _inspect.signature(power_cycle_fn).parameters
            except (TypeError, ValueError):
                accepts_stop = False
            if stop_event is not None and accepts_stop:
                power_cycle_fn(
                    off_duration=resolved_cmd.off_duration_seconds,
                    stop_event=stop_event,
                )
            else:
                power_cycle_fn(off_duration=resolved_cmd.off_duration_seconds)
        except Exception as exc:
            self.power_cycle_in_flight = False
            self.log("power_cycle_request_failed", error=str(exc))
            self.relay_fail_count += 1
            if getattr(exc, "on_recovery_failed", False):
                self.relay_stuck_off = True
                self.last_power_cycle_on_recovery_failed = True
                # 物理 OFF が送出された後の ON 確認失敗であるため、後続の復旧完了時に再起動回数・履歴へ計上する
                self._unaccounted_power_cycle_reason = resolved_cmd.reason
                self.log("relay_stuck_off_detected", error=str(exc))
                self._send_notify(format_relay_stuck_off_detected(), urgent=True)
                self._enter_failed(suppress_notify=True)
            else:
                # リレー操作の失敗ではルーター再起動枠 (retry_count) を消費しない
                self._enter_failed(reason=classify_relay_failure_reason(exc))
            return False

        self.power_cycle_in_flight = False
        self._unaccounted_power_cycle_reason = None
        self.retry_count += 1
        self.relay_fail_count = 0
        self.last_reboot_time = self.clock()
        self._cooldown_until = self.clock() + self.cooldown_seconds
        self._external_down_since = None
        if resolved_cmd.reason == "upstream_prolonged":
            self._upstream_reboot_attempted = True
        self._notify_recovery_pending = True
        self.state = RouterState.POWER_CYCLE_WAIT
        self.log(
            "power_cycle_request_succeeded",
            attempt=self.retry_count,
            cooldown_seconds=self.cooldown_seconds,
        )
        return True

    def perform_power_cycle(self) -> bool:
        """後方互換ラッパ: 現在の POWER_CYCLE_REQUEST コマンドを実行する。"""
        return self.execute_power_cycle()

    def _account_recovered_power_cycle(self) -> Optional[str]:
        """ON 確認失敗で未計上だった物理電源サイクルを retry_count / upstream 制限へ反映し、理由を返す。"""
        reason = self._unaccounted_power_cycle_reason
        if reason is None:
            return None
        self._unaccounted_power_cycle_reason = None
        self.retry_count += 1
        self.relay_fail_count = 0
        if reason == "upstream_prolonged":
            self._upstream_reboot_attempted = True
        self._notify_recovery_pending = True
        return reason

    def clear_stuck_off_by_router_ping(self) -> Optional[str]:
        """ルーターへの Ping 応答により通電が確認された際に relay_stuck_off を安全に解除する。
        未計上の電源サイクルがあれば計上し、その理由文字列を返す。"""
        self._stuck_off_recovery_fails = 0
        self.relay_stuck_off = False
        self.power_cycle_in_flight = False
        self.last_power_cycle_on_recovery_failed = False
        recovered_reason = self._account_recovered_power_cycle()
        self.last_recovered_reboot_reason = recovered_reason
        if recovered_reason is not None:
            self.last_reboot_time = self.clock()
        return recovered_reason

    def try_recover_stuck_off(self, *, max_retries: Optional[int] = None) -> bool:
        """
        relay_stuck_off が真のあいだ、通常の FAILED 待機を待たず最優先で
        relay.ensure_on() を試行する。
        ON 復旧に成功した場合は True を返し、失敗または対象外の場合は False を返す。
        """
        self.last_recovered_reboot_reason = None
        if not self.relay_stuck_off:
            return False
        if self.relay is None:
            self.log("relay_stuck_off_recovery_failed", error="relay is not configured")
            return False

        try:
            ensure_on_fn: Any = self.relay.ensure_on
            if max_retries is not None:
                try:
                    import inspect as _inspect

                    accepts_max = "max_retries" in _inspect.signature(ensure_on_fn).parameters
                except (TypeError, ValueError):
                    accepts_max = False
                if accepts_max:
                    ensure_on_fn(max_retries=max_retries)
                else:
                    ensure_on_fn()
            else:
                ensure_on_fn()
        except Exception as exc:
            self._stuck_off_recovery_fails = getattr(self, "_stuck_off_recovery_fails", 0) + 1
            self.log(
                "relay_stuck_off_recovery_failed",
                error=str(exc),
                consecutive_failures=self._stuck_off_recovery_fails,
            )
            if self._stuck_off_recovery_fails % 10 == 0:
                self._send_notify(format_relay_stuck_off_detected(), urgent=True)
            return False

        self._stuck_off_recovery_fails = 0
        self.relay_stuck_off = False
        self.power_cycle_in_flight = False
        self.last_power_cycle_on_recovery_failed = False
        self.last_recovered_reboot_reason = self._account_recovered_power_cycle()
        self.log("relay_stuck_off_recovered")
        self._send_notify(format_relay_stuck_off_recovered())
        now_mono = self.clock()
        self.last_reboot_time = now_mono
        if self.state in (RouterState.FAILED, RouterState.DOWN, RouterState.SUSPECT):
            # プラグ ON 復旧直後に DOWN/SUSPECT のまま同サイクルで再び電源 OFF しないよう
            # ルーター起動待ち (POWER_CYCLE_WAIT) へ遷移させる。
            self._cooldown_until = now_mono + self.cooldown_seconds
            self._external_down_since = None
            self.fail_count = 0
            self.state = RouterState.POWER_CYCLE_WAIT
        return True

    def _enter_failed(
        self,
        *,
        suppress_notify: bool = False,
        reason: Optional[str] = None,
    ) -> None:
        self.state = RouterState.FAILED
        self._failed_since = self.clock()
        self._verifying_since = None
        self._notify_recovery_pending = True
        self.log("entered_failed", retry_count=self.retry_count)
        if not suppress_notify and not self._failed_notified:
            self._send_notify(
                format_router_failed(reason, self.retry_count, self.failed_resume_seconds),
                urgent=True,
            )
            self._failed_notified = True

    def _cancel_down_to_normal(self) -> None:
        """上流障害への切り替わり等で DOWN から電源サイクルを中止し NORMAL へ戻る。
        外部回線はまだ不通のため、復旧通知は出さずセッション状態と _external_down_since を保持する。"""
        self.state = RouterState.NORMAL
        self.fail_count = 0
        self.verify_success_count = 0
        self.verify_fail_count = 0
        self._verifying_since = None
        self._down_contradictory_count = 0
        self.reboot_reason = "router_unresponsive"

    def _enter_normal(self) -> None:
        retries = self.retry_count
        relay_fails = self.relay_fail_count
        was_failing = retries > 0 or relay_fails > 0
        should_notify = self._notify_recovery_pending

        self.state = RouterState.NORMAL
        self.fail_count = 0
        self.verify_success_count = 0
        self.verify_fail_count = 0
        self._verifying_since = None
        self._down_contradictory_count = 0
        self._failed_notified = False
        self._notify_recovery_pending = False
        self.reboot_reason = "router_unresponsive"
        self._external_down_since = None
        self._upstream_reboot_attempted = False
        self._session_start_time = None
        self.relay_fail_count = 0
        self.retry_count = 0
        self.relay_stuck_off = False
        self.power_cycle_in_flight = False
        self._unaccounted_power_cycle_reason = None
        self.last_power_cycle_on_recovery_failed = False

        if was_failing:
            self.log(
                "failure_session_closed",
                total_retries=retries,
                relay_fail_count=relay_fails,
            )
            if should_notify:
                self._send_notify(format_router_recovered(retries))

    # -- convenience ---------------------------------------------------

    @property
    def awaiting_power_cycle(self) -> bool:
        return self.state == RouterState.POWER_CYCLE_REQUEST

    @property
    def retry_limit_reached(self) -> bool:
        return self.retry_count >= self.max_retry
