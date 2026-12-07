"""
JSON Lines 形式のイベントログ。

2つの追記専用ファイルを使用する：
  - events_path  : ping 結果サマリ・状態遷移・電源サイクル試行・
                   再起動ロックスキップなど、注目すべき全イベントを記録する。
  - reboots_path : 実際の電源サイクル試行 1回につき 1行。
                   今日・今月・累計の再起動統計を算出するための
                   唯一のデータソース。

どちらも標準的な JSON Lines 形式なので、tail / grep /
任意のツールで解析できる。各行が自己記述型のため、
スキーマ移行の心配も不要。
"""

import json
import logging
import os
import re
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

from router_monitor.events import is_state_event

_log = logging.getLogger(__name__)

fcntl: Any = None
try:
    import fcntl as _fcntl_mod

    fcntl = _fcntl_mod
except ImportError:  # pragma: no cover - non-POSIX
    pass

DEFAULT_REVERSE_BUF_SIZE: int = 65536
DEFAULT_REBOOTS_MAX_BYTES: int = 5 * 1024 * 1024
DEFAULT_REBOOTS_BACKUP_COUNT: int = 3
EventLogger = Callable[..., None]


def noop_event_logger(event: str, **fields: Any) -> None:
    """何もしない共通イベントロガー（ロガー未指定時の既定値）。"""
    return None


class JsonlLogger:
    def __init__(
        self,
        events_path: Union[str, Path],
        reboots_path: Union[str, Path],
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
        state_events_path: Optional[Union[str, Path]] = None,
        reboots_max_bytes: int = DEFAULT_REBOOTS_MAX_BYTES,
        reboots_backup_count: int = DEFAULT_REBOOTS_BACKUP_COUNT,
    ):
        self.events_path = Path(events_path)
        self.reboots_path = Path(reboots_path)
        self.state_events_path: Optional[Path] = (
            Path(state_events_path) if state_events_path is not None else None
        )
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self.reboots_max_bytes = reboots_max_bytes
        self.reboots_backup_count = reboots_backup_count
        self._thread_lock = threading.RLock()
        self._held_lock_depths: Dict[Path, int] = {}
        self._tracked_sizes: Dict[Path, int] = {}
        self._verified_non_dir_paths: set[Path] = set()
        # ログファイルの親ディレクトリが存在しない場合は自動作成する
        targets = [self.events_path, self.reboots_path]
        if self.state_events_path is not None:
            targets.append(self.state_events_path)
        for target in targets:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                _log.warning("ログディレクトリの作成に失敗しました (%s): %s", target.parent, exc)

    @contextmanager
    def _file_lock(self, path: Path) -> Iterator[None]:
        """POSIX 環境で対象ログファイル用の協調排他ロック (fcntl.flock) を取得する。"""
        with self._thread_lock:
            if fcntl is None or os.name != "posix":
                yield
                return
            if path not in self._verified_non_dir_paths:
                try:
                    if os.path.isdir(path):
                        yield
                        return
                except OSError:
                    yield
                    return
                self._verified_non_dir_paths.add(path)

            lock_path = path.parent / f".{path.name}.lock"
            depth = self._held_lock_depths.get(lock_path, 0)
            if depth > 0:
                self._held_lock_depths[lock_path] = depth + 1
                try:
                    yield
                finally:
                    self._held_lock_depths[lock_path] -= 1
                return

            lock_fd: Optional[int] = None
            open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            try:
                lock_fd = os.open(lock_path, open_flags, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            except OSError as exc:
                _log.warning("ファイルロックの取得に失敗しました (%s): %s", lock_path, exc)
                if lock_fd is not None:
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass
                    lock_fd = None

            if lock_fd is None:
                yield
                return

            self._held_lock_depths[lock_path] = 1
            try:
                yield
            finally:
                self._held_lock_depths.pop(lock_path, None)
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

    def _now_iso(self) -> str:
        """現在時刻をローカルタイムゾーン付きの ISO 8601 文字列で返す。"""
        return datetime.now(timezone.utc).astimezone().isoformat()

    def _prune_excess_backups(self, path: Path, max_keep: int) -> None:
        """`max_keep` を超える番号付きバックアップ世代（例: `events.jsonl.6`）を削除する。"""
        pattern = re.compile(rf"^{re.escape(path.name)}\.(\d+)$")
        try:
            entries = list(path.parent.iterdir())
        except OSError:
            return
        for candidate in entries:
            m = pattern.match(candidate.name)
            if not m:
                continue
            gen = int(m.group(1))
            if gen > max_keep:
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass

    def _rotate_if_needed(
        self,
        path: Path,
        *,
        max_bytes: Optional[int] = None,
        backup_count: Optional[int] = None,
    ) -> None:
        """ファイルサイズが `max_bytes` 以上の場合に世代ローテーションを行う。
        メモリ内サイズ追跡により、上限未満の通常書き込み時は不要な `stat()` syscall を省く。"""
        effective_max_bytes = self.max_bytes if max_bytes is None else max_bytes
        effective_backup_count = self.backup_count if backup_count is None else backup_count
        if effective_max_bytes <= 0:
            return
        try:
            with self._file_lock(path):
                tracked = self._tracked_sizes.get(path)
                if tracked is not None and tracked < effective_max_bytes:
                    return
                try:
                    size = path.stat().st_size
                except FileNotFoundError:
                    self._tracked_sizes[path] = 0
                    return
                self._tracked_sizes[path] = size
                if size < effective_max_bytes:
                    return
                if effective_backup_count <= 0:
                    self._prune_excess_backups(path, max_keep=0)
                    path.unlink(missing_ok=True)
                    self._tracked_sizes[path] = 0
                    return

                # backup_count 以上の旧世代（ローテーションで押し出される最古世代＋余剰世代）を削除
                self._prune_excess_backups(path, max_keep=effective_backup_count - 1)

                for i in range(effective_backup_count - 1, 0, -1):
                    src = path.with_name(f"{path.name}.{i}")
                    if src.exists():
                        os.replace(src, path.with_name(f"{path.name}.{i + 1}"))

                os.replace(path, path.with_name(f"{path.name}.1"))
                self._tracked_sizes[path] = 0
        except Exception as exc:
            print(f"[logging_error] Failed to rotate {path}: {exc}", file=sys.stderr)

    def _ensure_private_permissions(self, fd: int, path: Path) -> Optional[int]:
        """POSIX 環境でログファイル権限を 0600 に制限し、現在のファイルサイズを返す。"""
        try:
            st = os.fstat(fd)
            if (st.st_mode & 0o777) != 0o600:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                else:
                    os.chmod(path, 0o600)
            return st.st_size
        except OSError:
            return None

    def _append(self, path: Path, entry: dict, *, sync: bool = False) -> None:
        """JSON Lines ファイルに 1行追記する。I/O例外でプロセスが死なないよう保護する。"""
        try:
            line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
            written_bytes = len(line.encode("utf-8"))
            with self._file_lock(path):
                if os.name == "posix":
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    try:
                        pre_size = self._ensure_private_permissions(fd, path)
                        f = os.fdopen(fd, "a", encoding="utf-8")
                    except Exception:
                        os.close(fd)
                        raise
                    with f:
                        f.write(line)
                        if sync:
                            f.flush()
                            try:
                                os.fsync(f.fileno())
                            except OSError:
                                pass
                    if pre_size is not None:
                        self._tracked_sizes[path] = pre_size + written_bytes
                    elif path in self._tracked_sizes:
                        self._tracked_sizes[path] += written_bytes
                else:
                    with open(path, "a", encoding="utf-8") as f:
                        f.write(line)
                        if sync:
                            f.flush()
                            try:
                                os.fsync(f.fileno())
                            except OSError:
                                pass
                    if path in self._tracked_sizes:
                        self._tracked_sizes[path] += written_bytes
        except Exception as exc:
            print(f"[logging_error] Failed to append to {path}: {exc}", file=sys.stderr)

    def log_event(self, event: str, **fields: Any) -> None:
        """汎用イベントを events.jsonl に記録する。`state_events_path` 指定時は `ping_cycle` 以外を併記する。"""
        entry = {"timestamp": self._now_iso(), "event": event, **fields}
        with self._file_lock(self.events_path):
            self._rotate_if_needed(self.events_path)
            self._append(self.events_path, entry)
        if self.state_events_path is not None and event != "ping_cycle":
            with self._file_lock(self.state_events_path):
                self._rotate_if_needed(self.state_events_path)
                self._append(self.state_events_path, entry)

    def log_reboot(self, **fields: Any) -> None:
        """電源サイクル成功 1回につき必ず 1回呼び出す。reboots.jsonl に記録し、上限超過時はローテーションする。"""
        entry = {"timestamp": self._now_iso(), "event": "reboot", **fields}
        with self._file_lock(self.reboots_path):
            self._rotate_if_needed(
                self.reboots_path,
                max_bytes=self.reboots_max_bytes,
                backup_count=self.reboots_backup_count,
            )
            self._append(self.reboots_path, entry, sync=True)

    def as_logger_fn(self) -> EventLogger:
        """ステートマシンが期待する `logger: Callable` シグネチャ
        (logger(event, **fields)) に適合するアダプタを返す。"""
        return self.log_event


def _parse_jsonl_line(
    raw_line: bytes,
    raw_filter: Optional[Callable[[bytes], bool]] = None,
) -> Tuple[Optional[dict], bool]:
    """1行分の生バイト列を事前フィルタ・UTF-8 デコード・JSON パースし `(obj, is_corrupt)` を返す。"""
    line = raw_line.strip()
    if not line:
        return None, False
    if raw_filter is not None and not raw_filter(line):
        return None, False
    try:
        obj = json.loads(line.decode("utf-8", errors="replace"))
        if isinstance(obj, dict):
            return obj, False
    except json.JSONDecodeError:
        return None, True
    return None, False


def _iter_single_jsonl_reverse(
    p: Path,
    buf_size: int = DEFAULT_REVERSE_BUF_SIZE,
    seen_inodes: Optional[Set[Tuple[int, int]]] = None,
    raw_filter: Optional[Callable[[bytes], bool]] = None,
) -> Iterator[dict]:
    """単一の JSON Lines ファイルを末尾から逆順に読み込んで dict のみ yield する。"""
    corrupt_count = 0
    try:
        try:
            if p.stat().st_size == 0:
                return
        except FileNotFoundError:
            return

        with open(p, "rb") as f:
            if seen_inodes is not None:
                try:
                    st = os.fstat(f.fileno())
                    inode_key = (st.st_dev, st.st_ino)
                    if inode_key in seen_inodes:
                        return
                    seen_inodes.add(inode_key)
                except (OSError, AttributeError, TypeError):
                    pass

            f.seek(0, os.SEEK_END)
            pos = f.tell()
            # 改行を含まない長大行チャンクをリスト蓄積して O(N^2) 結合を回避する
            remainder_parts: List[bytes] = []

            while pos > 0:
                sz = min(buf_size, pos)
                pos -= sz
                f.seek(pos)
                chunk = f.read(sz)

                if b"\n" not in chunk:
                    remainder_parts.append(chunk)
                    continue

                lines = chunk.split(b"\n")
                if remainder_parts:
                    remainder_parts.append(lines[-1])
                    tail_line = b"".join(reversed(remainder_parts))
                    remainder_parts = []
                else:
                    tail_line = lines[-1]

                obj, is_corrupt = _parse_jsonl_line(tail_line, raw_filter=raw_filter)
                if is_corrupt:
                    corrupt_count += 1
                elif obj is not None:
                    yield obj

                # 中間の完全な行を逆順に処理
                for line_bytes in reversed(lines[1:-1]):
                    obj, is_corrupt = _parse_jsonl_line(line_bytes, raw_filter=raw_filter)
                    if is_corrupt:
                        corrupt_count += 1
                    elif obj is not None:
                        yield obj

                if lines[0]:
                    remainder_parts.append(lines[0])

            # ファイル先頭に残った remainder を処理
            if remainder_parts:
                head_line = b"".join(reversed(remainder_parts))
                obj, is_corrupt = _parse_jsonl_line(head_line, raw_filter=raw_filter)
                if is_corrupt:
                    corrupt_count += 1
                elif obj is not None:
                    yield obj
    except FileNotFoundError:
        return
    finally:
        if corrupt_count > 0:
            _log.warning("破損した JSONL 行をスキップしました: %s (%d 件)", p, corrupt_count)


def _collect_rotated_backups(p: Path) -> List[Path]:
    """`{p.name}.<数値>` 形式のローテーション済みバックアップを数値昇順で返す。"""
    pattern = re.compile(rf"^{re.escape(p.name)}\.(\d+)$")
    numbered: List[Tuple[int, Path]] = []
    try:
        entries = list(p.parent.iterdir())
    except OSError:
        return []
    for candidate in entries:
        m = pattern.match(candidate.name)
        if m:
            gen = int(m.group(1))
            if gen >= 1:
                numbered.append((gen, candidate))
    numbered.sort(key=lambda item: item[0])
    return [path for _, path in numbered]


def read_jsonl_reverse_iter(
    path: Union[str, Path],
    buf_size: int = DEFAULT_REVERSE_BUF_SIZE,
    include_rotated: bool = True,
    raw_filter: Optional[Callable[[bytes], bool]] = None,
) -> Iterator[dict]:
    """
    JSON Lines ファイルを末尾から逆順に（新しいものから）読み込んで dict を yield します。
    ファイル全体をメモリにロードせず、ブロック単位で逆読みするため非常に高速かつ省メモリです。
    `include_rotated=True` の場合、ローテーション済みバックアップ（`.1`, `.2`, ...）も続けて走査します。
    `raw_filter` 指定時は JSON パース前に生バイト列で行を事前フィルタします。
    """
    p = Path(path)
    seen_inodes: Set[Tuple[int, int]] = set()
    yield from _iter_single_jsonl_reverse(
        p,
        buf_size=buf_size,
        seen_inodes=seen_inodes,
        raw_filter=raw_filter,
    )

    if include_rotated:
        for backup in _collect_rotated_backups(p):
            yield from _iter_single_jsonl_reverse(
                backup,
                buf_size=buf_size,
                seen_inodes=seen_inodes,
                raw_filter=raw_filter,
            )


def load_jsonl_reverse_with_meta(
    path: Union[str, Path],
    limit: Optional[int] = None,
    predicate: Optional[Callable[[dict], bool]] = None,
    max_scan: Optional[int] = None,
    include_rotated: bool = True,
    raw_filter: Optional[Callable[[bytes], bool]] = None,
) -> Tuple[List[dict], bool]:
    """
    JSON Lines ファイルを末尾から読み込み、`(entries, truncated)` を返します。
    `max_scan` 上限に達して走査を打ち切った場合は `truncated=True` となります。
    """
    if (limit is not None and limit <= 0) or (max_scan is not None and max_scan <= 0):
        return [], False
    results: List[dict] = []
    scanned = 0
    truncated = False
    for entry in read_jsonl_reverse_iter(
        path,
        include_rotated=include_rotated,
        raw_filter=raw_filter,
    ):
        if max_scan is not None and scanned >= max_scan:
            truncated = True
            break
        scanned += 1
        if predicate is None or predicate(entry):
            results.append(entry)
            if limit is not None and len(results) >= limit:
                break
    return results, truncated


def load_jsonl_reverse(
    path: Union[str, Path],
    limit: Optional[int] = None,
    predicate: Optional[Callable[[dict], bool]] = None,
    max_scan: Optional[int] = None,
    raw_filter: Optional[Callable[[bytes], bool]] = None,
) -> List[dict]:
    """
    JSON Lines ファイルを末尾から読み込み、最新の `limit` 件をリストとして返します。
    `predicate` 指定時は一致するエントリのみを収集し、`max_scan` で走査行数の上限を指定できます。
    """
    entries, _ = load_jsonl_reverse_with_meta(
        path,
        limit=limit,
        predicate=predicate,
        max_scan=max_scan,
        raw_filter=raw_filter,
    )
    return entries


def _is_not_ping_cycle_raw(raw_line: bytes) -> bool:
    """`ping_cycle` イベント行を UTF-8 デコード / JSON パース前に除外する。"""
    return (
        b'"event": "ping_cycle"' not in raw_line
        and b'"event":"ping_cycle"' not in raw_line
    )


def load_state_events_reverse(
    events_path: Union[str, Path],
    state_events_path: Optional[Union[str, Path]] = None,
    limit: Optional[int] = None,
    predicate: Optional[Callable[[dict], bool]] = None,
    max_scan: Optional[int] = None,
) -> Tuple[List[dict], bool]:
    """
    状態遷移・重要イベント（`ping_cycle` 以外）を逆順に読み込み `(entries, truncated)` を返す。
    `state_events_path` が存在し空でなければそちらから高速読込し、
    未作成または空の場合は `events_path` から `raw_filter` 付きでフォールバック読込する。
    """
    def _combined_predicate(entry: dict) -> bool:
        if not is_state_event(entry):
            return False
        return predicate(entry) if predicate is not None else True

    if state_events_path is not None:
        state_p = Path(state_events_path)
        has_state_data = False
        try:
            has_state_data = state_p.stat().st_size > 0
        except OSError:
            has_state_data = False
        if not has_state_data:
            has_state_data = bool(_collect_rotated_backups(state_p))
        if has_state_data:
            return load_jsonl_reverse_with_meta(
                state_p,
                limit=limit,
                predicate=_combined_predicate,
                max_scan=max_scan,
            )

    return load_jsonl_reverse_with_meta(
        events_path,
        limit=limit,
        predicate=_combined_predicate,
        max_scan=max_scan,
        raw_filter=_is_not_ping_cycle_raw,
    )


def load_reboots(
    reboots_path: Union[str, Path],
    limit: Optional[int] = None,
    max_scan: Optional[int] = None,
) -> List[dict]:
    """`reboots.jsonl` およびローテーション済み世代（`reboots.jsonl.*`）から再起動履歴を逆順読込する。"""
    entries, _ = load_jsonl_reverse_with_meta(
        reboots_path,
        limit=limit,
        max_scan=max_scan,
        include_rotated=True,
    )
    return entries
