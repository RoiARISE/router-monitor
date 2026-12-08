"""
監視ループで使用するネットワーク疎通確認関数。

ping() はシステムの `ping` コマンドを使用する（Linux では root 不要）。
arp_check() は `arping` を使用する（`iputils-arping` パッケージが必要。
root 以外で実行する場合は CAP_NET_RAW ケーパビリティが必要）。
"""

import concurrent.futures
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

_log = logging.getLogger(__name__)

_RTT_SUMMARY_RE = re.compile(
    r"(?:rtt|round-trip)\s+min/avg/max/(?:mdev|stddev)\s*=\s*[\d.]+/([\d.]+)/[\d.]+/[\d.]+\s*ms"
)
_RTT_LINE_RE = re.compile(r"\btime[=<]\s*([\d.]+)\s*ms")
_IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_DOWN_OPERSTATES = ("down", "lowerlayerdown", "notpresent")
_ARPING_ERROR_RE = re.compile(
    r"(?:operation not permitted|permission denied|cap_net_raw|no such device|"
    r"unknown iface|device .* not found|is not up|not broadcastable|"
    r"invalid option|unrecognized option|usage:|unknown host|bad address|"
    r"cannot create socket|socket:|failed to get)",
    re.IGNORECASE,
)
_PING_NETWORK_ERROR_RE = re.compile(
    r"(?:network is unreachable|no route to host|cannot assign requested address|"
    r"name or service not known|temporary failure in name resolution|"
    r"address family for hostname not supported|unknown host|cannot resolve)",
    re.IGNORECASE,
)


def is_ping_network_error(stderr: str) -> bool:
    """ping の終了コード >= 2 がローカル実行不能ではなく、経路消失や DNS 解決失敗など
    ネットワーク起因エラーであることを判定する（LC_ALL=C 前提）。"""
    return bool(stderr and _PING_NETWORK_ERROR_RE.search(stderr))
_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_SYS_BLUETOOTH_DIR = Path("/sys/class/bluetooth")
_SYS_RFKILL_DIR = Path("/sys/class/rfkill")
BT_FALLBACK_CACHE_TTL_SECONDS = 600.0

_env_cache: Optional[
    Tuple[Tuple[Optional[str], Optional[str], Optional[str]], Dict[str, str]]
] = None
_bt_fallback_lock = threading.Lock()
_bt_fallback_cache: Optional[Tuple[float, Optional[bool]]] = None


def _is_valid_interface(iface: Optional[str]) -> bool:
    """インターフェース名の妥当性を検証する（オプション注入・パストラバーサル防止）。"""
    if not isinstance(iface, str) or not iface:
        return False
    if iface.startswith("-") or iface in (".", "..") or ".." in iface:
        return False
    return bool(_IFACE_RE.match(iface))


def _safe_subprocess_env() -> Dict[str, str]:
    """子プロセスへ渡す最小限の環境変数を構築・キャッシュする（秘密環境変数を継承しない）。"""
    global _env_cache
    key = (
        os.environ.get("PATH"),
        os.environ.get("DBUS_SYSTEM_BUS_ADDRESS"),
        os.environ.get("XDG_RUNTIME_DIR"),
    )
    cached = _env_cache
    if cached is not None and cached[0] == key:
        return cached[1].copy()

    env: Dict[str, str] = {
        "PATH": key[0] if key[0] is not None else _DEFAULT_PATH,
        "LC_ALL": "C",
        "LANG": "C",
    }
    if key[1]:
        env["DBUS_SYSTEM_BUS_ADDRESS"] = key[1]
    if key[2]:
        env["XDG_RUNTIME_DIR"] = key[2]

    _env_cache = (key, env)
    return env.copy()


def _reset_bt_fallback_cache() -> None:
    """bluetoothctl フォールバック結果のキャッシュをクリアする（テスト用）。"""
    global _bt_fallback_cache
    with _bt_fallback_lock:
        _bt_fallback_cache = None


def _parse_ping_rtt(output: str) -> Optional[float]:
    """`ping` コマンドの出力から平均 RTT (ms) を抽出する。取得できなければ None。"""
    if not isinstance(output, str):
        return None

    m = _RTT_SUMMARY_RE.search(output)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass

    vals: List[float] = []
    for v in _RTT_LINE_RE.findall(output):
        try:
            vals.append(float(v))
        except ValueError:
            continue
    if len(vals) == 1:
        return vals[0]
    if len(vals) > 1:
        return round(sum(vals) / len(vals), 3)
    return None


class PingProbeError(RuntimeError):
    """ping コマンド自体が実行不能（不在・fork/権限エラー等）であることを示す例外。"""


def ping_with_rtt(
    host: str,
    timeout: int = 2,
    count: int = 1,
    *,
    raise_on_probe_error: bool = False,
) -> Tuple[bool, Optional[float]]:
    """`host` へ ICMP echo を送り、(疎通成否, RTT[ms] または None) を返す。"""
    proc_timeout = max(timeout + 2, count * (timeout + 1) + 2)
    try:
        result = subprocess.run(
            ["ping", "-n", "-c", str(count), "-W", str(timeout), "--", host],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_safe_subprocess_env(),
            timeout=proc_timeout,
        )
        if result.returncode == 0:
            return True, _parse_ping_rtt(result.stdout)
        if result.returncode >= 2 and raise_on_probe_error:
            stderr_msg = result.stderr.strip() if isinstance(result.stderr, str) else ""
            if is_ping_network_error(stderr_msg):
                return False, None
            raise PingProbeError(
                f"ping exited with code {result.returncode} for {host}: "
                f"{stderr_msg or 'execution error'}"
            )
        return False, None
    except subprocess.TimeoutExpired:
        return False, None
    except PingProbeError:
        raise
    except FileNotFoundError as exc:
        raise PingProbeError("'ping' command not found on this system") from exc
    except Exception as exc:
        _log.debug("ping_with_rtt failed for %s: %s", host, exc)
        if raise_on_probe_error:
            raise PingProbeError(f"ping execution failed for {host}: {exc}") from exc
        return False, None


def ping(host: str, timeout: int = 2, count: int = 1) -> bool:
    """`host` が `timeout` 秒以内に ICMP echo に応答すれば True を返す。"""
    ok, _ = ping_with_rtt(host, timeout=timeout, count=count)
    return ok


def ping_targets_parallel(
    hosts: List[str],
    timeout_seconds: int = 2,
    *,
    raise_on_probe_error: bool = False,
    probe_errors: Optional[Dict[str, str]] = None,
) -> Dict[str, Tuple[bool, Optional[float]]]:
    """複数ホストへ並列で ping を送り、`{host: (ok, rtt_ms)}` を返す。

    `probe_errors` 辞書を渡した場合は、特定ホストの `PingProbeError` で他ホストの成功結果を
    巻き添え破棄せず、エラー発生ホストのみ `probe_errors[host]` に記録して `(False, None)` を返す。
    """
    unique_hosts = list(dict.fromkeys(hosts))
    if not unique_hosts:
        return {}
    if len(unique_hosts) == 1:
        host = unique_hosts[0]
        try:
            if raise_on_probe_error:
                return {host: ping_with_rtt(host, timeout=timeout_seconds, raise_on_probe_error=True)}
            return {host: ping_with_rtt(host, timeout=timeout_seconds)}
        except PingProbeError as exc:
            if probe_errors is not None:
                probe_errors[host] = str(exc)
                return {host: (False, None)}
            raise

    max_workers = min(len(unique_hosts), 8)
    results: Dict[str, Tuple[bool, Optional[float]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        if raise_on_probe_error:
            future_to_host = {
                executor.submit(
                    ping_with_rtt,
                    host,
                    timeout=timeout_seconds,
                    raise_on_probe_error=True,
                ): host
                for host in unique_hosts
            }
        else:
            future_to_host = {
                executor.submit(ping_with_rtt, host, timeout=timeout_seconds): host
                for host in unique_hosts
            }
        for future, host in future_to_host.items():
            try:
                results[host] = future.result()
            except PingProbeError as exc:
                if probe_errors is not None:
                    probe_errors[host] = str(exc)
                    results[host] = (False, None)
                else:
                    raise
    return results


def arp_check(ip: str, interface: Optional[str] = "", timeout: int = 2) -> Optional[bool]:
    """
    arping を実行して ARP 応答の有無を確認する。

    - True  : ARP 応答あり（ホスト存在確認）
    - False : ARP 応答なし
    - None  : arping バイナリが存在しない、不正インターフェース、または
              ケーパビリティ不足・デバイスエラー等で実行自体に失敗した場合。
              呼び出し元は None を「不明 / 判断不可」として扱い、
              絶対に障害判定に使ってはならない。
    """
    cmd: List[str] = ["arping", "-c", "1", "-w", str(timeout)]
    if interface:
        if not _is_valid_interface(interface):
            _log.debug("arp_check rejected invalid interface: %r", interface)
            return None
        cmd.extend(["-I", interface])
    cmd.extend(["--", ip])

    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            env=_safe_subprocess_env(),
            timeout=timeout + 2,
        )
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            stderr_text = result.stderr if isinstance(result.stderr, str) else ""
            if _ARPING_ERROR_RE.search(stderr_text):
                _log.debug("arp_check runtime error for %s on %s: %s", ip, interface, stderr_text.strip())
                return None
            return False
        return None
    except subprocess.TimeoutExpired:
        return None
    except FileNotFoundError:
        return None
    except Exception as exc:
        _log.debug("arp_check failed for %s on %s: %s", ip, interface, exc)
        return None


def _read_operstate(iface: str) -> Optional[str]:
    if not _is_valid_interface(iface):
        return None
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
        return any(s not in _DOWN_OPERSTATES for s in states)
    # 仮想インタフェースのみの場合、全非ループバックが明示的にダウン状態のときだけ False
    return not all(s in _DOWN_OPERSTATES for s in states)


def host_link_ok(interface: Optional[str] = None) -> bool:
    """
    デフォルト経路（または指定された interface）のリンク状態が UP か確認する。
    自ホストの NIC 自体がダウンしている場合（誤検知防止）に False を返す。
    何らかの理由で取得できない場合は安全側に倒し True を返す。
    """
    try:
        if interface:
            state = _read_operstate(interface)
            if state is None:
                return True
            return state not in _DOWN_OPERSTATES

        # /proc/net/route からすべてのデフォルトゲートウェイのインターフェースを探す
        default_ifaces: List[str] = []
        route_table_valid = False
        with open("/proc/net/route", "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                route_table_valid = True
                fields = stripped.split()
                if len(fields) >= 8 and fields[1] == "00000000" and fields[7] == "00000000":
                    try:
                        if not (int(fields[3], 16) & 0x1):
                            continue
                    except ValueError:
                        pass
                    if fields[0] not in default_ifaces:
                        default_ifaces.append(fields[0])

        if default_ifaces:
            readable_states: List[str] = []
            for iface in default_ifaces:
                state = _read_operstate(iface)
                if state is not None:
                    readable_states.append(state)
                    if state not in _DOWN_OPERSTATES:
                        return True
            if readable_states:
                return False
            return True

        if route_table_valid:
            any_up = _any_physical_iface_up()
            if any_up is not None:
                return any_up
        return True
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
            env=_safe_subprocess_env(),
            timeout=timeout,
            text=True,
        )
        if result.returncode == 0:
            return result.stdout.strip().lower() or None
        return None
    except Exception as exc:
        _log.debug("nm_connectivity failed: %s", exc)
        return None


def _bluetooth_powered_sysfs(
    bt_dir: Optional[Path] = None,
    rfkill_dir: Optional[Path] = None,
) -> Optional[bool]:
    """
    sysfs (`/sys/class/bluetooth/hci*`) と rfkill (`/sys/class/rfkill/rfkill*`) から
    サブプロセスを使わずに Bluetooth アダプタの電源状態を判定する。
    判定できない場合は None を返す。
    """
    bt_path = _SYS_BLUETOOTH_DIR if bt_dir is None else bt_dir
    rf_path = _SYS_RFKILL_DIR if rfkill_dir is None else rfkill_dir

    try:
        if not bt_path.is_dir():
            return None
        has_hci = any(p.name.startswith("hci") for p in bt_path.iterdir())
    except OSError:
        return None

    rfkill_states: List[bool] = []
    try:
        if rf_path.is_dir():
            for entry in rf_path.iterdir():
                if not entry.name.startswith("rfkill"):
                    continue
                try:
                    rf_type = (entry / "type").read_text(encoding="utf-8").strip().lower()
                    if rf_type != "bluetooth":
                        continue
                    soft = (entry / "soft").read_text(encoding="utf-8").strip()
                    hard = (entry / "hard").read_text(encoding="utf-8").strip()
                    if soft in ("0", "1") and hard in ("0", "1"):
                        rfkill_states.append(soft == "0" and hard == "0")
                except OSError:
                    continue
    except OSError:
        pass

    if not has_hci:
        if rfkill_states and not any(rfkill_states):
            return False
        return None

    if rfkill_states:
        return any(rfkill_states)
    return None


def bluetooth_powered(
    timeout: int = 2,
    *,
    fallback_cache_ttl: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> Optional[bool]:
    """
    Bluetooth アダプタが Powered (有効) か確認する。
    1. まず sysfs (`/sys/class/bluetooth/hci*`) と rfkill (`/sys/class/rfkill/rfkill*`) で軽量判定する。
    2. 判定できない場合のみ、TTL キャッシュ付きで `bluetoothctl show` へフォールバックする。
    戻り値: True (有効), False (無効/off), または失敗時 None。
    """
    sysfs_result = _bluetooth_powered_sysfs()
    if sysfs_result is not None:
        return sysfs_result

    ttl = BT_FALLBACK_CACHE_TTL_SECONDS if fallback_cache_ttl is None else fallback_cache_ttl
    now = clock()
    global _bt_fallback_cache
    with _bt_fallback_lock:
        if _bt_fallback_cache is not None and ttl > 0:
            cached_at, cached_val = _bt_fallback_cache
            if (now - cached_at) < ttl:
                return cached_val

    val: Optional[bool] = None
    try:
        result = subprocess.run(
            ["bluetoothctl", "show"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_safe_subprocess_env(),
            timeout=timeout,
            text=True,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                line = line.strip().lower()
                if "powered:" in line:
                    val = "yes" in line
                    break
    except Exception as exc:
        _log.debug("bluetooth_powered failed: %s", exc)
        val = None

    with _bt_fallback_lock:
        _bt_fallback_cache = (now, val)
    return val
