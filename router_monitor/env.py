"""
環境ファイル (`.env`) の読み込みとプロジェクトルート定義。

上位の CLI ユーティリティや設定層から共通して参照される最下位モジュール。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Dict, Optional

dotenv_values: Optional[Callable[..., Dict[str, Optional[str]]]]
try:
    from dotenv import dotenv_values as _dotenv_values

    dotenv_values = _dotenv_values
except ImportError:
    dotenv_values = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
_log = logging.getLogger(__name__)
_INLINE_COMMENT_RE = re.compile(r"\s+#")
_UNSET = object()


def load_env_values(
    env_path: Path,
    *,
    _dotenv_values_fn: Any = _UNSET,
) -> Dict[str, str]:
    """`.env` ファイルを辞書として読み込む（`os.environ` は書き換えない）。"""
    loader: Optional[Callable[..., Dict[str, Optional[str]]]] = (
        dotenv_values if _dotenv_values_fn is _UNSET else _dotenv_values_fn
    )
    try:
        if not env_path.is_file():
            return {}
        if loader is not None:
            raw = loader(dotenv_path=env_path)
            return {k: v for k, v in raw.items() if v is not None}

        values: Dict[str, str] = {}
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export") and len(line) > 6 and line[6].isspace():
                    line = line[6:].lstrip()
                    if "=" not in line:
                        continue
                k, v = line.split("=", 1)
                k = k.strip()
                if not k:
                    continue
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                    v = v[1:-1]
                elif len(v) >= 2 and v[0] in ("'", '"'):
                    quote = v[0]
                    end_idx = v.find(quote, 1)
                    if end_idx != -1:
                        rest = v[end_idx + 1:].strip()
                        if not rest or rest.startswith("#"):
                            v = v[1:end_idx]
                else:
                    if v.startswith("#"):
                        v = ""
                    else:
                        comment_match = _INLINE_COMMENT_RE.search(v)
                        if comment_match:
                            v = v[:comment_match.start()].rstrip()
                values[k] = v
        return values
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning("Failed to read env file %s: %s", env_path, exc)
        return {}
