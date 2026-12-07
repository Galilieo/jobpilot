"""提示词和工具说明不能把用户推回页面，提到的页面入口必须是前端真实存在的路由。

2026-11-29 本人使用时，Agent 对「建立我的事实库」回答「录入入口在页面的表单里，我这边
只能读」。能力给工具之后，这类说法不该再出现；入口也要对得上前端路由表。
"""

import re

from jobpilot.config import REPO_ROOT
from jobpilot.services.agent.tools import TOOLS
from jobpilot.services.llm.prompts import load_prompt

# 把用户推回页面的说法：出现那句及其常见变体。
PUSH_BACK = (
    "只能读",
    "录入入口在",
    "请引导到",
    "引导到",
    "去页面操作",
    "自己去页面",
    "到页面上完成",
    "不能替你写",
)


def frontend_routes() -> list[list[str]]:
    """前端路由表（App.tsx 的 <Route path=…>），按段拆开；以冒号开头的段是参数。"""
    app = (REPO_ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
    return [
        route.strip("/").split("/")
        for route in re.findall(r'<Route path="([^"]+)"', app)
    ]


def prompt_problems(text: str) -> list[str]:
    """提示词里的问题：推回页面的说法，以及指向前端没有的路由的链接。"""
    problems = [f"出现了「{phrase}」" for phrase in PUSH_BACK if phrase in text]
    for target in re.findall(r"\]\((/[^)\s]+)\)", text):
        segments = target.split("?", 1)[0].strip("/").split("/")
        if not any(
            len(route) == len(segments)
            and all(
                part.startswith(":") or part == segment
                for part, segment in zip(route, segments, strict=True)
            )
            for route in frontend_routes()
        ):
            problems.append(f"指向不存在的入口 {target}")
    return problems


def test_agent_prompt_does_not_push_users_back_to_the_page() -> None:
    assert prompt_problems(load_prompt("agent").text) == []


def test_tool_descriptions_do_not_push_users_back_to_the_page() -> None:
    for name, tool in TOOLS.items():
        assert [phrase for phrase in PUSH_BACK if phrase in tool.description] == [], (
            name
        )


def test_guard_catches_push_back_and_missing_entries() -> None:
    said = "事实库的录入入口在页面的表单里，我这边只能读。"
    assert prompt_problems(said) == ["出现了「只能读」", "出现了「录入入口在」"]
    assert prompt_problems("入口是[我的 → 经历](/me?tab=facts)。") == []
    assert prompt_problems("看[岗位](/jobs/123)。") == []
    assert prompt_problems("去[某处](/nowhere)。") == ["指向不存在的入口 /nowhere"]
