"""GPT/DeepSeek 模型网关的集中运行配置。"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re

from app.core.environment import read_process_or_windows_user_environment


DEFAULT_MODEL = "gpt-5.6-terra"
DEFAULT_REASONING_EFFORT = "medium"
DEFAULT_BASE_URL = "http://localhost:58966/v1"
DEFAULT_FALLBACK_MODEL = "deepseek-v4-flash"
DEFAULT_FALLBACK_BASE_URL = "https://api.deepseek.com"
URL_PATTERN = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9._-]{8,}\b")


@dataclass(frozen=True)
class GptDeepseekSettings:
    api_key: str
    base_url: str
    model: str
    reasoning_effort: str
    thinking_enabled: bool


def load_gpt_deepseek_settings() -> GptDeepseekSettings:
    """读取集中配置，并兼容历史 REVIEW/OPENAI 环境变量。"""
    file_base_url, file_api_key = read_credentials_file(
        os.getenv("GPT_DEEPSEEK_CREDENTIALS_FILE", "").strip()
    )
    api_key = first_nonempty(
        read_process_or_windows_user_environment("GPT_DEEPSEEK_API_KEY"),
        file_api_key,
        read_process_or_windows_user_environment("REVIEW_LLM_API_KEY"),
        read_process_or_windows_user_environment("OPENAI_API_KEY"),
    )
    base_url = first_nonempty(
        os.getenv("GPT_DEEPSEEK_BASE_URL"),
        file_base_url,
        os.getenv("REVIEW_LLM_BASE_URL"),
        os.getenv("OPENAI_BASE_URL"),
        DEFAULT_BASE_URL,
    ).rstrip("/")
    model = first_nonempty(
        os.getenv("GPT_DEEPSEEK_MODEL"),
        os.getenv("REVIEW_LLM_MODEL"),
        os.getenv("OPENAI_MODEL"),
        DEFAULT_MODEL,
    )
    reasoning_effort = first_nonempty(
        os.getenv("GPT_DEEPSEEK_REASONING_EFFORT"),
        os.getenv("REVIEW_LLM_REASONING_EFFORT"),
        DEFAULT_REASONING_EFFORT,
    ).lower()
    if reasoning_effort not in {"minimal", "low", "medium", "high", "xhigh", "max"}:
        reasoning_effort = DEFAULT_REASONING_EFFORT
    return GptDeepseekSettings(
        api_key=api_key,
        base_url=base_url,
        model=model,
        reasoning_effort=reasoning_effort,
        thinking_enabled=read_bool_setting(
            "GPT_DEEPSEEK_THINKING_ENABLED",
            read_bool_setting("REVIEW_LLM_THINKING_ENABLED", True),
        ),
    )


def read_credentials_file(path_text: str) -> tuple[str, str]:
    """从本地凭据文件提取地址和密钥，不向日志输出文件内容。"""
    if not path_text:
        return "", ""
    path = Path(path_text).expanduser()
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return "", ""
    url_match = URL_PATTERN.search(content)
    key_match = KEY_PATTERN.search(content)
    base_url = url_match.group(0).rstrip("/),;") if url_match else ""
    api_key = key_match.group(0) if key_match else ""
    if not api_key:
        for line in content.splitlines():
            if not re.search(r"(?:api[ _-]?key|token|secret|密钥|令牌)", line, re.IGNORECASE):
                continue
            candidate = re.split(r"[:=：]", line, maxsplit=1)[-1].strip().strip("'\"")
            if candidate and not candidate.lower().startswith(("http://", "https://")):
                api_key = candidate
                break
    return base_url, api_key


def first_nonempty(*values: str | None) -> str:
    for value in values:
        normalized = str(value or "").strip()
        if normalized:
            return normalized
    return ""


def read_bool_setting(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}
