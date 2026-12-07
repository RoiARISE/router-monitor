"""
Discord の Incoming Webhook を使ったテキスト通知。

ここでの失敗はログに記録されるが、上位には例外を伝播させない。
通知失敗が監視ループのクラッシュやルーター/リレー障害と
誤認されてはならないため。
"""

import math
import re
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import urlsplit

import requests

from router_monitor.logging_utils import EventLogger, noop_event_logger

_DISCORD_WEBHOOK_PATH_RE = re.compile(r"/api/webhooks/[^/\s'\"]+/[^/\s'\"]+")
_MAX_BODY_PREVIEW = 200
MAX_RETRY_AFTER_SECONDS: float = 300.0
MAX_DISCORD_MESSAGE_LENGTH: int = 2000


def _sanitize_text(text: str, webhook_url: str) -> str:
    """任意のテキストから Discord Webhook URL・ID・トークンをマスクして返す。"""
    msg = _DISCORD_WEBHOOK_PATH_RE.sub("/api/webhooks/***/***", text)
    if webhook_url:
        msg = msg.replace(webhook_url, "<redacted>")
        stripped_url = webhook_url.rstrip("/")
        if stripped_url and stripped_url != webhook_url:
            msg = msg.replace(stripped_url, "<redacted>")

        parsed = urlsplit(webhook_url)
        if parsed.path and parsed.path != "/":
            msg = msg.replace(parsed.path, "/<redacted>")
            stripped_path = parsed.path.rstrip("/")
            if stripped_path and stripped_path != "/" and stripped_path != parsed.path:
                msg = msg.replace(stripped_path, "/<redacted>")
        if parsed.query:
            msg = msg.replace(parsed.query, "<redacted>")

    return msg


def _sanitize_error(exc: Exception, webhook_url: str) -> str:
    """例外メッセージから Discord Webhook URL・ID・トークンをマスクして返す。"""
    return f"{type(exc).__name__}: {_sanitize_text(str(exc), webhook_url)}"


def _extract_body_preview(resp: Any, webhook_url: str) -> str:
    """HTTP エラーレスポンス本文の先頭（最大 200 文字・サニタイズ済み）を返す。"""
    raw = getattr(resp, "text", None)
    if not isinstance(raw, str) or not raw:
        return ""
    sanitized = _sanitize_text(raw, webhook_url)
    compact = " ".join(sanitized.split())
    return compact[:_MAX_BODY_PREVIEW]


def _extract_retry_after(resp: Any) -> Optional[str]:
    """HTTP 429 レスポンスの Retry-After ヘッダ値があれば返す。"""
    if getattr(resp, "status_code", None) != 429:
        return None
    headers = getattr(resp, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    for k, v in headers.items():
        if isinstance(k, str) and k.lower() == "retry-after":
            if isinstance(v, (str, int, float)):
                text = str(v).strip()
                if text:
                    return text
    return None


def _parse_retry_after_seconds(resp: Any) -> Optional[float]:
    """HTTP 429 レスポンスの Retry-After ヘッダまたは Discord JSON の retry_after を正の秒数へ変換する。"""
    if getattr(resp, "status_code", None) != 429:
        return None
    raw_header = _extract_retry_after(resp)
    if raw_header is not None:
        try:
            sec = float(raw_header)
            if math.isfinite(sec) and sec > 0:
                return min(sec, MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            try:
                dt = parsedate_to_datetime(raw_header)
                sec = dt.timestamp() - time.time()
                if math.isfinite(sec) and sec > 0:
                    return min(sec, MAX_RETRY_AFTER_SECONDS)
            except (TypeError, ValueError, OverflowError):
                pass
    json_fn = getattr(resp, "json", None)
    if callable(json_fn):
        try:
            body = json_fn()
            if isinstance(body, Mapping):
                val = body.get("retry_after")
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    sec = float(val)
                    if math.isfinite(sec) and sec > 0:
                        return min(sec, MAX_RETRY_AFTER_SECONDS)
        except Exception:
            pass
    return None


class DiscordNotifier:
    def __init__(
        self,
        webhook_url: str,
        timeout_seconds: int = 5,
        logger: Optional[EventLogger] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.webhook_url = webhook_url
        self.timeout = timeout_seconds
        # logger が渡されない場合は共通のノーオプロガーをセット
        self.log: EventLogger = logger or noop_event_logger
        self._session = session if session is not None else requests.Session()
        self._owns_session = session is None
        self.last_permanent_error: bool = False
        self.last_retry_after: Optional[float] = None

    def __repr__(self) -> str:
        host = urlsplit(self.webhook_url).hostname or "<unknown>"
        return f"DiscordNotifier(host={host!r}, timeout={self.timeout})"

    def close(self) -> None:
        """内部で生成した requests.Session をクローズする。"""
        if self._owns_session:
            self._session.close()

    def send(self, message: str) -> bool:
        """
        Discord にメッセージを送信する。

        Returns:
            True  : 送信成功
            False : HTTP エラーまたはネットワークエラー（例外は送出しない）
        """
        self.last_permanent_error = False
        self.last_retry_after = None
        content = message
        if len(content) > MAX_DISCORD_MESSAGE_LENGTH:
            suffix = "\n...(省略)"
            content = content[: MAX_DISCORD_MESSAGE_LENGTH - len(suffix)] + suffix
        try:
            resp = self._session.post(
                self.webhook_url,
                json={"content": content},
                timeout=(min(3, self.timeout), self.timeout),
                allow_redirects=False,
            )
            if not resp.ok or (isinstance(resp.status_code, int) and resp.status_code >= 300):
                if isinstance(resp.status_code, int) and 400 <= resp.status_code < 500 and resp.status_code != 429:
                    self.last_permanent_error = True
                if resp.status_code == 429:
                    self.last_retry_after = _parse_retry_after_seconds(resp)
                fields: dict = {"status_code": resp.status_code}
                body_preview = _extract_body_preview(resp, self.webhook_url)
                if body_preview:
                    fields["response_body"] = body_preview
                retry_after = _extract_retry_after(resp)
                if retry_after is not None:
                    fields["retry_after"] = retry_after
                elif self.last_retry_after is not None:
                    fields["retry_after"] = str(self.last_retry_after)
                self.log("discord_notify_failed", **fields)
                return False
            return True
        except requests.RequestException as exc:
            self.log("discord_notify_failed", error=_sanitize_error(exc, self.webhook_url))
            return False
