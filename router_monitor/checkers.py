"""
監視ループで使用するネットワーク疎通確認関数。

ping() はシステムの `ping` コマンドを使用する（Linux では root 不要）。
arp_check() は `arping` を使用する（`iputils-arping` パッケージが必要。
root 以外で実行する場合は CAP_NET_RAW ケーパビリティが必要）。
"""

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Optional, Tuple

_log = logging.getLogger(__name__)

_RTT_SUMMARY_RE = re.compile(
    r"(?:rtt|round-trip)\s+min/avg/max/(?:mdev|stddev)\s*=\s*[\d.]+/([\d.]+)/[\d.]+/[\d.]+\s*ms"
)
_RTT_LINE_RE = re.compile(r"\btime[=<]\s*([\d.]+)\s*ms")


def _parse_ping_rtt(output: str) -> Optional[float]:
    """`ping` コマンドの出力から平均 RTT (ms) を抽出する。取得できなければ None。"""
    if not isinstance(output, str):
        return None

    m = _RTT_SUMMARY_RE.search(output)
    if m:
        return float(m.group(1))

    vals = [float(v) for v in _RTT_LINE_RE.findall(output)]
    if len(vals) == 1:
        return vals[0]
    if len(vals) > 1:
        return round(sum(vals) / len(vals), 3)
    return None


def ping_with_rtt(host: str, timeout: int = 2, count: int = 1) -> Tuple[bool, Optional[float]]:
    """`host` へ ICMP echo を送り、(疎通成否, RTT[ms] または None) を返す。"""
    proc_timeout = max(timeout + 2, count * (timeout + 1) + 2)
    try:
        result = subprocess.run(
            ["ping", "-c", str(count), "-W", str(timeout), "--", host],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
            timeout=proc_timeout,
        )
        if result.returncode == 0:
            return True, _parse_ping_rtt(result.stdout)
        return False, None
    except subprocess.TimeoutExpired:
        return False, None
    except FileNotFoundError:
        raise RuntimeError("'ping' command not found on this system")
    except Exception as exc:
        _log.debug("ping_with_rtt failed for %s: %s", host, exc)
        return False, None


def ping(host: str, timeout: int = 2, count: int = 1) -> bool:
    """`host` が `timeout` 秒以内に ICMP echo に応答すれば True を返す。"""
    ok, _ = ping_with_rtt(host, timeout=timeout, count=count)
    return ok


def arp_check(ip: str, interface: str, timeout: int = 2) -> Optional[bool]:
    """
    arping を実行して ARP 応答の有無を確認する。

    - True  : ARP 応答あり（ホスト存在確認）
    - False : ARP 応答なし
    - None  : arping バイナリが存在しない、またはケーパビリティ不足で
              実行自体に失敗した場合。呼び出し元は None を「不明 / 判断不可」
              として扱い、絶対に障害判定に使ってはならない。
    """
    try:
        result = subprocess.run(
            ["arping", "-c", "1", "-w", str(timeout), "-I", interface, ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout + 2,
        )
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        return None
    except FileNotFoundError:
        return None
    except Exception as exc:
        _log.debug("arp_check failed for %s on %s: %s", ip, interface, exc)
        return None


def _read_operstate(iface: str) -> Optional[str]:
    try:
        with open(f"/sys/class/net/{iface}/operstate", "r", encoding="utf-8") as f:
            return f.read().strip().lower()
    except Exception:
        return None


def _any_physical_iface_up() -> Optional[bool]:
    """
    `/sys/class/net` 配下の非ループバック物理 NIC の operstate を確認する。
    判定できるインタフェースが無ければ None を返す。
    """
    net_dir = Path("/sys/class/net")
    try:
        entries = [p for p in net_dir.iterdir() if p.name != "lo"]
    except Exception:
        return None

    physical = [p for p in entries if (p / "device").exists()]
    targets = physical if physical else entries
    if not targets:
        return None

    states = []
    for p in targets:
        state = _read_operstate(p.name)
        if state is not None:
            states.append(state)

    if not states:
        return None
    if physical:
        return any(s != "down" for s in states)
    # 仮想インタフェースのみの場合、全非ループバックが明示的に down のときだけ False
    return not all(s == "down" for s in states)


def host_link_ok(interface: Optional[str] = None) -> bool:
    """
    デフォルト経路（または指定された interface）のリンク状態が UP か確認する。
    自ホストの NIC 自体がダウンしている場合（誤検知防止）に False を返す。
    何らかの理由で取得できない場合は安全側に倒し True を返す。
    """
    try:
        target_iface = interface
        route_table_valid = False
        if not target_iface:
            # /proc/net/route からデフォルトゲートウェイのインターフェースを探す
            with open("/proc/net/route", "r", encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    route_table_valid = True
                    fields = stripped.split()
                    if len(fields) >= 2 and fields[1] == "00000000":
                        if len(fields) >= 4:
                            try:
                                if not (int(fields[3], 16) & 0x1):
                                    continue
                            except ValueError:
                                pass
                        target_iface = fields[0]
                        break

        if not target_iface:
            if route_table_valid:
                any_up = _any_physical_iface_up()
                if any_up is not None:
                    return any_up
            return True

        state = _read_operstate(target_iface)
        if state is None:
            return True
        return state != "down"
    except Exception as exc:
        _log.debug("host_link_ok failed: %s", exc)
        return True


def nm_connectivity(timeout: int = 2) -> Optional[str]:
    """
    nmcli -t -f CONNECTIVITY general を実行して NetworkManager の接続性状態を取得する。
    戻り値: 'full', 'limited', 'portal', 'none', 'unknown'、または失敗時 None。
    'limited' は WiFi 等には接続しているが外部インターネットに出られない（Ubuntuの「？」アイコン）状態。
    """
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "CONNECTIVITY", "general"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            text=True,
        )
        if result.returncode == 0:
            return result.stdout.strip().lower() or None
        return None
    except Exception as exc:
        _log.debug("nm_connectivity failed: %s", exc)
        return None


def bluetooth_powered(timeout: int = 2) -> Optional[bool]:
    """
    bluetoothctl show を実行して Bluetooth アダプタが Powered (有効) か確認する。
    戻り値: True (有効), False (無効/off), または失敗時 None。
    """
    try:
        result = subprocess.run(
            ["bluetoothctl", "show"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            text=True,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                line = line.strip().lower()
                if "powered:" in line:
                    return "yes" in line
        return None
    except Exception as exc:
        _log.debug("bluetooth_powered failed: %s", exc)
        return None