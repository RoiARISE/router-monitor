#!/usr/bin/env python3
"""
公開ステータスページ (Cloudflare Workers) へサニタイズ済みスナップショットを
定期または単発で PUT 送信する CLI / 常駐プッシャー。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import urlparse

import requests

from router_monitor.config import Config, load_config
from router_monitor.dashboard_service import DashboardService
from router_monitor.public_snapshot import (
    DEFAULT_PUSH_INTERVAL_SECONDS,
    assert_snapshot_sanitized,
    build_public_snapshot,
    collect_forbidden_values,
)

MIN_PUSH_INTERVAL_SECONDS = 90
RECOMMENDED_MIN_INTERVAL_SECONDS = 120
MAX_PUSH_INTERVAL_SECONDS = 86_400
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0
_LOCAL_HTTP_ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_BEARER_TOKEN_RE = re.compile(r"(?i)(Bearer\s+)[^\s'\"\\,;]+")
_PLACEHOLDER_PUSH_TOKENS = frozenset(
    {
        "change-me-to-a-long-random-token",
        "replace-with-random-token",
        "change-me",
        "changeme",
        "your-token",
        "your-secret-token",
        "your_token",
    }
)
_MIN_PUSH_TOKEN_LENGTH = 8

_log = logging.getLogger("publish_public_status")


def _sanitize_text(text: str, token: str) -> str:
    """ログ・例外メッセージから認証トークンをマスクして返す。"""
    msg = _BEARER_TOKEN_RE.sub(r"\1<redacted>", text)
    if token:
        msg = msg.replace(token, "<redacted>")
    return msg


def parse_push_interval(
    raw_value: Optional[str],
    *,
    logger: logging.Logger = _log,
) -> int:
    """PUBLIC_STATUS_PUSH_INTERVAL_SECONDS を解釈し、下限(90秒)と推奨値(120秒)を検証する。"""
    if raw_value is None or not str(raw_value).strip():
        return DEFAULT_PUSH_INTERVAL_SECONDS

    try:
        interval = int(str(raw_value).strip())
    except ValueError as exc:
        raise ValueError(
            f"PUBLIC_STATUS_PUSH_INTERVAL_SECONDS は整数である必要があります: {raw_value!r}"
        ) from exc

    if interval <= 0:
        raise ValueError(
            f"PUBLIC_STATUS_PUSH_INTERVAL_SECONDS は正の整数である必要があります: {interval}"
        )

    if interval > MAX_PUSH_INTERVAL_SECONDS:
        raise ValueError(
            f"PUBLIC_STATUS_PUSH_INTERVAL_SECONDS は {MAX_PUSH_INTERVAL_SECONDS} 秒以下である必要があります: {interval}"
        )

    if interval < MIN_PUSH_INTERVAL_SECONDS:
        logger.warning(
            "PUBLIC_STATUS_PUSH_INTERVAL_SECONDS=%d は下限 %d 秒未満のため %d 秒へ切り上げます "
            "(KV 無料枠 1,000 writes/日 保護)",
            interval,
            MIN_PUSH_INTERVAL_SECONDS,
            MIN_PUSH_INTERVAL_SECONDS,
        )
        return MIN_PUSH_INTERVAL_SECONDS

    if interval < RECOMMENDED_MIN_INTERVAL_SECONDS:
        logger.warning(
            "PUBLIC_STATUS_PUSH_INTERVAL_SECONDS=%d 秒は推奨最小値 %d 秒未満です "
            "(KV 無料枠 1,000 writes/日 を超過しないようご注意ください)",
            interval,
            RECOMMENDED_MIN_INTERVAL_SECONDS,
        )

    return interval


def load_push_settings(
    environ: Optional[Mapping[str, str]] = None,
    *,
    require_push_credentials: bool = True,
) -> Tuple[str, str, int]:
    """環境変数から PUSH URL・トークン・送信間隔を読み込む。"""
    env = os.environ if environ is None else environ
    url = (env.get("PUBLIC_STATUS_PUSH_URL") or "").strip()
    token = (env.get("PUBLIC_STATUS_PUSH_TOKEN") or "").strip()
    interval = parse_push_interval(env.get("PUBLIC_STATUS_PUSH_INTERVAL_SECONDS"))

    if require_push_credentials:
        if not url:
            raise ValueError("PUBLIC_STATUS_PUSH_URL が設定されていません")
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not hostname:
            raise ValueError(f"PUBLIC_STATUS_PUSH_URL が不正な URL です: {url!r}")
        if parsed.scheme == "http" and hostname not in _LOCAL_HTTP_ALLOWED_HOSTS:
            raise ValueError(
                "PUBLIC_STATUS_PUSH_URL は localhost / 127.0.0.1 / ::1 以外では "
                f"https スキームが必須です: {url!r}"
            )
        if not token:
            raise ValueError("PUBLIC_STATUS_PUSH_TOKEN が設定されていません")
        if token.lower() in _PLACEHOLDER_PUSH_TOKENS:
            raise ValueError(
                "PUBLIC_STATUS_PUSH_TOKEN がテンプレート（ダミー値）のままです。"
                "openssl rand -hex 32 等で生成したランダムなトークンへ変更してください。"
            )
        if len(token) < _MIN_PUSH_TOKEN_LENGTH:
            raise ValueError(
                f"PUBLIC_STATUS_PUSH_TOKEN が短すぎます（{_MIN_PUSH_TOKEN_LENGTH} 文字以上にしてください）"
            )

    return url, token, interval


def push_snapshot(
    url: str,
    token: str,
    payload_bytes: bytes,
    *,
    timeout_seconds: int = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    put_fn: Optional[Callable[..., requests.Response]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> requests.Response:
    """サニタイズ済み JSON ペイロードを PUT 送信する（一時エラーはリトライ）。"""
    sender = put_fn or requests.put
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {token}",
        "User-Agent": "router-monitor-public-push/1.0",
    }

    last_exc: Optional[Exception] = None
    attempts = max(1, max_retries)
    for attempt in range(1, attempts + 1):
        try:
            resp = sender(
                url,
                data=payload_bytes,
                headers=headers,
                timeout=timeout_seconds,
                allow_redirects=False,
            )
            if 200 <= resp.status_code < 300:
                return resp

            # リダイレクトは Authorization 漏洩防止・設定不備検知のため即時失敗とする
            if 300 <= resp.status_code < 400:
                raise RuntimeError(
                    f"push rejected with unexpected redirect HTTP {resp.status_code}"
                )

            # 4xx（429 Too Many Requests を除く）は設定・ペイロード不備のため即時失敗とする
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                sanitized_body = _sanitize_text(resp.text or "", token)
                body_preview = " ".join(sanitized_body.split())[:200]
                raise RuntimeError(
                    f"push rejected with HTTP {resp.status_code}: {body_preview}"
                )

            last_exc = RuntimeError(f"push failed with HTTP {resp.status_code}")
        except requests.RequestException as exc:
            sanitized_err = _sanitize_text(f"{type(exc).__name__}: {exc}", token)
            last_exc = requests.RequestException(sanitized_err)

        if attempt < attempts:
            delay = backoff_seconds * (2 ** (attempt - 1))
            _log.warning(
                "push attempt %d/%d failed (%s); retrying in %.1fs",
                attempt,
                attempts,
                _sanitize_text(str(last_exc), token),
                delay,
            )
            sleep_fn(delay)

    assert last_exc is not None
    raise last_exc from None


def build_and_serialize_snapshot(
    config_path: str,
    *,
    push_interval_seconds: int,
    config: Optional[Config] = None,
    service: Optional[DashboardService] = None,
    extra_forbidden_values: Optional[list[str]] = None,
) -> Tuple[Dict[str, Any], bytes]:
    """設定を読み込み、公開スナップショットを構築・検証して JSON バイト列を返す。"""
    cfg = config if config is not None else load_config(config_path, "/dev/null", require_secrets=False)
    svc = service or DashboardService(cfg)
    snapshot = build_public_snapshot(
        cfg,
        service=svc,
        push_interval_seconds=push_interval_seconds,
        sanitize=False,
    )

    forbidden = collect_forbidden_values(cfg)
    if extra_forbidden_values:
        forbidden.extend(v for v in extra_forbidden_values if v)
    assert_snapshot_sanitized(snapshot, forbidden_values=forbidden)

    payload_bytes = json.dumps(
        snapshot,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return snapshot, payload_bytes


def _format_dry_run_summary(snapshot: Dict[str, Any], payload_bytes: bytes) -> str:
    st = snapshot.get("status", {})
    hist = snapshot.get("history", {})
    qual = snapshot.get("quality", {})
    return (
        f"[dry-run] schema={snapshot.get('schema_version')} "
        f"bytes={len(payload_bytes)} "
        f"state={st.get('monitor_state')} "
        f"quality_available={qual.get('available')} "
        f"incidents={len(hist.get('recent_incidents', []))} "
        f"reboots={len(hist.get('recent_reboots', []))} "
        f"interval={snapshot.get('push_interval_seconds')}s"
    )


def _run_loop(
    config_path: str,
    url: str,
    token: str,
    interval_seconds: int,
    *,
    stop_event: Optional[threading.Event] = None,
) -> int:
    stop = stop_event or threading.Event()

    def _handle_signal(signum: int, _frame: Any) -> None:
        _log.info("received signal %d, shutting down cleanly", signum)
        stop.set()

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        config = load_config(config_path, "/dev/null", require_secrets=False)
        svc = DashboardService(config)
        _log.info(
            "starting public status push loop (interval=%ds)",
            interval_seconds,
        )
        while not stop.is_set():
            try:
                _, payload_bytes = build_and_serialize_snapshot(
                    config_path,
                    push_interval_seconds=interval_seconds,
                    config=config,
                    service=svc,
                    extra_forbidden_values=[token],
                )
                resp = push_snapshot(url, token, payload_bytes)
                _log.info(
                    "pushed public snapshot (%d bytes, HTTP %d)",
                    len(payload_bytes),
                    resp.status_code,
                )
            except Exception as exc:
                _log.error(
                    "public snapshot push cycle failed: %s",
                    _sanitize_text(str(exc), token),
                )

            if stop.wait(timeout=interval_seconds):
                break
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="router-monitor 公開ステータススナップショット送信ツール",
    )
    parser.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parent / "config.yaml"),
        help="config.yaml のパス (デフォルト: ./config.yaml)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="スナップショット生成・検証のみ行い、標準出力へ JSON を表示（ネットワーク送信なし）",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="1 回だけスナップショットを生成・検証して PUT 送信する",
    )
    mode.add_argument(
        "--loop",
        action="store_true",
        help="PUBLIC_STATUS_PUSH_INTERVAL_SECONDS 間隔で常駐送信する",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="詳細ログを出力する",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    is_dry_run = args.dry_run or (not args.once and not args.loop)
    url, token, interval = load_push_settings(
        require_push_credentials=not is_dry_run,
    )

    if is_dry_run:
        snapshot, payload_bytes = build_and_serialize_snapshot(
            args.config,
            push_interval_seconds=interval,
            extra_forbidden_values=[token] if token else None,
        )
        print(_format_dry_run_summary(snapshot, payload_bytes), file=sys.stderr)
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0

    if args.once:
        _, payload_bytes = build_and_serialize_snapshot(
            args.config,
            push_interval_seconds=interval,
            extra_forbidden_values=[token],
        )
        resp = push_snapshot(url, token, payload_bytes)
        _log.info(
            "pushed public snapshot (%d bytes, HTTP %d)",
            len(payload_bytes),
            resp.status_code,
        )
        return 0

    return _run_loop(args.config, url, token, interval)


if __name__ == "__main__":
    raise SystemExit(main())
