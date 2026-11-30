"""
1つのメッセージを有効な全通知チャンネルにファンアウトする。

あるチャンネルで失敗しても他のチャンネルへの通知は継続する。
各通知クラス（Discord / Misskey）が自分自身のエラーを内部でログに記録するため、
ここでは例外処理は行わない。

チャンネルが enabled: true でも資格情報（URL・トークン）が未設定の場合は、
クラッシュせず警告ログを出してそのチャンネルをスキップする。
"""

import logging
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime
from typing import Any, Callable, List, Optional, Protocol, Sequence

from router_monitor.notify.discord import DiscordNotifier
from router_monitor.notify.misskey import MisskeyNotifier

_log = logging.getLogger(__name__)


class NotificationChannel(Protocol):
    def send(self, message: str) -> Any:
        ...


@dataclass
class _PendingItem:
    channel: Any
    message: str
    force: bool
    created_at: float
    attempts: int = 0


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
        now_fn=None,
        logger=None,
        max_pending: int = 20,
        max_pending_attempts: int = 5,
        pending_ttl_seconds: float = 3600.0,
        clock: Optional[Callable[[], float]] = None,
    ):
        self._channels = list(channels)
        self.quiet_hours_enabled = quiet_hours_enabled
        self.quiet_hours_start = quiet_hours_start
        self.quiet_hours_end = quiet_hours_end
        self.now_fn = now_fn or (lambda: datetime.now().astimezone().time())
        self.logger = logger or (lambda event, **kw: None)
        self.max_pending = max_pending
        self.max_pending_attempts = max_pending_attempts
        self.pending_ttl_seconds = pending_ttl_seconds
        self.clock = clock or time.monotonic
        self._pending: List[_PendingItem] = []

    @classmethod
    def from_config(cls, notify_config, logger=None):
        """
        設定オブジェクトを元に、有効なチャンネルだけを組み込んだ
        Notifier インスタンスを生成するファクトリメソッド。

        enabled: true でも資格情報が未設定の場合は警告を出してスキップする。
        サービスはクラッシュしない。
        """
        channels = []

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
                        default_visibility=getattr(notify_config, "misskey_visibility", "specified"),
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
        )

    def _enqueue_pending(self, channel: Any, message: str, *, force: bool = False) -> None:
        if self.max_pending <= 0:
            return
        self._pending.append(
            _PendingItem(
                channel=channel,
                message=message,
                force=force,
                created_at=self.clock(),
                attempts=0,
            )
        )
        if len(self._pending) > self.max_pending:
            self._pending = self._pending[-self.max_pending:]

    def send(self, message: str, force: bool = False) -> None:
        """全チャンネルにメッセージを送信する。quiet_hours 中は force=True でない限り抑制する。"""
        if self.quiet_hours_enabled and not force:
            now_time = self.now_fn()
            if is_in_quiet_hours(now_time, self.quiet_hours_start, self.quiet_hours_end):
                self.logger(
                    "notification_suppressed_quiet_hours",
                    time=now_time.strftime("%H:%M"),
                    quiet_range=f"{self.quiet_hours_start}-{self.quiet_hours_end}",
                    message_preview=message[:50],
                )
                _log.info("夜間通知抑制時間帯のため通知をスキップしました: %s", message[:50])
                return

        for channel in self._channels:
            try:
                result = channel.send(message)
                if result is False:
                    self._enqueue_pending(channel, message, force=force)
            except Exception as exc:
                _log.exception("通知チャンネル %s で予期せぬエラーが発生しました: %s", channel, exc)
                self._enqueue_pending(channel, message, force=force)

    def flush_pending(self) -> int:
        """送信失敗で保留中の通知を再送する。成功した件数を返す。"""
        if not self._pending:
            return 0
        now = self.clock()
        in_quiet = self.quiet_hours_enabled and is_in_quiet_hours(
            self.now_fn(), self.quiet_hours_start, self.quiet_hours_end
        )
        still_pending: List[_PendingItem] = []
        failed_channel_ids: set = set()
        delivered = 0
        dropped_expired = 0
        dropped_max_attempts = 0

        for item in self._pending:
            if self.pending_ttl_seconds > 0 and (now - item.created_at) >= self.pending_ttl_seconds:
                dropped_expired += 1
                continue
            if in_quiet and not item.force:
                still_pending.append(item)
                continue
            if id(item.channel) in failed_channel_ids:
                still_pending.append(item)
                continue

            try:
                result = item.channel.send(item.message)
                if result is False:
                    item.attempts += 1
                    failed_channel_ids.add(id(item.channel))
                    if item.attempts < self.max_pending_attempts:
                        still_pending.append(item)
                    else:
                        dropped_max_attempts += 1
                else:
                    delivered += 1
            except Exception as exc:
                _log.debug("保留通知の再送に失敗しました (%s): %s", item.channel, exc)
                item.attempts += 1
                failed_channel_ids.add(id(item.channel))
                if item.attempts < self.max_pending_attempts:
                    still_pending.append(item)
                else:
                    dropped_max_attempts += 1

        self._pending = still_pending
        if dropped_expired > 0 or dropped_max_attempts > 0:
            self.logger(
                "pending_notifications_dropped",
                expired=dropped_expired,
                max_attempts=dropped_max_attempts,
            )
        if delivered > 0:
            self.logger("pending_notifications_flushed", count=delivered)
        return delivered

    def as_notifier_fn(self):
        """ステートマシンが期待する `notifier: Callable` シグネチャ
        (notifier(message: str)) に適合するアダプタを返す。"""
        return self.send
