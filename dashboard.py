"""
router-monitor Web ダッシュボード

ブラウザから http://localhost:8088 でアクセスできます。
Web サーバー部分は Python 標準ライブラリのみで動作します（設定読み込みに requirements.txt の依存パッケージを使用）。

使い方:
  python3 dashboard.py                  # ポート 8088 で起動 (127.0.0.1)
  python3 dashboard.py --port 9000      # ポート変更
  python3 dashboard.py --config path/to/config.yaml
  DASHBOARD_AUTH_TOKEN=secret python3 dashboard.py --host 0.0.0.0
"""

from __future__ import annotations

import argparse
import base64
import binascii
import gzip
import hmac
import ipaddress
import json
import logging
import os
import socket
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Type, cast
from urllib.parse import parse_qs, urlparse

from router_monitor.cli_utils import add_config_args
from router_monitor.config import Config, load_config
from router_monitor.dashboard_service import (
    DEFAULT_CACHE_MAX_BYTES,
    DEFAULT_CACHE_SIZE,
    DEFAULT_EVENTS_LIMIT,
    DEFAULT_INCIDENTS_LIMIT,
    DEFAULT_REBOOTS_LIMIT,
    DEFAULT_WAN_IP_LIMIT,
    MAX_EVENTS_LIMIT,
    MAX_EVENTS_SCAN,
    MAX_FILTER_LEN,
    MAX_REBOOTS_LIMIT,
    VALID_EVENT_MODES,
    BoundedLRUCache,
    DashboardService,
    ServiceResponse,
    ServiceValidationError,
    build_meta_payload,
    compute_etag,
)

logger = logging.getLogger("router_monitor.dashboard")

DEFAULT_MAX_CONCURRENT = 16
_PLACEHOLDER_BASIC_AUTH_PASSWORDS = frozenset(
    {
        "change-me-to-a-long-random-password",
        "change-me",
        "changeme",
        "your-password",
        "your_password",
        "password",
    }
)
_PLACEHOLDER_AUTH_TOKENS = frozenset(
    {
        "your-secret",
        "your-secret-token",
        "change-me",
        "changeme",
        "change-me-to-a-long-random-token",
    }
)
WEB_DIR = Path(__file__).resolve().parent / "router_monitor" / "web"
TEMPLATE_PATH = WEB_DIR / "index.html"

STATIC_ASSETS: Dict[str, Tuple[Path, str]] = {
    "/static/styles.css": (WEB_DIR / "styles.css", "text/css; charset=utf-8"),
    "/static/app.js": (WEB_DIR / "app.js", "application/javascript; charset=utf-8"),
}

CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "object-src 'none'; "
    "frame-ancestors 'none'"
)

MIN_DASHBOARD_PASSWORD_LENGTH = 8
MIN_DASHBOARD_TOKEN_LENGTH = 8
AUTH_FAILURE_WINDOW_SECONDS = 60.0
AUTH_FAILURE_MAX_ATTEMPTS = 20

_UNSET = object()
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "*"})

__all__ = [
    "BoundedLRUCache",
    "CSP_POLICY",
    "DEFAULT_CACHE_MAX_BYTES",
    "DEFAULT_CACHE_SIZE",
    "DEFAULT_EVENTS_LIMIT",
    "DEFAULT_MAX_CONCURRENT",
    "DEFAULT_REBOOTS_LIMIT",
    "DashboardHandler",
    "DashboardServer",
    "DashboardService",
    "MAX_EVENTS_LIMIT",
    "MAX_EVENTS_SCAN",
    "MAX_FILTER_LEN",
    "MAX_REBOOTS_LIMIT",
    "STATIC_ASSETS",
    "ServiceResponse",
    "ServiceValidationError",
    "TEMPLATE_PATH",
    "VALID_EVENT_MODES",
    "WEB_DIR",
    "build_allowed_hosts",
    "create_server",
    "is_host_allowed",
    "is_loopback_host",
    "main",
    "parse_host_header",
    "render_html",
    "resolve_auth_config",
    "safe_json_for_html",
    "verify_authorization",
]


def safe_json_for_html(obj: Any) -> str:
    """HTML の <script type="application/json"> 内に安全に埋め込める JSON 文字列を返す。"""
    raw = json.dumps(obj, ensure_ascii=False, default=str)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_html(meta: Optional[Dict[str, Any]] = None) -> str:
    """HTML テンプレートを読み込み、application/json データブロックとしてメタデータを安全に埋め込む。"""
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    payload = meta if meta is not None else build_meta_payload()
    return template.replace("__DASHBOARD_META__", safe_json_for_html(payload))


def _strip_ipv6_brackets(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def is_loopback_host(host: str) -> bool:
    """バインド先ホストがループバックアドレス / localhost かどうか判定する。"""
    normalized = _strip_ipv6_brackets((host or "").strip()).lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def parse_host_header(host_header: Optional[str]) -> Optional[str]:
    """HTTP Host ヘッダを検証・パースし、正規化済みホスト名/IP（小文字・ポート/角括弧なし）を返す。"""
    if not host_header or not isinstance(host_header, str):
        return None
    raw = host_header.strip()
    if not raw or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    if "@" in raw or "/" in raw or "\\" in raw:
        return None

    host_part = ""
    port_part = ""
    if raw.startswith("["):
        end_idx = raw.find("]")
        if end_idx == -1:
            return None
        host_part = raw[1:end_idx]
        rest = raw[end_idx + 1:]
        if rest:
            if not rest.startswith(":"):
                return None
            port_part = rest[1:]
        try:
            ipaddress.IPv6Address(host_part)
        except ValueError:
            return None
    else:
        if raw.count(":") > 1:
            return None
        if ":" in raw:
            host_part, port_part = raw.split(":", 1)
        else:
            host_part = raw

    if not host_part:
        return None
    if port_part:
        if not port_part.isdigit():
            return None
        port_num = int(port_part)
        if port_num < 1 or port_num > 65535:
            return None

    return host_part.rstrip(".").lower()


def _parse_allowed_hosts_env(raw: str) -> Set[str]:
    hosts: Set[str] = set()
    for part in raw.split(","):
        parsed = parse_host_header(part.strip())
        if parsed:
            hosts.add(parsed)
    return hosts


def _collect_local_hostnames() -> Set[str]:
    names: Set[str] = set()
    for fn in (socket.gethostname, socket.getfqdn):
        try:
            name = fn()
            if name:
                norm = name.strip().rstrip(".").lower()
                if norm:
                    names.add(norm)
                    if "." not in norm:
                        names.add(f"{norm}.local")
        except OSError:
            pass
    return names


def build_allowed_hosts(
    bind_host: str,
    explicit_allowed_hosts: Optional[Iterable[str]] = None,
) -> Tuple[Set[str], bool]:
    """
    バインド先に応じた Host ヘッダ許可リストと、LAN/プライベート IP リテラル許可フラグを返す。
    DNS Rebinding 攻撃では攻撃者ドメイン名が Host ヘッダに送られるため、未許可ドメインを確実に拒否する。
    """
    explicit: Set[str] = set()
    if explicit_allowed_hosts is not None:
        for item in explicit_allowed_hosts:
            parsed = parse_host_header(str(item))
            if parsed:
                explicit.add(parsed)

    bind_norm = _strip_ipv6_brackets((bind_host or "").strip()).rstrip(".").lower()

    if is_loopback_host(bind_norm):
        allowed = set(_LOOPBACK_HOSTS)
        if bind_norm:
            allowed.add(bind_norm)
        allowed.update(explicit)
        return allowed, False

    if explicit:
        allowed = set(explicit)
        allowed.update(_LOOPBACK_HOSTS)
        if bind_norm and bind_norm not in _WILDCARD_HOSTS:
            allowed.add(bind_norm)
        return allowed, False

    if bind_norm in _WILDCARD_HOSTS:
        allowed = set(_LOOPBACK_HOSTS)
        allowed.update(_collect_local_hostnames())
        return allowed, True

    allowed = set(_LOOPBACK_HOSTS)
    allowed.add(bind_norm)
    return allowed, False


def is_host_allowed(
    host_header: Optional[str],
    allowed_hosts: Set[str],
    allow_private_ip_literals: bool = False,
) -> bool:
    parsed = parse_host_header(host_header)
    if parsed is None:
        return False
    if parsed in allowed_hosts:
        return True
    if allow_private_ip_literals:
        try:
            ip_obj = ipaddress.ip_address(parsed)
            if ip_obj.is_loopback or ip_obj.is_private or ip_obj.is_link_local:
                return True
        except ValueError:
            pass
    return False


def resolve_auth_config(
    host: str,
    *,
    basic_auth: Any = _UNSET,
    auth_token: Any = _UNSET,
    allow_insecure_no_auth: bool = False,
    require_auth: bool = False,
) -> Tuple[Optional[str], Optional[str]]:
    """
    認証設定を解決・検証する。
    - ループバックバインド時は既定無認証（環境変数設定時、または require_auth=True /
      DASHBOARD_REQUIRE_AUTH=1 指定時は認証必須）。
    - 非ループバックバインド時は DASHBOARD_BASIC_AUTH または DASHBOARD_AUTH_TOKEN が必須。
      未設定時は allow_insecure_no_auth=True でない限り ValueError を送出する。
    """
    raw_basic = os.environ.get("DASHBOARD_BASIC_AUTH", "") if basic_auth is _UNSET else (basic_auth or "")
    raw_token = os.environ.get("DASHBOARD_AUTH_TOKEN", "") if auth_token is _UNSET else (auth_token or "")
    env_require_auth = os.environ.get("DASHBOARD_REQUIRE_AUTH", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    effective_require_auth = bool(require_auth or env_require_auth)

    basic_val: Optional[str] = raw_basic if raw_basic else None
    token_val: Optional[str] = raw_token.strip() if raw_token and raw_token.strip() else None

    if basic_val is not None:
        user, sep, pwd = basic_val.partition(":")
        if sep != ":" or not user or not pwd:
            raise ValueError(
                "DASHBOARD_BASIC_AUTH は 'user:pass' 形式（ユーザー名・パスワードともに空不可）で指定してください"
            )
        if pwd.strip().lower() in _PLACEHOLDER_BASIC_AUTH_PASSWORDS:
            raise ValueError(
                "DASHBOARD_BASIC_AUTH にテンプレート／ダミーのパスワードは使用できません。"
                "ランダムなパスワードへ変更してください。"
            )
        if len(pwd) < MIN_DASHBOARD_PASSWORD_LENGTH:
            raise ValueError(
                f"DASHBOARD_BASIC_AUTH のパスワードは {MIN_DASHBOARD_PASSWORD_LENGTH} 文字以上で指定してください。"
            )

    if token_val is not None:
        if token_val.lower() in _PLACEHOLDER_AUTH_TOKENS:
            raise ValueError(
                "DASHBOARD_AUTH_TOKEN にテンプレート／ダミーのトークンは使用できません。"
                "ランダムなトークンへ変更してください。"
            )
        if len(token_val) < MIN_DASHBOARD_TOKEN_LENGTH:
            raise ValueError(
                f"DASHBOARD_AUTH_TOKEN は {MIN_DASHBOARD_TOKEN_LENGTH} 文字以上で指定してください。"
            )

    if effective_require_auth and basic_val is None and token_val is None:
        raise ValueError(
            "認証必須モード (--require-auth / DASHBOARD_REQUIRE_AUTH=1) が有効ですが、"
            "DASHBOARD_BASIC_AUTH または DASHBOARD_AUTH_TOKEN が設定されていません。"
        )

    if not is_loopback_host(host) and basic_val is None and token_val is None:
        if allow_insecure_no_auth:
            logger.warning(
                "非ループバック (%s) で無認証起動します (--allow-insecure-no-auth 指定)。LAN 内以外へ公開しないでください。",
                host,
            )
        else:
            raise ValueError(
                f"非ループバックホスト ({host}) で起動するには認証設定が必要です。"
                "環境変数 DASHBOARD_BASIC_AUTH ('user:pass') または DASHBOARD_AUTH_TOKEN を設定するか、"
                "リスクを理解した上で --allow-insecure-no-auth を指定してください。"
            )

    return basic_val, token_val


def verify_authorization(
    auth_header: Optional[str],
    *,
    basic_auth: Optional[str],
    auth_token: Optional[str],
) -> bool:
    """Authorization ヘッダをタイミング安全 (hmac.compare_digest) に検証する。"""
    if basic_auth is None and auth_token is None:
        return True
    if not auth_header or not isinstance(auth_header, str):
        return False

    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2:
        return False
    scheme, credential = parts[0].lower(), parts[1].strip()
    if not credential:
        return False

    if scheme == "basic" and basic_auth is not None:
        try:
            decoded = base64.b64decode(credential.encode("ascii"), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return False
        return hmac.compare_digest(decoded.encode("utf-8"), basic_auth.encode("utf-8"))

    if scheme == "bearer" and auth_token is not None:
        return hmac.compare_digest(credential.encode("utf-8"), auth_token.encode("utf-8"))

    return False


def _etag_matches(if_none_match: Optional[str], current_etag: str) -> bool:
    if not if_none_match:
        return False

    def _norm(tag: str) -> str:
        t = tag.strip()
        if t.startswith("W/"):
            t = t[2:].strip()
        return t

    target = _norm(current_etag)
    for part in if_none_match.split(","):
        candidate = part.strip()
        if candidate == "*":
            return True
        if _norm(candidate) == target:
            return True
    return False


def _accepts_gzip(accept_encoding: Optional[str]) -> bool:
    if not accept_encoding:
        return False
    for raw_part in accept_encoding.split(","):
        part = raw_part.strip().lower()
        if not part:
            continue
        encoding, *params = [p.strip() for p in part.split(";")]
        if encoding != "gzip":
            continue
        q_val = 1.0
        for param in params:
            if param.startswith("q="):
                try:
                    q_val = float(param[2:])
                except ValueError:
                    q_val = 0.0
        if q_val > 0.0:
            return True
    return False


class DashboardServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        RequestHandlerClass: Type[BaseHTTPRequestHandler],
        config: Config,
        *,
        basic_auth: Optional[str] = None,
        auth_token: Optional[str] = None,
        allowed_hosts: Optional[Set[str]] = None,
        allow_private_ip_literals: bool = False,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        max_connections: Optional[int] = None,
        cache_size: int = DEFAULT_CACHE_SIZE,
        cache_max_bytes: Optional[int] = DEFAULT_CACHE_MAX_BYTES,
        service: Optional[DashboardService] = None,
    ) -> None:
        host_str = _strip_ipv6_brackets(server_address[0]) if server_address and server_address[0] else ""
        try:
            if isinstance(ipaddress.ip_address(host_str), ipaddress.IPv6Address):
                self.address_family = socket.AF_INET6
                server_address = (host_str, server_address[1])
        except ValueError:
            pass

        self.config = config
        self.service = service or DashboardService(
            config,
            cache_size=cache_size,
            cache_max_bytes=cache_max_bytes,
            cache_data=False,
        )
        self.cache = self.service.cache
        self.basic_auth = basic_auth
        self.auth_token = auth_token
        self.max_concurrent = max(1, max_concurrent)
        self._concurrency_sem = threading.BoundedSemaphore(self.max_concurrent)
        default_max_conn = max(32, self.max_concurrent * 2)
        self.max_connections = max(
            1, default_max_conn if max_connections is None else max_connections
        )
        self._connection_sem = threading.BoundedSemaphore(self.max_connections)
        self._auth_fail_lock = threading.Lock()
        self._auth_failures: Dict[str, List[float]] = {}

        if allowed_hosts is None:
            bind_host = server_address[0] if server_address else "127.0.0.1"
            self.allowed_hosts, self.allow_private_ip_literals = build_allowed_hosts(bind_host)
        else:
            self.allowed_hosts = set(allowed_hosts)
            self.allow_private_ip_literals = allow_private_ip_literals

        self._asset_lock = threading.Lock()
        self._html_fingerprint: Tuple[int, int] = self._stat_fingerprint(TEMPLATE_PATH)
        self.html_bytes = render_html(self.service.get_meta().data).encode("utf-8")
        self.html_etag = compute_etag(self.html_bytes)

        self.static_assets: Dict[str, Tuple[bytes, str, str]] = {}
        self._static_fingerprints: Dict[str, Tuple[int, int]] = {}
        for route, (asset_path, content_type) in STATIC_ASSETS.items():
            fp = self._stat_fingerprint(asset_path)
            raw_bytes = asset_path.read_bytes()
            self.static_assets[route] = (raw_bytes, content_type, compute_etag(raw_bytes))
            self._static_fingerprints[route] = fp

        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._connection_sem.acquire(blocking=False):
            logger.warning(
                "Connection limit reached (%d), rejecting connection from %s",
                self.max_connections,
                client_address[0] if client_address else "unknown",
            )
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._connection_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_sem.release()

    def is_auth_rate_limited(self, client_ip: str) -> bool:
        """直近ウィンドウ内の認証失敗回数が上限に達しているか判定する。"""
        now = time.monotonic()
        cutoff = now - AUTH_FAILURE_WINDOW_SECONDS
        with self._auth_fail_lock:
            stamps = [t for t in self._auth_failures.get(client_ip, []) if t > cutoff]
            if stamps:
                self._auth_failures[client_ip] = stamps
            else:
                self._auth_failures.pop(client_ip, None)
            return len(stamps) >= AUTH_FAILURE_MAX_ATTEMPTS

    def record_auth_failure(self, client_ip: str) -> None:
        """認証失敗を記録する（メモリ肥大化防止のため最大 1024 IP を保持）。"""
        now = time.monotonic()
        cutoff = now - AUTH_FAILURE_WINDOW_SECONDS
        with self._auth_fail_lock:
            if len(self._auth_failures) >= 1024 and client_ip not in self._auth_failures:
                stale_ips = [
                    ip for ip, ts_list in self._auth_failures.items()
                    if not any(t > cutoff for t in ts_list)
                ]
                for ip in stale_ips:
                    self._auth_failures.pop(ip, None)
                if len(self._auth_failures) >= 1024:
                    self._auth_failures.pop(next(iter(self._auth_failures)), None)
            stamps = [t for t in self._auth_failures.get(client_ip, []) if t > cutoff]
            stamps.append(now)
            self._auth_failures[client_ip] = stamps

    def clear_auth_failures(self, client_ip: str) -> None:
        with self._auth_fail_lock:
            self._auth_failures.pop(client_ip, None)

    @staticmethod
    def _stat_fingerprint(path: Path) -> Tuple[int, int]:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)

    def get_html(self) -> Tuple[bytes, str]:
        with self._asset_lock:
            try:
                fp = self._stat_fingerprint(TEMPLATE_PATH)
                if fp != self._html_fingerprint:
                    fresh_bytes = render_html(self.service.get_meta().data).encode("utf-8")
                    fresh_etag = compute_etag(fresh_bytes)
                    self.html_bytes = fresh_bytes
                    self.html_etag = fresh_etag
                    self._html_fingerprint = fp
            except OSError as exc:
                logger.warning(
                    "Failed to reload HTML template %s; using cached copy: %s",
                    TEMPLATE_PATH,
                    exc,
                )
            return self.html_bytes, self.html_etag

    def get_static_asset(self, route: str) -> Optional[Tuple[bytes, str, str]]:
        entry = STATIC_ASSETS.get(route)
        if entry is None:
            return None
        asset_path, content_type = entry
        with self._asset_lock:
            cached = self.static_assets.get(route)
            try:
                fp = self._stat_fingerprint(asset_path)
                if cached is None or fp != self._static_fingerprints.get(route):
                    raw_bytes = asset_path.read_bytes()
                    fresh = (raw_bytes, content_type, compute_etag(raw_bytes))
                    self.static_assets[route] = fresh
                    self._static_fingerprints[route] = fp
                    return fresh
            except OSError as exc:
                logger.warning(
                    "Failed to reload static asset %s; using cached copy: %s",
                    asset_path,
                    exc,
                )
            return cached


class DashboardHandler(BaseHTTPRequestHandler):
    timeout = 10
    protocol_version = "HTTP/1.1"
    server_version = "router-monitor"
    sys_version = ""
    _idle_keepalive: bool = False
    _head_only: bool = False

    def setup(self) -> None:
        self._idle_keepalive = False
        self._head_only = False
        super().setup()

    def parse_request(self) -> bool:
        self._idle_keepalive = False
        return super().parse_request()

    def handle_one_request(self) -> None:
        super().handle_one_request()
        self._idle_keepalive = not self.close_connection

    def do_GET(self) -> None:
        self._handle_request(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_request(head_only=True)

    def _handle_request(self, *, head_only: bool) -> None:
        self._head_only = head_only
        srv = cast(DashboardServer, self.server)
        acquired = srv._concurrency_sem.acquire(blocking=False)
        if not acquired:
            self.close_connection = True
            logger.warning("Concurrency limit reached (%d), returning 503", srv.max_concurrent)
            try:
                self._send_json(
                    {"error": "service temporarily unavailable"},
                    status=503,
                    extra_headers={"Retry-After": "1", "Connection": "close"},
                    enable_compression=False,
                )
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                logger.debug("Client connection closed while sending 503 for %s", self.path)
            return

        try:
            # HTTP/1.1 Keep-Alive 下でのリクエストスマグリング防止: GET/HEAD のボディ付きリクエストを拒否して切断
            has_te = self.headers.get("Transfer-Encoding") is not None
            raw_cl = self.headers.get("Content-Length")
            has_nonzero_cl = False
            if raw_cl is not None:
                cl_str = raw_cl.strip()
                if not cl_str.isdigit() or int(cl_str) > 0:
                    has_nonzero_cl = True
            if has_te or has_nonzero_cl:
                self.close_connection = True
                logger.warning("Rejected GET/HEAD request with body headers on %s", self.path)
                self._send_json(
                    {"error": "request body not allowed for GET/HEAD"},
                    status=400,
                    extra_headers={"Connection": "close"},
                    enable_compression=False,
                )
                return

            host_header = self.headers.get("Host")
            if not is_host_allowed(
                host_header,
                srv.allowed_hosts,
                allow_private_ip_literals=srv.allow_private_ip_literals,
            ):
                self.close_connection = True
                logger.warning("Rejected request with disallowed Host header: %r", host_header)
                self._send_json(
                    {"error": "forbidden host"},
                    status=403,
                    extra_headers={"Connection": "close"},
                    enable_compression=False,
                )
                return

            client_ip = str(self.client_address[0]) if self.client_address else "unknown"
            auth_required = srv.basic_auth is not None or srv.auth_token is not None
            auth_header = self.headers.get("Authorization")
            # 先に定数時間認証を評価し、正規資格情報を持つユーザーはリバースプロキシ経由の共有 IP でも
            # 第三者の誤認証による 429 で締め出されないようにする（かつ認証成功で失敗履歴をリセットしない）。
            if not verify_authorization(
                auth_header,
                basic_auth=srv.basic_auth,
                auth_token=srv.auth_token,
            ):
                self.close_connection = True
                www_auth = (
                    'Basic realm="Router Monitor"'
                    if srv.basic_auth is not None
                    else 'Bearer realm="Router Monitor"'
                )
                # Authorization ヘッダ未指定（初回ブラウザチャレンジ）は失敗加算せず常に 401 を返す
                has_presented_cred = bool(auth_header and auth_header.strip())
                if auth_required and has_presented_cred:
                    if srv.is_auth_rate_limited(client_ip):
                        logger.warning("Auth rate limit exceeded from %s on %s", client_ip, self.path)
                        self._send_json(
                            {"error": "too many authentication failures"},
                            status=429,
                            extra_headers={
                                "Retry-After": str(int(AUTH_FAILURE_WINDOW_SECONDS)),
                                "Connection": "close",
                            },
                            enable_compression=False,
                        )
                        return
                    srv.record_auth_failure(client_ip)
                    if srv.is_auth_rate_limited(client_ip):
                        logger.warning("Auth rate limit reached from %s on %s", client_ip, self.path)
                        self._send_json(
                            {"error": "too many authentication failures"},
                            status=429,
                            extra_headers={
                                "Retry-After": str(int(AUTH_FAILURE_WINDOW_SECONDS)),
                                "Connection": "close",
                            },
                            enable_compression=False,
                        )
                        return
                logger.warning("Unauthorized access attempt from %s to %s", client_ip, self.path)
                self._send_json(
                    {"error": "unauthorized"},
                    status=401,
                    extra_headers={
                        "WWW-Authenticate": www_auth,
                        "Connection": "close",
                    },
                    enable_compression=False,
                )
                return

            self._dispatch_get(srv)
        except ServiceValidationError as exc:
            self._send_json({"error": str(exc)}, status=400, enable_compression=False)
        except sqlite3.OperationalError as exc:
            logger.warning("SQLite temporarily unavailable while handling %s: %s", self.path, exc)
            self._send_json(
                {"error": "database temporarily unavailable"},
                status=503,
                extra_headers={"Retry-After": "2"},
                enable_compression=False,
            )
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            logger.debug("Client connection closed while handling %s", self.path)
        except Exception:
            logger.exception(
                "Unhandled exception while handling %s %s",
                "HEAD" if head_only else "GET",
                self.path,
            )
            try:
                self._send_json(
                    {"error": "internal server error"},
                    status=500,
                    enable_compression=False,
                )
            except OSError:
                pass
        finally:
            srv._concurrency_sem.release()

    def _dispatch_get(self, srv: DashboardServer) -> None:
        parsed = urlparse(self.path)
        try:
            qs = parse_qs(parsed.query, max_num_fields=64)
        except ValueError as exc:
            raise ServiceValidationError("too many query parameters") from exc
        path = parsed.path

        if path == "/":
            html_bytes, html_etag = srv.get_html()
            self._send_bytes(
                html_bytes,
                content_type="text/html; charset=utf-8",
                status=200,
                cache_control="no-cache",
                etag=html_etag,
            )
        elif path in STATIC_ASSETS:
            asset = srv.get_static_asset(path)
            if asset is None:
                self._send_json({"error": "not found"}, status=404, enable_compression=False)
                return
            asset_bytes, content_type, etag = asset
            self._send_bytes(
                asset_bytes,
                content_type=content_type,
                status=200,
                cache_control="no-cache",
                etag=etag,
            )
        elif path == "/api/meta":
            self._send_service_response(srv.service.get_meta())
        elif path == "/api/summary":
            raw_date = qs.get("date", [""])[0]
            self._send_service_response(srv.service.get_summary(raw_date=raw_date or None))
        elif path == "/api/events":
            raw_limit = qs.get("limit", [str(DEFAULT_EVENTS_LIMIT)])[0]
            raw_mode = qs.get("mode", [""])[0]
            include_ping = qs["include_ping"][0] if "include_ping" in qs else None
            event_filter = qs.get("event", [""])[0]
            q_filter = qs.get("q", [""])[0]
            self._send_service_response(
                srv.service.get_events(
                    raw_limit=raw_limit,
                    raw_mode=raw_mode or None,
                    include_ping=include_ping,
                    event_filter=event_filter,
                    q_filter=q_filter,
                )
            )
        elif path == "/api/reboots":
            raw_limit = qs.get("limit", [str(DEFAULT_REBOOTS_LIMIT)])[0]
            self._send_service_response(srv.service.get_reboots(raw_limit=raw_limit))
        elif path == "/api/quality/overview":
            self._send_service_response(srv.service.get_quality_overview())
        elif path == "/api/quality/timeseries":
            probe = qs.get("probe", [""])[0]
            range_str = qs.get("range", ["24h"])[0]
            self._send_service_response(
                srv.service.get_quality_timeseries(probe=probe, range_str=range_str or "24h")
            )
        elif path == "/api/incidents":
            raw_limit = qs.get("limit", [str(DEFAULT_INCIDENTS_LIMIT)])[0]
            self._send_service_response(srv.service.get_incidents(raw_limit=raw_limit))
        elif path == "/api/wan-ip":
            raw_limit = qs.get("limit", [str(DEFAULT_WAN_IP_LIMIT)])[0]
            self._send_service_response(srv.service.get_wan_ip(raw_limit=raw_limit))
        else:
            self._send_json({"error": "not found"}, status=404, enable_compression=False)

    def _send_service_response(self, resp: ServiceResponse) -> None:
        self._send_bytes(
            resp.payload_bytes,
            content_type="application/json; charset=utf-8",
            status=200,
            cache_control="no-store",
            etag=resp.etag,
            extra_headers=resp.extra_headers or None,
        )

    def send_error(
        self,
        code: int,
        message: Optional[str] = None,
        explain: Optional[str] = None,
    ) -> None:
        """501 等の標準エラー応答にもセキュリティヘッダを付与し Keep-Alive を閉じる。"""
        self.close_connection = True
        self._send_json(
            {"error": message or "request error"},
            status=code,
            extra_headers={"Connection": "close"},
            enable_compression=False,
        )

    def _send_security_headers(self, *, cache_control: Optional[str]) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP_POLICY)
        if cache_control:
            self.send_header("Cache-Control", cache_control)

    def _send_json(
        self,
        obj: Any,
        *,
        status: int = 200,
        etag: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        enable_compression: bool = True,
    ) -> None:
        data = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(
            data,
            content_type="application/json; charset=utf-8",
            status=status,
            cache_control="no-store",
            etag=etag,
            extra_headers=extra_headers,
            enable_compression=enable_compression,
        )

    def _should_send_keep_alive(self, extra_headers: Optional[Dict[str, str]]) -> bool:
        if self.close_connection or self.request_version != "HTTP/1.1":
            return False
        if self.timeout is None or self.timeout <= 0:
            return False
        if extra_headers:
            for k, v in extra_headers.items():
                if k.lower() == "connection" and "close" in v.lower():
                    return False
        return True

    def _send_bytes(
        self,
        data: bytes,
        *,
        content_type: str,
        status: int = 200,
        cache_control: Optional[str] = None,
        etag: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        enable_compression: bool = True,
    ) -> None:
        send_keep_alive = self._should_send_keep_alive(extra_headers)

        if status == 200 and etag and _etag_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self._send_security_headers(cache_control=cache_control)
            self.send_header("ETag", etag)
            self.send_header("Vary", "Accept-Encoding")
            if send_keep_alive and self.timeout is not None:
                self.send_header("Keep-Alive", f"timeout={max(1, int(self.timeout))}")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        body = data
        use_gzip = enable_compression and _accepts_gzip(self.headers.get("Accept-Encoding"))
        if use_gzip:
            body = gzip.compress(data, compresslevel=6)

        self.send_response(status)
        self._send_security_headers(cache_control=cache_control)
        self.send_header("Content-Type", content_type)
        if etag:
            self.send_header("ETag", etag)
        if enable_compression:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if send_keep_alive and self.timeout is not None:
            self.send_header("Keep-Alive", f"timeout={max(1, int(self.timeout))}")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not self._head_only:
            self.wfile.write(body)

    def log_error(self, format: str, *args: Any) -> None:
        is_timeout = (
            any(isinstance(a, TimeoutError) for a in args)
            or "Request timed out" in format
        )
        if self._idle_keepalive and is_timeout:
            logger.debug("%s - %s", self.address_string(), format % args)
            return
        self.log_message(format, *args)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        try:
            status_int = int(code)
        except (TypeError, ValueError):
            status_int = 0

        if status_int >= 500:
            logger.error('%s "%s" %s %s', self.address_string(), self.requestline, code, size)
        elif status_int >= 400:
            logger.warning('%s "%s" %s %s', self.address_string(), self.requestline, code, size)
        else:
            logger.debug('%s "%s" %s %s', self.address_string(), self.requestline, code, size)

    def log_message(self, format: str, *args: Any) -> None:
        logger.warning("%s - %s", self.address_string(), format % args)


def create_server(
    host: str,
    port: int,
    config: Config,
    *,
    basic_auth: Any = _UNSET,
    auth_token: Any = _UNSET,
    allow_insecure_no_auth: bool = False,
    require_auth: bool = False,
    allowed_hosts: Any = _UNSET,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    cache_size: int = DEFAULT_CACHE_SIZE,
    cache_max_bytes: Optional[int] = DEFAULT_CACHE_MAX_BYTES,
    service: Optional[DashboardService] = None,
) -> DashboardServer:
    resolved_basic, resolved_token = resolve_auth_config(
        host,
        basic_auth=basic_auth,
        auth_token=auth_token,
        allow_insecure_no_auth=allow_insecure_no_auth,
        require_auth=require_auth,
    )

    explicit_hosts: Optional[Iterable[str]]
    if allowed_hosts is _UNSET:
        env_hosts = os.environ.get("DASHBOARD_ALLOWED_HOSTS", "").strip()
        explicit_hosts = _parse_allowed_hosts_env(env_hosts) if env_hosts else None
    else:
        explicit_hosts = allowed_hosts

    computed_allowed_hosts, allow_private_ips = build_allowed_hosts(host, explicit_hosts)
    return DashboardServer(
        (host, port),
        DashboardHandler,
        config,
        basic_auth=resolved_basic,
        auth_token=resolved_token,
        allowed_hosts=computed_allowed_hosts,
        allow_private_ip_literals=allow_private_ips,
        max_concurrent=max_concurrent,
        cache_size=cache_size,
        cache_max_bytes=cache_max_bytes,
        service=service,
    )


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="router-monitor Web ダッシュボード")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="バインドするホスト名/IP (デフォルト: 127.0.0.1、LAN公開時は 0.0.0.0 + 認証必須)",
    )
    parser.add_argument("--port", type=int, default=8088)
    parser.add_argument(
        "--allow-insecure-no-auth",
        action="store_true",
        help="非ループバックバインド時に認証なしでの起動を明示的に許可する（非推奨）",
    )
    parser.add_argument(
        "--require-auth",
        action="store_true",
        help="ループバックバインド時でも DASHBOARD_BASIC_AUTH / DASHBOARD_AUTH_TOKEN を必須化する（外部プロキシ向け）",
    )
    add_config_args(parser)
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config, args.env, require_secrets=False)
    except (ValueError, FileNotFoundError) as e:
        print(f"設定読み込みエラー: {e}", file=sys.stderr)
        return 1

    try:
        server = create_server(
            args.host,
            args.port,
            config,
            allow_insecure_no_auth=args.allow_insecure_no_auth,
            require_auth=args.require_auth,
        )
    except (ValueError, OSError) as e:
        print(f"起動エラー: {e}", file=sys.stderr)
        return 1

    auth_mode = (
        "有効"
        if (server.basic_auth is not None or server.auth_token is not None)
        else "無効"
    )
    logger.info("Dashboard server started on %s:%s (auth=%s)", args.host, args.port, auth_mode)

    host_display = "localhost" if args.host == "127.0.0.1" else args.host
    print(f"Dashboard: http://{host_display}:{args.port} (認証: {auth_mode})")
    print("終了: Ctrl+C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
