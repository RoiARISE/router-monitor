"""
Misskey の notes/create API を使ったノート投稿通知。

Discord 通知と同じ失敗処理の方針：
例外を送出せず、常にログを記録して bool を返す。
これにより、呼び出し元が複数チャンネルにファンアウトする際に
1つの失敗が他をブロックしないようにしている。
"""

import math
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import requests

from router_monitor.logging_utils import EventLogger, noop_event_logger

_MAX_BODY_PREVIEW = 200
MAX_RETRY_AFTER_SECONDS: float = 300.0


def _sanitize_text(text: str, api_token: str) -> str:
    """任意のテキストに Misskey API トークンが含まれていた場合にマスクして返す。"""
    if api_token:
        return text.replace(api_token, "***")
    return text


def _sanitize_error(exc: Exception, api_token: str) -> str:
    """例外メッセージに Misskey API トークンが含まれていた場合にマスクして返す。"""
    return f"{type(exc).__name__}: {_sanitize_text(str(exc), api_token)}"


def _extract_body_preview(resp: Any, api_token: str) -> str:
    """HTTP エラーレスポンス本文の先頭（最大 200 文字・サニタイズ済み）を返す。"""
    raw = getattr(resp, "text", None)
    if not isinstance(raw, str) or not raw:
        return ""
    sanitized = _sanitize_text(raw, api_token)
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
    """HTTP 429 レスポンスの Retry-After ヘッダを正の秒数（上限 MAX_RETRY_AFTER_SECONDS）へ変換する。"""
    if getattr(resp, "status_code", None) != 429:
        return None
    raw_header = _extract_retry_after(resp)
    if raw_header is None:
        return None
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
    return None


class MisskeyNotifier:
    def __init__(
        self,
        instance_url: str,
        api_token: str,
        timeout_seconds: int = 5,
        logger: Optional[EventLogger] = None,
        default_visibility: str = "specified",
        session: Optional[requests.Session] = None,
    ) -> None:
        self.instance_url = instance_url.rstrip("/")
        self.api_token = api_token
        self.timeout = timeout_seconds
        self.default_visibility = default_visibility
        # logger が渡されない場合は共通のノーオプロガーをセット
        self.log: EventLogger = logger or noop_event_logger
        self._session = session if session is not None else requests.Session()
        self._owns_session = session is None
        self.last_permanent_error: bool = False
        self.last_retry_after: Optional[float] = None

    def __repr__(self) -> str:
        return (
            f"MisskeyNotifier(instance_url={self.instance_url!r}, "
            f"visibility={self.default_visibility!r}, timeout={self.timeout})"
        )

    def close(self) -> None:
        """内部で生成した requests.Session をクローズする。"""
        if self._owns_session:
            self._session.close()

    def send(self, message: str, visibility: Optional[str] = None) -> bool:
        """
        Misskey にノートを投稿する。

        Args:
            message    : 投稿テキスト。
            visibility : 公開範囲（"public" / "home" / "followers" / "specified"）。

        Returns:
            True  : 投稿成功
            False : HTTP エラーまたはネットワークエラー（例外は送出しない）
        """
        self.last_permanent_error = False
        self.last_retry_after = None
        vis = visibility if visibility is not None else self.default_visibility
        url = f"{self.instance_url}/api/notes/create"
        text_body = message
        if len(text_body) > 3000:
            suffix = "\n...(省略)"
            text_body = text_body[: 3000 - len(suffix)] + suffix
        try:
            resp = self._session.post(
                url,
                json={
                    "i": self.api_token,
                    "text": text_body,
                    "visibility": vis,
                },
                timeout=(min(3, self.timeout), self.timeout),
                allow_redirects=False,
            )
            if not resp.ok or (isinstance(resp.status_code, int) and resp.status_code >= 300):
                if isinstance(resp.status_code, int) and 400 <= resp.status_code < 500 and resp.status_code != 429:
                    self.last_permanent_error = True
                if resp.status_code == 429:
                    self.last_retry_after = _parse_retry_after_seconds(resp)
                fields: dict = {"status_code": resp.status_code}
                body_preview = _extract_body_preview(resp, self.api_token)
                if body_preview:
                    fields["response_body"] = body_preview
                retry_after = _extract_retry_after(resp)
                if retry_after is not None:
                    fields["retry_after"] = retry_after
                self.log("misskey_notify_failed", **fields)
                return False
            return True
        except requests.RequestException as exc:
            self.log("misskey_notify_failed", error=_sanitize_error(exc, self.api_token))
            return False
