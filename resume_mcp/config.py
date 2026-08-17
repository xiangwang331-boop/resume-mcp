"""LLM 配置加载。

优先级：进程环境变量 > RESUME_ENV_FILE 指定的文件 > 当前目录 .env >
源码根目录 .env > 兄弟目录 resume-generator/.env（历史兼容）。
"""

from __future__ import annotations

import os
from pathlib import Path

try:
    from dotenv import dotenv_values
except ImportError:  # pragma: no cover
    dotenv_values = None

DEFAULT_MODEL = "deepseek/deepseek-v4-pro"

_PROJECT_DIR = Path(__file__).resolve().parent.parent


def _candidate_env_files() -> list[Path]:
    """按优先级返回候选 .env 文件路径。"""
    candidates: list[Path] = []
    explicit = os.getenv("RESUME_ENV_FILE")
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(Path.cwd() / ".env")
    candidates.append(_PROJECT_DIR / ".env")
    candidates.append(_PROJECT_DIR.parent / "resume-generator" / ".env")
    return candidates


def get_llm_config() -> tuple[str, str | None, str | None]:
    """返回 (model, api_key_or_none, base_url_or_none)。"""
    file_values: dict[str, str] = {}
    if dotenv_values is not None:
        for f in _candidate_env_files():
            if f.is_file():
                file_values = dotenv_values(str(f))
                break

    def resolve(key: str) -> str:
        # 进程环境变量优先于 .env 文件
        return os.getenv(key, file_values.get(key, "") or "")

    model = resolve("LLM_MODEL") or DEFAULT_MODEL
    api_key = resolve("LLM_API_KEY")
    base_url = resolve("LLM_BASE_URL")
    return model, (api_key or None), (base_url or None)
