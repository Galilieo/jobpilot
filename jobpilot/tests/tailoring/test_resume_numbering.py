"""验证 read_resume 给出的条目序号和条目编辑授权用的是同一套编号。

来源：任务 AB 开发集 e12-dev-17、e12-dev-18。用户说「第 N 条」，模型不确定是整份简历
连续编号还是每个栏目各自编号，改成向用户澄清。
"""

from json import loads
from uuid import UUID, uuid4

import httpx

from jobpilot.api.deps import get_model_client
from jobpilot.main import app
from jobpilot.services.agent.actions.edit_request import bullet_positions
from jobpilot.services.agent.actions.read_tools import numbered_content
from jobpilot.services.tailoring.resume_content import (
    Entry,
    ResumeContent,
    ResumeSection,
    bullet_of,
)
from jobpilot.tests.agent.test_agent_api import batch, conversation, message_body, reply
from jobpilot.tests.agent.test_agent_resume_actions import _resume
from jobpilot.tests.platform.test_call_accounting import fake_upstream
from jobpilot.tests.tailoring.test_tailoring_graph import Factory


def _two_sections() -> ResumeContent:
    def entry(index: int) -> Entry:
        return Entry(
            entry_id=f"e{index}",
            experience=f"经历{index}",
            heading=f"经历{index}",
            title=f"经历{index}",
            bullets=[
                bullet_of(uuid4(), f"条目{index}-{number}", [uuid4()], "passed", [])
                for number in (1, 2)
            ],
        )

    return ResumeContent(
        header=["测试同学"],
        sections=[
            ResumeSection(
                title="实习经历", kind="internship", entries=[entry(1), entry(2)]
            ),
            ResumeSection(title="项目经历", kind="project", entries=[entry(3)]),
        ],
    )


def _bullets_of(data: dict) -> list[dict]:
    return [
        bullet
        for section in data["sections"]
        for entry in section["entries"]
        for bullet in entry["bullets"]
    ]


def test_bullet_numbers_run_across_the_whole_resume_in_authorization_order() -> None:
    content = _two_sections()
    numbered = _bullets_of(numbered_content(content))
    # 整份简历连续编号：第二个栏目的第一条接着数，不从 1 重新开始。
    assert [bullet["bullet_no"] for bullet in numbered] == [1, 2, 3, 4, 5, 6]
    positions = bullet_positions(content)
    assert {
        UUID(bullet["bullet_id"]): bullet["bullet_no"] for bullet in numbered
    } == positions


async def test_read_resume_tool_result_carries_bullet_numbers(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    resume = await _resume(
        async_client,
        session_factory,
        "bullet-number@example.invalid",
        with_citation=True,
    )
    path = await conversation(async_client)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            return reply()
        if payload["messages"][-1]["role"] == "tool":
            requests.append(payload)
            return reply("第一条是……")
        return batch(("read_resume", {"run_id": str(resume.run_id)}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await async_client.post(
            f"{path}/messages", json=message_body("这份简历的第一条写了什么")
        )

    # 工具结果发给模型前包在不可信数据标记里，正文在首尾两行之间。
    tool_message = requests[-1]["messages"][-1]["content"]
    body = loads(tool_message[tool_message.index("\n") + 1 : tool_message.rindex("\n")])
    (bullet,) = _bullets_of(body["content"])
    assert bullet["bullet_no"] == 1
