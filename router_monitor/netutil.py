"""ネットワークアドレス・キー正規化など、層を跨いで共有する純粋ユーティリティ。"""

from __future__ import annotations

import ipaddress


def wan_ip_change_key(ip_address: str, ip_version: int) -> str:
    """WAN IP 変化検知用の正規化比較キーを返す。

    IPv6 は RFC 4941 一時アドレスの日次ローテーションで誤検知しないよう `/64` プレフィックス単位で比較する。
    """
    raw = ip_address.strip() if isinstance(ip_address, str) else str(ip_address)
    try:
        if ip_version == 6:
            addr6 = ipaddress.IPv6Address(raw)
            return str(ipaddress.IPv6Network((addr6, 64), strict=False))
        if ip_version == 4:
            return str(ipaddress.IPv4Address(raw))
    except ValueError:
        return raw
    return raw
