"""
WAN グローバル IP（IPv4 / IPv6）取得・変化検知用プローブ。
"""

import concurrent.futures
import ipaddress
import time
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

import requests

from router_monitor.netutil import wan_ip_change_key

__all__ = ["wan_ip_change_key", "parse_wan_ip_response", "fetch_wan_ip", "check_wan_ips"]

_MAX_BODY_BYTES = 4096


def _validate_ip(candidate: str, ip_version: int) -> Optional[str]:
    try:
        if ip_version == 4:
            return str(ipaddress.IPv4Address(candidate))
        if ip_version == 6:
            return str(ipaddress.IPv6Address(candidate))
    except ValueError:
        return None
    return None


def parse_wan_ip_response(body: str, ip_version: int) -> Optional[str]:
    """
    WAN IP 取得レスポンス（プレーンテキストまたは Cloudflare `cdn-cgi/trace` 形式）を解析し、
    `ip_version`（4 または 6）に一致する正規化 IP 文字列を返す。不正なら None。
    """
    if ip_version not in (4, 6) or not isinstance(body, str):
        return None
    stripped = body.strip()
    if not stripped:
        return None

    for line in stripped.splitlines():
        line_s = line.strip()
        if line_s.startswith("ip="):
            parsed = _validate_ip(line_s[3:].strip(), ip_version)
            if parsed is not None:
                return parsed

    first_line = stripped.splitlines()[0].strip()
    return _validate_ip(first_line, ip_version)


def fetch_wan_ip(
    url: str,
    *,
    ip_version: int = 4,
    timeout: float = 5.0,
) -> Tuple[Optional[str], Optional[str]]:
    """指定 URL からグローバル IP を取得し、`(ip_or_none, error_or_none)` を返す。"""
    if ip_version not in (4, 6):
        return None, f"invalid ip_version: {ip_version}"
    if not isinstance(url, str) or not url:
        return None, "invalid URL"
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return None, f"invalid HTTPS URL: {url!r}"

    session = requests.Session()
    try:
        deadline = time.monotonic() + timeout
        with session.get(
            url,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                return None, f"HTTP {resp.status_code}"
            buf = bytearray()
            for chunk in resp.iter_content(chunk_size=1024):
                if time.monotonic() >= deadline:
                    return None, f"timeout after {timeout}s"
                if not chunk:
                    continue
                remaining = _MAX_BODY_BYTES - len(buf)
                if remaining <= 0:
                    break
                buf.extend(chunk[:remaining])
                if len(buf) >= _MAX_BODY_BYTES:
                    break
            text = bytes(buf).decode("utf-8", errors="replace")
            ip_str = parse_wan_ip_response(text, ip_version)
            if ip_str is None:
                return None, f"invalid IPv{ip_version} response"
            return ip_str, None
    except requests.Timeout:
        return None, f"timeout after {timeout}s"
    except Exception as exc:
        return None, str(exc)
    finally:
        session.close()


def check_wan_ips(
    v4_url: Optional[str],
    v6_url: Optional[str],
    *,
    timeout: float = 5.0,
) -> Dict[int, Tuple[Optional[str], Optional[str]]]:
    """有効な IPv4 / IPv6 WAN IP エンドポイントを並列で問い合わせる。"""
    targets: Dict[int, str] = {}
    if v4_url:
        targets[4] = v4_url
    if v6_url:
        targets[6] = v6_url

    if not targets:
        return {}
    if len(targets) == 1:
        ver, url = next(iter(targets.items()))
        return {ver: fetch_wan_ip(url, ip_version=ver, timeout=timeout)}

    results: Dict[int, Tuple[Optional[str], Optional[str]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        future_map = {
            executor.submit(fetch_wan_ip, url, ip_version=ver, timeout=timeout): ver
            for ver, url in targets.items()
        }
        for future, ver in future_map.items():
            results[ver] = future.result()
    return results
