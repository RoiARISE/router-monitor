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
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional


class JsonlLogger:
    def __init__(
        self,
        events_path: str,
        reboots_path: str,
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
    ):
        self.events_path = Path(events_path)
        self.reboots_path = Path(reboots_path)
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        # ログファイルの親ディレクトリが存在しない場合は自動作成する
        try:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            self.reboots_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    def _now_iso(self) -> str:
        """現在時刻をローカルタイムゾーン付きの ISO 8601 文字列で返す。"""
        return datetime.now(timezone.utc).astimezone().isoformat()

    def _rotate_if_needed(self, path: Path) -> None:
        """ファイルサイズが `max_bytes` 以上の場合に世代ローテーションを行う。"""
        if self.max_bytes <= 0:
            return
        try:
            if not path.exists() or path.stat().st_size < self.max_bytes:
                return
            if self.backup_count <= 0:
                path.unlink(missing_ok=True)
                return

            oldest = path.with_name(f"{path.name}.{self.backup_count}")
            if oldest.exists():
                oldest.unlink()

            for i in range(self.backup_count - 1, 0, -1):
                src = path.with_name(f"{path.name}.{i}")
                if src.exists():
                    os.replace(src, path.with_name(f"{path.name}.{i + 1}"))

            os.replace(path, path.with_name(f"{path.name}.1"))
        except Exception as exc:
            print(f"[logging_error] Failed to rotate {path}: {exc}", file=sys.stderr)

    def _append(self, path: Path, entry: dict) -> None:
        """JSON Lines ファイルに 1行追記する。I/O例外でプロセスが死なないよう保護する。"""
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:
            print(f"[logging_error] Failed to append to {path}: {exc}", file=sys.stderr)

    def log_event(self, event: str, **fields: Any) -> None:
        """汎用イベントを events.jsonl に記録する。"""
        self._rotate_if_needed(self.events_path)
        entry = {"timestamp": self._now_iso(), "event": event, **fields}
        self._append(self.events_path, entry)

    def log_reboot(self, **fields: Any) -> None:
        """電源サイクル成功 1回につき必ず 1回呼び出す。reboots.jsonl に記録する（ローテーションしない）。"""
        entry = {"timestamp": self._now_iso(), "event": "reboot", **fields}
        self._append(self.reboots_path, entry)

    def as_logger_fn(self):
        """ステートマシンが期待する `logger: Callable` シグネチャ
        (logger(event, **fields)) に適合するアダプタを返す。"""
        return self.log_event


def _iter_single_jsonl_reverse(p: Path, buf_size: int = 8192) -> Iterator[dict]:
    """単一の JSON Lines ファイルを末尾から逆順に読み込んで dict のみ yield する。"""
    try:
        if not p.exists() or p.stat().st_size == 0:
            return

        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            remainder = b""

            while pos > 0:
                sz = min(buf_size, pos)
                pos -= sz
                f.seek(pos)
                chunk = f.read(sz) + remainder

                # 行単位で分割。最初の要素は次のチャンクで処理する remainder になる可能性がある
                lines = chunk.split(b"\n")
                remainder = lines[0]

                # lines[1:] を逆順に処理
                for line_bytes in reversed(lines[1:]):
                    line = line_bytes.strip()
                    if line:
                        try:
                            obj = json.loads(line.decode("utf-8", errors="replace"))
                            if isinstance(obj, dict):
                                yield obj
                        except json.JSONDecodeError:
                            pass

            # 最後の remainder を処理
            remainder = remainder.strip()
            if remainder:
                try:
                    obj = json.loads(remainder.decode("utf-8", errors="replace"))
                    if isinstance(obj, dict):
                        yield obj
                except json.JSONDecodeError:
                    pass
    except FileNotFoundError:
        return


def read_jsonl_reverse_iter(
    path: str,
    buf_size: int = 8192,
    include_rotated: bool = True,
) -> Iterator[dict]:
    """
    JSON Lines ファイルを末尾から逆順に（新しいものから）読み込んで dict を yield します。
    ファイル全体をメモリにロードせず、ブロック単位で逆読みするため非常に高速かつ省メモリです。
    `include_rotated=True` の場合、ローテーション済みバックアップ（`.1`, `.2`, ...）も続けて走査します。
    """
    p = Path(path)
    yield from _iter_single_jsonl_reverse(p, buf_size=buf_size)

    if include_rotated:
        idx = 1
        while True:
            backup = p.with_name(f"{p.name}.{idx}")
            if not backup.exists():
                break
            yield from _iter_single_jsonl_reverse(backup, buf_size=buf_size)
            idx += 1


def load_jsonl_reverse(
    path: str,
    limit: Optional[int] = None,
    predicate: Optional[Callable[[dict], bool]] = None,
    max_scan: Optional[int] = None,
) -> List[dict]:
    """
    JSON Lines ファイルを末尾から読み込み、最新の `limit` 件をリストとして返します。
    `predicate` 指定時は一致するエントリのみを収集し、`max_scan` で走査行数の上限を指定できます。
    """
    results = []
    scanned = 0
    for entry in read_jsonl_reverse_iter(path):
        scanned += 1
        if predicate is None or predicate(entry):
            results.append(entry)
            if limit is not None and len(results) >= limit:
                break
        if max_scan is not None and scanned >= max_scan:
            break
    return results