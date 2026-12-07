"""隔离 Chat Completions 服务商的请求字段与超长错误识别。"""

import re
from typing import Any

from openai import APIStatusError, omit
from openai.types import CompletionUsage
from openai.types.chat import ChatCompletion

from jobpilot.config import ModelSettings, ProtocolAdapter

_DEEPSEEK_OVERFLOW = re.compile(
    r"maximum context length|context (?:window|length).{0,80}"
    r"(?:exceed|too (?:long|large))"
    r"|exceed.{0,40}context (?:window|length)",
    re.IGNORECASE,
)


def protocol_parameters(
    adapter: ProtocolAdapter, model: ModelSettings
) -> dict[str, Any]:
    if adapter == ProtocolAdapter.DEEPSEEK:
        return {
            "temperature": omit if model.thinking else model.temperature,
            "extra_body": {
                "thinking": {"type": "enabled" if model.thinking else "disabled"}
            },
        }
    return {"temperature": model.temperature}


def context_overflow(adapter: ProtocolAdapter, error: APIStatusError) -> bool:
    if error.status_code != 400:
        return False
    if error.code == "context_length_exceeded":
        return True
    if adapter != ProtocolAdapter.DEEPSEEK:
        return False
    message = error.body.get("message", "") if isinstance(error.body, dict) else ""
    return isinstance(message, str) and bool(_DEEPSEEK_OVERFLOW.search(message))


def completion_usage(
    adapter: ProtocolAdapter, response: ChatCompletion
) -> CompletionUsage | None:
    # 两个 Chat Completions 协议的总输入和输出字段一致，缓存明细留在上游原结构。
    if adapter in {ProtocolAdapter.DEEPSEEK, ProtocolAdapter.OPENAI}:
        return response.usage
    raise ValueError(f"不支持的协议适配器：{adapter}")


def prompt_cache_hit_tokens(
    adapter: ProtocolAdapter, usage: CompletionUsage | None
) -> int | None:
    """提取缓存命中的输入 token；超界或负数视为无效并记为空。"""
    if usage is None:
        return None
    if adapter == ProtocolAdapter.DEEPSEEK:
        raw = getattr(usage, "prompt_cache_hit_tokens", None)
    elif adapter == ProtocolAdapter.OPENAI:
        details = getattr(usage, "prompt_tokens_details", None)
        raw = getattr(details, "cached_tokens", None) if details is not None else None
    else:
        raise ValueError(f"不支持的协议适配器：{adapter}")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    prompt = getattr(usage, "prompt_tokens", None)
    if (
        raw < 0
        or isinstance(prompt, bool)
        or not isinstance(prompt, int)
        or raw > prompt
    ):
        return None
    return raw
