"""
1つのメッセージを有効な全通知チャンネルにファンアウトする。

- あるチャンネルで失敗しても他のチャンネルへの通知は継続する。
- 各通知クラス（Discord / Misskey）が自身の通信エラーを内部でログ記録し False を返すが、
  万一チャンネルから予期せぬ例外が送出された場合もここで捕捉してログ記録・保留キュー登録し、
  後続チャンネルへの通知を継続する。
- 夜間抑制時間帯（quiet_hours）の通常通知は破棄せず保留キューへ積み、明け後に元発生時刻
  （`[発生 HH:MM:SS] `）付きで配信する。`urgent=True` / `force=True` は即時送信する。
- 恒久 4xx エラー（429 除く）は保留せず破棄して後続アイテムの Head-of-Line ブロッキングを防ぐ。
- チャンネルが enabled: true でも資格情報（URL・トークン）が未設定の場合は、
  クラッシュせず警告ログを出してそのチャンネルをスキップする。
"""

import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from datetime import time as dtime
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence

from router_monitor.logging_utils import EventLogger, noop_event_logger
from router_monitor.notify.discord import MAX_RETRY_AFTER_SECONDS, DiscordNotifier
from router_monitor.notify.misskey import MisskeyNotifier

_log = logging.getLogger(__name__)
_OCCURRED_PREFIX_RE = re.compile(r"^\[発生 \d{2}:\d{2}:\d{2}\] ")


class NotificationChannel(Protocol):
    def send(self, message: str) -> bool:
        ...

    def close(self) -> None:
        ...


@dataclass
class _PendingItem:
    channel: Any
    message: str
    force: bool
    created_at: float
    created_wall_time: dtime
    attempts: int = 0
    quiet_deferred: bool = False
    offline_deferred: bool = False
    ttl_anchor: Optional[float] = None
    on_delivered: Optional[Callable[[], None]] = None


def _format_pending_message(message: str, occurred_time: dtime) -> str:
    """保留再送メッセージの先頭に `[発生 HH:MM:SS] ` を付与する（二重付与防止）。"""
    if _OCCURRED_PREFIX_RE.match(message):
        return message
    return f"[発生 {occurred_time.strftime('%H:%M:%S')}] {message}"


def is_in_quiet_hours(current_time: dtime, start_str: str, end_str: str) -> bool:
    """現在時刻が quiet_hours (例: 23:00 〜 07:00) の範囲内か判定する。"""
    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
        start = dtime(sh, sm)
        end = dtime(eh, em)
    except Exception as exc:
        _log.warning("quiet_hours の時刻形式が不正です (%r - %r): %s", start_str, end_str, exc)
        return False

    if start <= end:
        return start <= current_time < end
    else:
        # 日付を跨ぐ場合 (23:00 -> 07:00)
        return current_time >= start or current_time < end


class Notifier:
    def __init__(
        self,
        channels: Sequence[NotificationChannel],
        quiet_hours_enabled: bool = False,
        quiet_hours_start: str = "23:00",
        quiet_hours_end: str = "07:00",
        now_fn: Optional[Callable[[], dtime]] = None,
        logger: Optional[EventLogger] = None,
        max_pending: int = 20,
        max_pending_attempts: int = 5,
        pending_ttl_seconds: float = 3600.0,
        clock: Optional[Callable[[], float]] = None,
        pacing_seconds: float = 0.0,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self._channels: List[NotificationChannel] = list(channels)
        self.quiet_hours_enabled = quiet_hours_enabled
        self.quiet_hours_start = quiet_hours_start
        self.quiet_hours_end = quiet_hours_end
        self.now_fn: Callable[[], dtime] = now_fn or (lambda: datetime.now().astimezone().time())
        self.logger: EventLogger = logger or noop_event_logger
        self.max_pending = max_pending
        self.max_pending_attempts = max_pending_attempts
        self.pending_ttl_seconds = pending_ttl_seconds
        self.clock: Callable[[], float] = clock or time.monotonic
        self.pacing_seconds: float = max(0.0, float(pacing_seconds))
        self.sleep_fn: Callable[[float], None] = sleep_fn or time.sleep
        self._pending: List[_PendingItem] = []
        self._blocked_until: Dict[int, float] = {}
        self._lock = threading.RLock()

    def _is_channel_blocked(self, channel: Any, now: float) -> bool:
        """429 Retry-After によるバックオフ期間内なら True を返す。"""
        ch_id = id(channel)
        until = self._blocked_until.get(ch_id)
        if until is None:
            return False
        if now < until:
            return True
        self._blocked_until.pop(ch_id, None)
        return False

    def _record_channel_backoff(self, channel: Any, now: float) -> None:
        """チャンネルが HTTP 429 の Retry-After を受け取った場合、該当チャンネルのバックオフ期限を記録する。"""
        retry_after = getattr(channel, "last_retry_after", None)
        if (
            isinstance(retry_after, (int, float))
            and not isinstance(retry_after, bool)
            and math.isfinite(retry_after)
            and retry_after > 0
        ):
            self._blocked_until[id(channel)] = now + min(float(retry_after), MAX_RETRY_AFTER_SECONDS)

    @classmethod
    def from_config(
        cls,
        notify_config: Any,
        logger: Optional[EventLogger] = None,
    ) -> "Notifier":
        """
        設定オブジェクトを元に、有効なチャンネルだけを組み込んだ
        Notifier インスタンスを生成するファクトリメソッド。

        enabled: true でも資格情報が未設定の場合は警告を出してスキップする。
        サービスはクラッシュしない。
        """
        channels: List[NotificationChannel] = []

        if notify_config.discord_enabled:
            if notify_config.discord_webhook_url:
                channels.append(DiscordNotifier(notify_config.discord_webhook_url, logger=logger))
            else:
                _log.warning(
                    "discord_enabled=true ですが DISCORD_WEBHOOK_URL が未設定のため Discord 通知を無効化しました。"
                )

        if notify_config.misskey_enabled:
            if notify_config.misskey_api_token and notify_config.misskey_instance_url:
                channels.append(
                    MisskeyNotifier(
                        notify_config.misskey_instance_url,
                        notify_config.misskey_api_token,
                        logger=logger,
                        default_visibility=getattr(notify_config, "misskey_visibility", "home"),
                    )
                )
            else:
                _log.warning(
                    "misskey_enabled=true ですが MISSKEY_API_TOKEN / MISSKEY_INSTANCE_URL が未設定のため "
                    "Misskey 通知を無効化しました。"
                )

        return cls(
            channels,
            quiet_hours_enabled=getattr(notify_config, "quiet_hours_enabled", False),
            quiet_hours_start=getattr(notify_config, "quiet_hours_start", "23:00"),
            quiet_hours_end=getattr(notify_config, "quiet_hours_end", "07:00"),
            logger=logger,
            max_pending=max(50, len(channels) * 30),
            pacing_seconds=0.5,
        )

    def _enqueue_pending(
        self,
        channel: Any,
        message: str,
        *,
        force: bool = False,
        quiet_deferred: bool = False,
        offline_deferred: bool = False,
        occurred_time: Optional[dtime] = None,
        on_delivered: Optional[Callable[[], None]] = None,
    ) -> None:
        with self._lock:
            if self.max_pending <= 0:
                return
            now_mono = self.clock()
            wall_time = occurred_time if occurred_time is not None else self.now_fn()
            defer_ttl = quiet_deferred or offline_deferred
            self._pending.append(
                _PendingItem(
                    channel=channel,
                    message=message,
                    force=force,
                    created_at=now_mono,
                    created_wall_time=wall_time,
                    attempts=0,
                    quiet_deferred=quiet_deferred,
                    offline_deferred=offline_deferred,
                    ttl_anchor=None if defer_ttl else now_mono,
                    on_delivered=on_delivered,
                )
            )
            if len(self._pending) > self.max_pending:
                dropped_count = 0
                while len(self._pending) > self.max_pending:
                    # 緊急・日次通知 (force=True) を保護するため、通常通知 (force=False) の最古から優先削除する
                    drop_idx = next(
                        (i for i, it in enumerate(self._pending) if not it.force),
                        0,
                    )
                    self._pending.pop(drop_idx)
                    dropped_count += 1
                self.logger(
                    "notify_pending_dropped",
                    dropped=dropped_count,
                    max_pending=self.max_pending,
                )

    def send(
        self,
        message: str,
        force: bool = False,
        *,
        urgent: bool = False,
        defer_if_offline: bool = False,
        online: bool = True,
        on_delivered: Optional[Callable[[], None]] = None,
    ) -> bool:
        """全チャンネルにメッセージを送信する。

        - `urgent=True` または `force=True` の場合は `quiet_hours` をバイパスして即時送信する。
        - `quiet_hours` 中で通常通知（`not force and not urgent`）の場合は破棄せず保留キューへ積み `False` を返す。
        - `defer_if_offline=True` かつ `not online`（かつ `not force`）の場合は外部 API 呼び出しを回避して保留キューへ積み `False` を返す。

        Returns:
            True  : 有効チャンネルが 0 件、または少なくとも 1 チャンネルへの即時送信に成功
            False : 夜間保留・オフライン保留で送信見送り、または全チャンネルで送信失敗
        """
        with self._lock:
            if not self._channels:
                return True

            bypass_quiet = force or urgent
            if self.quiet_hours_enabled and not bypass_quiet:
                now_time = self.now_fn()
                if is_in_quiet_hours(now_time, self.quiet_hours_start, self.quiet_hours_end):
                    self.logger(
                        "notification_suppressed_quiet_hours",
                        time=now_time.strftime("%H:%M"),
                        quiet_range=f"{self.quiet_hours_start}-{self.quiet_hours_end}",
                        message_preview=message[:50],
                        queued=len(self._channels),
                    )
                    _log.info("夜間通知抑制時間帯のため通知を保留キューへ積みました: %s", message[:50])
                    for channel in self._channels:
                        self._enqueue_pending(
                            channel,
                            message,
                            force=False,
                            quiet_deferred=True,
                            occurred_time=now_time,
                            on_delivered=on_delivered,
                        )
                    return False

            if defer_if_offline and not online and not force:
                now_time = self.now_fn()
                for channel in self._channels:
                    self._enqueue_pending(
                        channel,
                        message,
                        force=bypass_quiet,
                        quiet_deferred=False,
                        offline_deferred=True,
                        occurred_time=now_time,
                        on_delivered=on_delivered,
                    )
                return False

            any_succeeded = False
            for channel in self._channels:
                now_mono = self.clock()
                if self._is_channel_blocked(channel, now_mono):
                    self._enqueue_pending(
                        channel,
                        message,
                        force=bypass_quiet,
                        offline_deferred=not online,
                        on_delivered=on_delivered,
                    )
                    continue
                try:
                    result = channel.send(message)
                    if result is False:
                        if bool(getattr(channel, "last_permanent_error", False)):
                            self.logger(
                                "notify_permanent_error_dropped",
                                channel=repr(channel),
                                message_preview=message[:50],
                            )
                        else:
                            self._record_channel_backoff(channel, self.clock())
                            self._enqueue_pending(
                                channel,
                                message,
                                force=bypass_quiet,
                                offline_deferred=not online,
                                on_delivered=on_delivered,
                            )
                    else:
                        any_succeeded = True
                except Exception as exc:
                    _log.exception("通知チャンネル %s で予期せぬエラーが発生しました: %s", channel, exc)
                    self._enqueue_pending(
                        channel,
                        message,
                        force=bypass_quiet,
                        offline_deferred=not online,
                        on_delivered=on_delivered,
                    )
            return any_succeeded

    def cancel_pending(self, predicate: Callable[[str], bool]) -> int:
        """保留キュー内の未送信アイテムのうち predicate(message) が True のものを削除し件数を返す。"""
        with self._lock:
            before = len(self._pending)
            if before == 0:
                return 0
            self._pending = [it for it in self._pending if not predicate(it.message)]
            return before - len(self._pending)

    def flush_pending(self, *, max_items: Optional[int] = None) -> int:
        """送信失敗・夜間保留・オフライン保留中の通知を再送する。成功した件数を返す。"""
        with self._lock:
            if not self._pending:
                return 0
            snapshot = list(self._pending)
            self._pending = []

        now = self.clock()
        in_quiet = self.quiet_hours_enabled and is_in_quiet_hours(
            self.now_fn(), self.quiet_hours_start, self.quiet_hours_end
        )
        still_pending: List[_PendingItem] = []
        failed_channel_ids: set = set()
        sent_count_by_channel: Dict[int, int] = {}
        delivered = 0
        attempted = 0
        dropped_expired = 0
        dropped_max_attempts = 0

        for item in snapshot:
            if in_quiet and not item.force:
                # 夜間保留・オフライン保留アイテムは待機時間を TTL から除外する
                if not item.quiet_deferred and not item.offline_deferred:
                    anchor = item.ttl_anchor if item.ttl_anchor is not None else item.created_at
                    if self.pending_ttl_seconds > 0 and (now - anchor) >= self.pending_ttl_seconds:
                        dropped_expired += 1
                        continue
                still_pending.append(item)
                continue

            # quiet_hours 明け・オンライン復帰後（初回 flush）で初めて TTL カウントを開始
            if (item.quiet_deferred or item.offline_deferred) and item.ttl_anchor is None:
                item.ttl_anchor = now

            anchor = item.ttl_anchor if item.ttl_anchor is not None else item.created_at
            if self.pending_ttl_seconds > 0 and (now - anchor) >= self.pending_ttl_seconds:
                dropped_expired += 1
                continue

            if max_items is not None and attempted >= max_items:
                still_pending.append(item)
                continue

            ch_id = id(item.channel)
            with self._lock:
                blocked = ch_id in failed_channel_ids or self._is_channel_blocked(
                    item.channel, self.clock()
                )
            if blocked:
                still_pending.append(item)
                continue

            # ロックを保持したまま sleep しないことで、別スレッドからの send() ブロックを防止
            if sent_count_by_channel.get(ch_id, 0) >= 1 and self.pacing_seconds > 0:
                self.sleep_fn(self.pacing_seconds)

            attempted += 1
            payload = _format_pending_message(item.message, item.created_wall_time)
            callback_to_run: Optional[Callable[[], None]] = None
            with self._lock:
                try:
                    result = item.channel.send(payload)
                    sent_count_by_channel[ch_id] = sent_count_by_channel.get(ch_id, 0) + 1
                    if result is False:
                        if bool(getattr(item.channel, "last_permanent_error", False)):
                            # 恒久 4xx エラー（429 除く）は即破棄し、同一チャンネルの後続アイテムをブロックしない
                            self.logger(
                                "notify_permanent_error_dropped",
                                channel=repr(item.channel),
                                message_preview=item.message[:50],
                            )
                        else:
                            self._record_channel_backoff(item.channel, self.clock())
                            item.attempts += 1
                            failed_channel_ids.add(ch_id)
                            if item.attempts < self.max_pending_attempts:
                                still_pending.append(item)
                            else:
                                dropped_max_attempts += 1
                    else:
                        delivered += 1
                        callback_to_run = item.on_delivered
                except Exception as exc:
                    _log.debug("保留通知の再送に失敗しました (%s): %s", item.channel, exc)
                    item.attempts += 1
                    failed_channel_ids.add(ch_id)
                    if item.attempts < self.max_pending_attempts:
                        still_pending.append(item)
                    else:
                        dropped_max_attempts += 1
            if callback_to_run is not None:
                try:
                    callback_to_run()
                except Exception as exc:
                    _log.debug("on_delivered callback failed: %s", exc)

        with self._lock:
            # flush 実行中に他スレッドから _enqueue_pending された新規アイテムを失わないようマージ
            self._pending = still_pending + self._pending
            if len(self._pending) > self.max_pending and self.max_pending > 0:
                dropped_overflow = 0
                while len(self._pending) > self.max_pending:
                    drop_idx = next(
                        (i for i, it in enumerate(self._pending) if not it.force),
                        0,
                    )
                    self._pending.pop(drop_idx)
                    dropped_overflow += 1
                if dropped_overflow > 0:
                    self.logger(
                        "notify_pending_dropped",
                        dropped=dropped_overflow,
                        max_pending=self.max_pending,
                    )
            if dropped_expired > 0 or dropped_max_attempts > 0:
                self.logger(
                    "pending_notifications_dropped",
                    expired=dropped_expired,
                    max_attempts=dropped_max_attempts,
                )
            if delivered > 0:
                self.logger("pending_notifications_flushed", count=delivered)
            return delivered

    def close(self) -> None:
        """配下の全通知チャンネルのリソース（HTTP Session 等）をクローズする。"""
        with self._lock:
            for channel in self._channels:
                close_fn = getattr(channel, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception as exc:
                        _log.debug("通知チャンネル %s のクローズに失敗しました: %s", channel, exc)

    def as_notifier_fn(self) -> Callable[..., bool]:
        """ステートマシンが期待する `notifier: Callable` シグネチャ
        (notifier(message: str, ...)) に適合するアダプタを返す。"""
        return self.send
