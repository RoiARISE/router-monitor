from unittest.mock import MagicMock, patch

import requests

from router_monitor.config import NotifyConfig
from router_monitor.notify import Notifier
from router_monitor.notify.discord import DiscordNotifier
from router_monitor.notify.misskey import MisskeyNotifier


def _resp(status_code=200):
    r = MagicMock(spec=requests.Response)
    r.status_code = status_code
    r.ok = 200 <= status_code < 300
    return r


# -- DiscordNotifier --------------------------------------------------

def test_discord_send_success():
    notifier = DiscordNotifier("https://discord.com/api/webhooks/test")
    with patch.object(notifier._session, "post", return_value=_resp(200)) as mock_post:
        ok = notifier.send("hello")
        assert ok is True
        assert mock_post.call_args.kwargs["json"] == {"content": "hello"}


def test_discord_send_http_failure_returns_false_no_raise():
    notifier = DiscordNotifier("https://discord.com/api/webhooks/test")
    with patch.object(notifier._session, "post", return_value=_resp(500)):
        ok = notifier.send("hello")
        assert ok is False


def test_discord_send_network_failure_returns_false_no_raise():
    notifier = DiscordNotifier("https://discord.com/api/webhooks/test")
    with patch.object(
        notifier._session,
        "post",
        side_effect=requests.ConnectionError("refused"),
    ):
        ok = notifier.send("hello")
        assert ok is False


# -- MisskeyNotifier ----------------------------------------------------

def test_misskey_send_success():
    notifier = MisskeyNotifier("https://misskey.example", "tok123")
    with patch.object(notifier._session, "post", return_value=_resp(200)) as mock_post:
        ok = notifier.send("hello")
        assert ok is True
        body = mock_post.call_args.kwargs["json"]
        assert body["i"] == "tok123"
        assert body["text"] == "hello"


def test_misskey_send_failure_returns_false_no_raise():
    notifier = MisskeyNotifier("https://misskey.example", "tok123")
    with patch.object(notifier._session, "post", return_value=_resp(403)):
        ok = notifier.send("hello")
        assert ok is False


# -- Notifier fan-out -----------------------------------------------------

def test_notifier_sends_to_all_enabled_channels():
    sent = []

    class FakeChannel:
        def send(self, message):
            sent.append(message)
            return True

    notifier = Notifier([FakeChannel(), FakeChannel()])
    notifier.send("hi")
    assert sent == ["hi", "hi"]


def test_notifier_continues_after_one_channel_fails():
    sent = []

    class FailingChannel:
        def send(self, message):
            raise RuntimeError("should not propagate")

    class WorkingChannel:
        def send(self, message):
            sent.append(message)
            return True

    # FailingChannel が例外を送出しても Notifier.send() 内で捕捉され、
    # 後続の WorkingChannel に正常に通知が届くことを検証する
    notifier = Notifier([FailingChannel(), WorkingChannel()])
    notifier.send("hi")
    assert sent == ["hi"]


def test_notifier_from_config_only_builds_enabled_channels():
    config = NotifyConfig(
        discord_enabled=True,
        misskey_enabled=False,
        discord_webhook_url="https://discord.com/api/webhooks/test",
    )
    notifier = Notifier.from_config(config)
    assert len(notifier._channels) == 1
    assert isinstance(notifier._channels[0], DiscordNotifier)


def test_notifier_from_config_builds_both_when_both_enabled():
    config = NotifyConfig(
        discord_enabled=True,
        misskey_enabled=True,
        discord_webhook_url="https://discord.com/api/webhooks/test",
        misskey_api_token="tok",
        misskey_instance_url="https://misskey.example",
    )
    notifier = Notifier.from_config(config)
    assert len(notifier._channels) == 2


def test_quiet_hours_detection():
    from datetime import time as dtime

    from router_monitor.notify import is_in_quiet_hours

    # 23:00 〜 07:00 (日付またぎ)
    assert is_in_quiet_hours(dtime(23, 30), "23:00", "07:00") is True
    assert is_in_quiet_hours(dtime(4, 0), "23:00", "07:00") is True
    assert is_in_quiet_hours(dtime(6, 59), "23:00", "07:00") is True
    assert is_in_quiet_hours(dtime(7, 0), "23:00", "07:00") is False
    assert is_in_quiet_hours(dtime(12, 0), "23:00", "07:00") is False
    assert is_in_quiet_hours(dtime(22, 59), "23:00", "07:00") is False


def test_notifier_suppresses_during_quiet_hours():
    from datetime import time as dtime
    from unittest.mock import MagicMock

    sent = []
    ch = MagicMock()
    ch.send = lambda msg: sent.append(msg)

    current_time = [dtime(4, 0)]  # 04:00 (夜間)

    notifier = Notifier(
        [ch],
        quiet_hours_enabled=True,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        now_fn=lambda: current_time[0],
    )

    # 夜間は抑制される
    notifier.send("alert at 4am")
    assert len(sent) == 0

    # force=True なら夜間でも送信される
    notifier.send("daily report", force=True)
    assert len(sent) == 1
    assert sent[0] == "daily report"

    # 昼間 (12:00) になれば通常通り送信される
    current_time[0] = dtime(12, 0)
    notifier.send("daytime alert")
    assert len(sent) == 2
    assert sent[1] == "daytime alert"


def test_misskey_visibility_from_config():
    config = NotifyConfig(
        discord_enabled=False,
        misskey_enabled=True,
        misskey_api_token="tok",
        misskey_instance_url="https://misskey.example",
        misskey_visibility="home",
    )
    notifier = Notifier.from_config(config)
    with patch.object(notifier._channels[0]._session, "post") as mock_post:
        mock_post.return_value = _resp(200)
        notifier.send("hi")
        assert mock_post.call_args.kwargs["json"]["visibility"] == "home"


def test_notifier_pending_max_attempts_and_per_flush_throttle():
    from datetime import time as dtime

    attempts = []

    class AlwaysFailChannel:
        def send(self, msg):
            attempts.append(msg)
            return False

    logs = []
    notifier = Notifier(
        [AlwaysFailChannel()],
        now_fn=lambda: dtime(12, 0),
        logger=lambda ev, **kw: logs.append((ev, kw)),
        max_pending_attempts=2,
        clock=lambda: 100.0,
    )
    # 同一チャンネル向け2件を保留
    notifier.send("msg1")
    notifier.send("msg2")
    assert len(attempts) == 2

    # 1回の flush_pending では同一失敗チャンネルは先頭1件だけ試行（連続エラー時は早期スキップ）
    assert notifier.flush_pending() == 0
    assert len(attempts) == 3  # +1 ("msg1")

    # もう一度失敗で msg1 は max_attempts=2 に到達し破棄される
    assert notifier.flush_pending() == 0
    assert any(ev == "pending_notifications_dropped" and kw["max_attempts"] == 1 for ev, kw in logs)


def test_notifier_pending_ttl_and_quiet_hours_respect():
    from datetime import time as dtime

    now_sec = [100.0]
    current_time = [dtime(12, 0)]
    should_fail = [True]
    delivered = []

    class FlakyChannel:
        def send(self, msg):
            if should_fail[0]:
                return False
            delivered.append(msg)
            return True

    logs = []
    notifier = Notifier(
        [FlakyChannel()],
        quiet_hours_enabled=True,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        now_fn=lambda: current_time[0],
        logger=lambda ev, **kw: logs.append((ev, kw)),
        pending_ttl_seconds=60.0,
        clock=lambda: now_sec[0],
    )

    notifier.send("regular")
    notifier.send("forced", force=True)
    should_fail[0] = False

    # 夜間時間帯は force=True のみ再送し、通常通知は保留維持
    current_time[0] = dtime(2, 0)
    assert notifier.flush_pending() == 1
    assert delivered == ["[発生 12:00:00] forced"]

    # TTL 超過後は期限切れ破棄される
    now_sec[0] = 200.0
    assert notifier.flush_pending() == 0
    assert any(ev == "pending_notifications_dropped" and kw["expired"] == 1 for ev, kw in logs)


def test_notifier_queues_failed_delivery_and_flushes_on_recovery():
    from datetime import time as dtime

    should_fail = [True]
    delivered = []

    class FlakyChannel:
        def send(self, msg):
            if should_fail[0]:
                return False
            delivered.append(msg)
            return True

    logs = []
    notifier = Notifier(
        [FlakyChannel()],
        quiet_hours_enabled=True,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        now_fn=lambda: dtime(12, 0),
        logger=lambda ev, **kw: logs.append((ev, kw)),
    )

    notifier.send("rebooted during outage")
    assert delivered == []
    assert notifier.flush_pending() == 0  # まだ復旧していない

    should_fail[0] = False
    flushed = notifier.flush_pending()
    assert flushed == 1
    assert delivered == ["[発生 12:00:00] rebooted during outage"]
    assert notifier.flush_pending() == 0
    assert any(ev == "pending_notifications_flushed" for ev, _ in logs)


def test_discord_exception_log_sanitizes_webhook_url_and_token():
    webhook_id = "123456789012345678"
    webhook_token = "SuperSecretToken_AbCdEf123456"
    webhook_url = f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}"
    logs = []
    notifier = DiscordNotifier(webhook_url, logger=lambda ev, **kw: logs.append((ev, kw)))

    exc_msg = (
        f"HTTPSConnectionPool(host='discord.com', port=443): "
        f"Max retries exceeded with url: /api/webhooks/{webhook_id}/{webhook_token} "
        f"(full={webhook_url})"
    )
    with patch.object(
        notifier._session,
        "post",
        side_effect=requests.ConnectionError(exc_msg),
    ):
        assert notifier.send("hello") is False

    assert len(logs) == 1
    ev, kw = logs[0]
    assert ev == "discord_notify_failed"
    err = kw["error"]
    assert err.startswith("ConnectionError: ")
    assert "/api/webhooks/***/***" in err
    assert webhook_id not in err
    assert webhook_token not in err
    assert webhook_url not in err


def test_discord_exception_log_sanitizes_custom_webhook_path():
    webhook_url = "https://proxy.example.internal/custom-hooks/secret-hook-999"
    logs = []
    notifier = DiscordNotifier(webhook_url, logger=lambda ev, **kw: logs.append((ev, kw)))

    with patch.object(
        notifier._session,
        "post",
        side_effect=requests.ReadTimeout("timed out at /custom-hooks/secret-hook-999"),
    ):
        assert notifier.send("hello") is False

    assert len(logs) == 1
    err = logs[0][1]["error"]
    assert err.startswith("ReadTimeout: ")
    assert "secret-hook-999" not in err


def test_discord_and_misskey_post_options_disable_redirects_and_use_tuple_timeout():
    discord = DiscordNotifier("https://discord.com/api/webhooks/111/secret", timeout_seconds=5)
    with patch.object(discord._session, "post", return_value=_resp(204)) as mock_post:
        assert discord.send("hello") is True
        assert mock_post.call_args.kwargs["allow_redirects"] is False
        assert mock_post.call_args.kwargs["timeout"] == (3, 5)

    discord_short = DiscordNotifier("https://discord.com/api/webhooks/111/secret", timeout_seconds=2)
    with patch.object(discord_short._session, "post", return_value=_resp(204)) as mock_post:
        assert discord_short.send("hello") is True
        assert mock_post.call_args.kwargs["timeout"] == (2, 2)

    misskey = MisskeyNotifier("https://misskey.example", "tok123", timeout_seconds=10)
    with patch.object(misskey._session, "post", return_value=_resp(200)) as mock_post:
        assert misskey.send("hello") is True
        assert mock_post.call_args.kwargs["allow_redirects"] is False
        assert mock_post.call_args.kwargs["timeout"] == (3, 10)

    misskey_short = MisskeyNotifier("https://misskey.example", "tok123", timeout_seconds=1)
    with patch.object(misskey_short._session, "post", return_value=_resp(200)) as mock_post:
        assert misskey_short.send("hello") is True
        assert mock_post.call_args.kwargs["timeout"] == (1, 1)


def test_misskey_exception_log_sanitizes_api_token():
    api_token = "mk_super_secret_token_987654"
    logs = []
    notifier = MisskeyNotifier(
        "https://misskey.example",
        api_token,
        logger=lambda ev, **kw: logs.append((ev, kw)),
    )

    with patch.object(
        notifier._session,
        "post",
        side_effect=requests.ReadTimeout(f"request failed with token={api_token}"),
    ):
        assert notifier.send("hello") is False

    assert len(logs) == 1
    ev, kw = logs[0]
    assert ev == "misskey_notify_failed"
    err = kw["error"]
    assert err.startswith("ReadTimeout: ")
    assert api_token not in err
    assert "***" in err


def test_discord_http_error_logs_sanitized_body_preview_and_retry_after():
    webhook_id = "999888777666555444"
    webhook_token = "TopSecretDiscordToken_XYZ"
    webhook_url = f"https://discord.com/api/webhooks/{webhook_id}/{webhook_token}"
    logs = []
    notifier = DiscordNotifier(webhook_url, logger=lambda ev, **kw: logs.append((ev, kw)))

    resp = _resp(429)
    resp.headers = {"Retry-After": "12.5"}
    resp.text = (
        f"Rate limited on /api/webhooks/{webhook_id}/{webhook_token} "
        + "A" * 300
    )

    with patch.object(notifier._session, "post", return_value=resp):
        assert notifier.send("hello") is False

    assert len(logs) == 1
    ev, kw = logs[0]
    assert ev == "discord_notify_failed"
    assert kw["status_code"] == 429
    assert kw["retry_after"] == "12.5"
    assert len(kw["response_body"]) <= 200
    assert "/api/webhooks/***/***" in kw["response_body"]
    assert webhook_id not in kw["response_body"]
    assert webhook_token not in kw["response_body"]


def test_misskey_http_error_logs_sanitized_body_preview_and_retry_after():
    api_token = "mk_secret_body_token_555"
    logs = []
    notifier = MisskeyNotifier(
        "https://misskey.example",
        api_token,
        logger=lambda ev, **kw: logs.append((ev, kw)),
    )

    resp = _resp(429)
    resp.headers = {"retry-after": "30"}
    resp.text = f'{{"error":"rate limit","token":"{api_token}","pad":"' + "B" * 300 + '"}'

    with patch.object(notifier._session, "post", return_value=resp):
        assert notifier.send("hello") is False

    assert len(logs) == 1
    ev, kw = logs[0]
    assert ev == "misskey_notify_failed"
    assert kw["status_code"] == 429
    assert kw["retry_after"] == "30"
    assert len(kw["response_body"]) <= 200
    assert api_token not in kw["response_body"]
    assert "***" in kw["response_body"]


def test_notifier_send_return_value_contract():
    from datetime import time as dtime

    class OkChannel:
        def send(self, msg):
            return True

    class FailChannel:
        def send(self, msg):
            return False

    class RaisingChannel:
        def send(self, msg):
            raise RuntimeError("boom")

    # チャンネル 0 件なら True
    assert Notifier([], now_fn=lambda: dtime(12, 0)).send("hi") is True

    # 夜間抑制で送信見送りなら False（force=True / urgent=True なら送信して True）
    quiet_notifier = Notifier(
        [OkChannel()],
        quiet_hours_enabled=True,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        now_fn=lambda: dtime(2, 0),
    )
    assert quiet_notifier.send("hi") is False
    assert quiet_notifier.send("hi", force=True) is True
    assert quiet_notifier.send("urgent alert", urgent=True) is True

    # 少なくとも 1 チャンネル成功すれば True
    assert Notifier([FailChannel(), OkChannel()]).send("hi") is True
    assert Notifier([RaisingChannel(), OkChannel()]).send("hi") is True

    # 全チャンネル失敗なら False
    assert Notifier([FailChannel(), RaisingChannel()]).send("hi") is False


def test_channel_repr_session_close_and_permanent_4xx_flag():
    secret_token = "VerySecretToken123456"
    discord = DiscordNotifier(f"https://discord.com/api/webhooks/111222/{secret_token}")
    misskey = MisskeyNotifier("https://misskey.example", secret_token)

    assert secret_token not in repr(discord)
    assert "111222" not in repr(discord)
    assert "discord.com" in repr(discord)
    assert secret_token not in repr(misskey)
    assert "misskey.example" in repr(misskey)

    # 400/401/403/404 は恒久エラー、429/500 は一時エラー
    with patch.object(discord._session, "post", return_value=_resp(401)):
        assert discord.send("bad auth") is False
        assert discord.last_permanent_error is True
    with patch.object(discord._session, "post", return_value=_resp(429)):
        assert discord.send("rate limited") is False
        assert discord.last_permanent_error is False
    with patch.object(discord._session, "post", return_value=_resp(503)):
        assert discord.send("server err") is False
        assert discord.last_permanent_error is False

    with patch.object(misskey._session, "post", return_value=_resp(403)):
        assert misskey.send("forbidden") is False
        assert misskey.last_permanent_error is True
    with patch.object(misskey._session, "post", return_value=_resp(429)):
        assert misskey.send("rate limited") is False
        assert misskey.last_permanent_error is False

    # Notifier.close() が配下チャンネルの Session.close() を呼ぶ
    with patch.object(discord._session, "close") as d_close, \
         patch.object(misskey._session, "close") as m_close:
        Notifier([discord, misskey]).close()
        d_close.assert_called_once()
        m_close.assert_called_once()


def test_quiet_hours_defers_to_morning_excluding_quiet_time_from_ttl():
    from datetime import time as dtime

    now_sec = [100.0]
    current_time = [dtime(1, 30, 45)]
    delivered = []

    class RecordingChannel:
        def send(self, msg):
            delivered.append(msg)
            return True

    notifier = Notifier(
        [RecordingChannel()],
        quiet_hours_enabled=True,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        now_fn=lambda: current_time[0],
        pending_ttl_seconds=3600.0,  # 1時間
        clock=lambda: now_sec[0],
    )

    # 夜間 01:30:45 の通常通知は保留キューへ（即時送信しない）
    assert notifier.send("ルーター自動再起動しました") is False
    assert delivered == []

    # 緊急通知は夜間でも即時送信される
    assert notifier.send("電源OFF放置緊急警告", urgent=True) is True
    assert delivered == ["電源OFF放置緊急警告"]

    # 夜間 04:00 (2.5時間経過 > TTL 1時間) に flush しても破棄されず保持される
    now_sec[0] = 100.0 + 9000.0
    current_time[0] = dtime(4, 0, 0)
    assert notifier.flush_pending() == 0
    assert len(notifier._pending) == 1

    # 朝 07:05 (さらに 3時間後) に quiet_hours が明けると発生時刻付きで配信される
    now_sec[0] = 100.0 + 20000.0
    current_time[0] = dtime(7, 5, 0)
    assert notifier.flush_pending() == 1
    assert delivered[-1] == "[発生 01:30:45] ルーター自動再起動しました"

    # 既に [発生 HH:MM:SS] が付いたメッセージには二重付与されない
    current_time[0] = dtime(1, 0, 0)
    assert notifier.send("[発生 01:00:00] 既付与済み") is False
    current_time[0] = dtime(8, 0, 0)
    assert notifier.flush_pending() == 1
    assert delivered[-1] == "[発生 01:00:00] 既付与済み"


def test_defer_if_offline_and_max_pending_drop_log():
    from datetime import time as dtime

    called = []

    class SpyChannel:
        def send(self, msg):
            called.append(msg)
            return True

    logs = []
    notifier = Notifier(
        [SpyChannel()],
        now_fn=lambda: dtime(14, 20, 5),
        logger=lambda ev, **kw: logs.append((ev, kw)),
        max_pending=2,
        clock=lambda: 100.0,
    )

    # オフライン時は channel.send() を呼ばずに直接保留キューへ
    assert notifier.send("msg1", defer_if_offline=True, online=False) is False
    assert notifier.send("msg2", defer_if_offline=True, online=False) is False
    assert notifier.send("msg3", defer_if_offline=True, online=False) is False
    assert called == []
    assert any(ev == "notify_pending_dropped" and kw["dropped"] == 1 for ev, kw in logs)

    # オンライン復帰後の flush で新しい 2 件が配信される
    assert notifier.flush_pending() == 2
    assert called == ["[発生 14:20:05] msg2", "[発生 14:20:05] msg3"]


def test_permanent_4xx_error_drops_item_without_head_of_line_blocking():
    from datetime import time as dtime

    delivered = []

    class SelectiveChannel:
        def __init__(self):
            self.last_permanent_error = False

        def send(self, msg):
            if "BAD_PAYLOAD" in msg:
                self.last_permanent_error = True
                return False
            self.last_permanent_error = False
            delivered.append(msg)
            return True

    logs = []
    notifier = Notifier(
        [SelectiveChannel()],
        now_fn=lambda: dtime(15, 0, 0),
        logger=lambda ev, **kw: logs.append((ev, kw)),
        clock=lambda: 100.0,
    )

    # オフライン保留で 2 件積む（先頭が恒久 4xx を起こす不正メッセージ、2 件目が正常メッセージ）
    assert notifier.send("BAD_PAYLOAD", defer_if_offline=True, online=False) is False
    assert notifier.send("GOOD_PAYLOAD", defer_if_offline=True, online=False) is False

    # 1回の flush_pending で先頭は恒久破棄され、後続の GOOD_PAYLOAD がブロックされず配信される
    assert notifier.flush_pending() == 1
    assert delivered == ["[発生 15:00:00] GOOD_PAYLOAD"]
    assert len(notifier._pending) == 0
    assert any(ev == "notify_permanent_error_dropped" for ev, _ in logs)

    # 即時送信時の恒久 4xx も保留キューに積まず破棄する
    assert notifier.send("BAD_PAYLOAD") is False
    assert len(notifier._pending) == 0


def test_external_injected_session_is_not_closed_on_close():
    from typing import get_type_hints

    from router_monitor.logging_utils import noop_event_logger
    from router_monitor.notify import NotificationChannel

    # NotificationChannel プロトコルの戻り値型契約（send -> bool, close -> None）
    send_hints = get_type_hints(NotificationChannel.send)
    close_hints = get_type_hints(NotificationChannel.close)
    assert send_hints["return"] is bool
    assert close_hints["return"] is type(None)

    ext_session = MagicMock(spec=requests.Session)
    ext_session.post.return_value = _resp(204)

    discord = DiscordNotifier(
        "https://discord.com/api/webhooks/111/secret",
        session=ext_session,
    )
    misskey = MisskeyNotifier(
        "https://misskey.example",
        "tok123",
        session=ext_session,
    )

    assert discord.log is noop_event_logger
    assert misskey.log is noop_event_logger
    assert discord._owns_session is False
    assert misskey._owns_session is False

    assert discord.send("hello") is True
    assert misskey.send("hello") is True

    # 外部注入セッションは close() および Notifier.close() で閉じられないこと
    discord.close()
    misskey.close()
    Notifier([discord, misskey]).close()
    ext_session.close.assert_not_called()


def test_429_retry_after_dynamic_backoff_and_clamp():
    from datetime import time as dtime

    now_sec = [100.0]
    discord = DiscordNotifier("https://discord.com/api/webhooks/111/secret")
    misskey = MisskeyNotifier("https://misskey.example", "tok123")

    # Discord: Retry-After ヘッダ無しでも JSON の retry_after を読み取り、上限 300 秒へクランプ
    resp_429_json = _resp(429)
    resp_429_json.headers = {}
    resp_429_json.json.return_value = {"retry_after": 999.0}
    with patch.object(discord._session, "post", return_value=resp_429_json):
        assert discord.send("first") is False
        assert discord.last_retry_after == 300.0

    # Misskey: Retry-After ヘッダを float として取得
    resp_429_hdr = _resp(429)
    resp_429_hdr.headers = {"Retry-After": "10.0"}
    with patch.object(misskey._session, "post", return_value=resp_429_hdr):
        assert misskey.send("m1") is False
        assert misskey.last_retry_after == 10.0

    # Notifier 連携: 429 受信後、期限内は HTTP 送信せず保留、期限経過後に再送成功
    attempts = []

    def fake_post(*args, **kwargs):
        attempts.append(kwargs["json"]["content"])
        if len(attempts) == 1:
            r = _resp(429)
            r.headers = {"Retry-After": "15"}
            return r
        return _resp(204)

    notifier = Notifier(
        [discord],
        now_fn=lambda: dtime(12, 0, 0),
        clock=lambda: now_sec[0],
        max_pending_attempts=2,
    )
    with patch.object(discord._session, "post", side_effect=fake_post):
        # 1回目で 429 (Retry-After=15) -> blocked_until = 115.0
        assert notifier.send("msg1") is False
        assert len(attempts) == 1

        # 期限内 (105.0 < 115.0): 新規 send() も flush_pending() も HTTP 呼び出しを抑止
        now_sec[0] = 105.0
        assert notifier.send("msg2") is False
        assert notifier.flush_pending() == 0
        assert len(attempts) == 1
        assert len(notifier._pending) == 2

        # 期限経過後 (115.0): 両方再送成功
        now_sec[0] = 115.0
        assert notifier.flush_pending() == 2
        assert len(attempts) == 3
        assert discord.last_retry_after is None


def test_flush_pending_pacing_and_from_config_default():
    from datetime import time as dtime

    sent = []
    sleeps = []

    class OkChannel:
        def send(self, msg):
            sent.append(msg)
            return True

    notifier = Notifier(
        [OkChannel()],
        now_fn=lambda: dtime(10, 0, 0),
        clock=lambda: 100.0,
        pacing_seconds=0.5,
        sleep_fn=lambda s: sleeps.append(s),
    )

    assert notifier.send("a", defer_if_offline=True, online=False) is False
    assert notifier.send("b", defer_if_offline=True, online=False) is False
    assert notifier.send("c", defer_if_offline=True, online=False) is False

    assert notifier.flush_pending() == 3
    assert len(sent) == 3
    # 1 件目の前は sleep せず、2 件目・3 件目の直前に各 0.5 秒ペーシング
    assert sleeps == [0.5, 0.5]

    cfg = NotifyConfig(
        discord_enabled=True,
        misskey_enabled=False,
        discord_webhook_url="https://discord.com/api/webhooks/111/secret",
    )
    from_cfg = Notifier.from_config(cfg)
    assert from_cfg.pacing_seconds == 0.5
    from_cfg.close()


def test_notifier_thread_safe_send_and_flush_no_lost_pending():
    import threading
    import time as _time
    from datetime import time as dtime

    sent_messages = []

    class SlowFlakyChannel:
        def __init__(self):
            self.active_calls = 0
            self.overlap_detected = False

        def send(self, msg):
            self.active_calls += 1
            if self.active_calls > 1:
                self.overlap_detected = True
            _time.sleep(0.005)
            sent_messages.append(msg)
            self.active_calls -= 1
            return True

    ch = SlowFlakyChannel()
    notifier = Notifier(
        [ch],
        now_fn=lambda: dtime(10, 0, 0),
        clock=lambda: 100.0,
        pacing_seconds=0.0,
    )
    for i in range(5):
        notifier.send(f"queued-{i}", defer_if_offline=True, online=False)

    errors = []

    def _flusher():
        try:
            notifier.flush_pending()
        except Exception as exc:
            errors.append(exc)

    def _enqueuer():
        try:
            for i in range(5):
                notifier.send(f"concurrent-{i}", defer_if_offline=True, online=False)
                _time.sleep(0.002)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_flusher)
    t2 = threading.Thread(target=_enqueuer)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors
    assert ch.overlap_detected is False
    # 並行投入されたアイテムが flush_pending の代入で消失していないこと
    notifier.flush_pending()
    assert len(sent_messages) == 10


def test_discord_and_misskey_truncate_oversized_messages_and_flush_max_items():
    from datetime import time as dtime

    discord = DiscordNotifier("https://discord.com/api/webhooks/111/secret")
    misskey = MisskeyNotifier("https://misskey.example", "token123456")

    with patch.object(discord._session, "post", return_value=_resp(204)) as mock_d:
        assert discord.send("A" * 2500) is True
        sent_d = mock_d.call_args.kwargs["json"]["content"]
        assert len(sent_d) <= 2000
        assert sent_d.endswith("...(省略)")

    with patch.object(misskey._session, "post", return_value=_resp(200)) as mock_m:
        assert misskey.send("B" * 3500) is True
        sent_m = mock_m.call_args.kwargs["json"]["text"]
        assert len(sent_m) <= 3000
        assert sent_m.endswith("...(省略)")

    delivered_msgs = []

    class DummyCh:
        def send(self, msg):
            delivered_msgs.append(msg)
            return True

    n = Notifier([DummyCh()], now_fn=lambda: dtime(10, 0, 0), clock=lambda: 100.0, pacing_seconds=0.0)
    for i in range(5):
        n.send(f"m{i}", defer_if_offline=True, online=False)
    assert n.flush_pending(max_items=2) == 2
    assert len(delivered_msgs) == 2
    assert len(n._pending) == 3
    assert n.flush_pending(max_items=5) == 3
    assert len(delivered_msgs) == 5


def test_offline_pending_survives_long_outage_and_protects_force_items():
    """1 時間超のオフライン保留でも TTL 失効せず配信され、上限超過時は force=True が保護されること。"""
    from datetime import time as dtime

    now = [100.0]
    sent = []
    delivered_cb = []

    class DummyCh:
        def send(self, msg):
            sent.append(msg)
            return True

    n = Notifier(
        [DummyCh()],
        now_fn=lambda: dtime(10, 0, 0),
        clock=lambda: now[0],
        max_pending=3,
        pending_ttl_seconds=3600.0,
        pacing_seconds=0.0,
    )
    # 緊急/日次 (force=True) を先に積んだ後、通常通知 (force=False) を大量投入
    n.send("CRITICAL", force=False, urgent=True, defer_if_offline=True, online=False, on_delivered=lambda: delivered_cb.append("ok"))
    for i in range(5):
        n.send(f"noise-{i}", defer_if_offline=True, online=False)

    assert any("CRITICAL" in it.message for it in n._pending)

    # 2 時間（7200 秒 > TTL 3600 秒）のオフライン後に復帰して flush -> TTL 失効せず配信される
    now[0] += 7200.0
    assert n.flush_pending() == 3
    assert any("CRITICAL" in m for m in sent)
    assert delivered_cb == ["ok"]


def test_notifier_with_no_channels_does_not_log_quiet_hours_suppression():
    from datetime import time as dtime

    logs = []
    n = Notifier(
        [],
        quiet_hours_enabled=True,
        quiet_hours_start="23:00",
        quiet_hours_end="07:00",
        now_fn=lambda: dtime(2, 0),
        logger=lambda ev, **kw: logs.append((ev, kw)),
    )
    assert n.send("should not log suppression") is True
    assert logs == []
    assert n._pending == []









