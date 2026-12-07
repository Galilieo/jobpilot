"""验证模型用途的配置：环境变量只改写到的项。"""

import pytest

from jobpilot.config import Settings


@pytest.mark.parametrize(
    ("variable", "expected"),
    [
        ("JOBPILOT_EXTRACT_FACTS__MODEL_NAME", 8192),
        ("JOBPILOT_PARSE_JD__MODEL_NAME", 4096),
        ("JOBPILOT_MATCH__MODEL_NAME", 4096),
        ("JOBPILOT_COMPACT__MODEL_NAME", 4096),
        ("JOBPILOT_AGENT__MODEL_NAME", 8192),
    ],
)
def test_env_override_keeps_the_other_defaults_of_a_purpose(
    monkeypatch: pytest.MonkeyPatch, variable: str, expected: int
) -> None:
    monkeypatch.setenv(variable, "deepseek-flash")
    loaded = Settings()
    # 只改模型名时，输出上限仍是这项用途自己的，不退回类的默认值 2048 被截断。
    purpose = variable.removeprefix("JOBPILOT_").removesuffix("__MODEL_NAME").lower()
    configured = getattr(loaded, purpose)
    assert configured.model_name == "deepseek-flash"
    assert configured.max_tokens == expected


def test_agent_starts_in_thinking_mode() -> None:
    # 2026-11-28 用户决定。任务 AB 的 E12 测试集上，思考开时工具选择没有误调用，
    # 「别用列表」这类对 Agent 的要求只有思考开才写进记忆。
    assert Settings().agent.thinking is True
