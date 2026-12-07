"""验证第一阶段上下文静态前缀与尾部增量任务状态的缓存不变性。"""

from json import dumps, loads
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobpilot.api.deps import get_model_client
from jobpilot.config import settings
from jobpilot.main import app
from jobpilot.services.agent.context.context import TASK_STATE_TOOL_KEY, serialize
from jobpilot.services.agent.context.window_messages import _omit
from jobpilot.services.agent.graph import _shrink_tool_results
from jobpilot.services.llm.prompts import load_prompt
from jobpilot.tests.agent.test_agent_api import (
    batch,
    card_of,
    conversation,
    done_of,
    message_body,
    reply,
    sign_in,
)
from jobpilot.tests.jobs.test_jobs_api import JD, OUTPUT
from jobpilot.tests.platform.test_call_accounting import (
    completion_response,
    fake_upstream,
)
from jobpilot.tests.tailoring.test_tailoring_graph import seed_inputs

Factory = async_sessionmaker[AsyncSession]


def _unwrap_tool_json(message: dict[str, Any]) -> dict[str, Any]:
    content = message["content"]
    return loads(content[content.index("\n") + 1 : content.rindex("\n")])


async def test_system_prefix_is_byte_identical_across_users_and_memories(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
) -> None:
    await sign_in(async_client, "cache-a@example.invalid")
    user_a = UUID((await async_client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(session_factory, user_a)
    conv_a = await conversation(async_client)
    assert (
        await async_client.put(conv_a, json={"current_job_id": str(inputs.user_job_id)})
    ).status_code == 200
    assert (
        await async_client.put(
            "/api/writing-preference",
            json={"expected_revision": 0, "tone": "平实"},
        )
    ).status_code == 200

    captured: list[list[dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if payload.get("stream"):
            captured.append(payload["messages"])
        return reply("收到")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        assert (
            done_of(
                await async_client.post(f"{conv_a}/messages", json=message_body("你好"))
            )["status"]
            == "succeeded"
        )
        await async_client.post("/api/auth/logout")
        await sign_in(async_client, "cache-b@example.invalid")
        conv_b = await conversation(async_client)
        assert (
            done_of(
                await async_client.post(f"{conv_b}/messages", json=message_body("你好"))
            )["status"]
            == "succeeded"
        )

    assert len(captured) == 2
    expected_system = load_prompt("agent").text
    assert captured[0][0] == {"role": "system", "content": expected_system}
    assert captured[1][0] == {"role": "system", "content": expected_system}
    # 有写作偏好记忆的用户多了前置上下文消息，无记忆的新用户不插空消息。
    assert len(captured[0]) == 3 and "long_term_memory" in captured[0][1]["content"]
    assert len(captured[1]) == 2


async def test_intra_turn_prefix_stays_byte_identical_across_state_changes(
    async_client: httpx.AsyncClient,
) -> None:
    await sign_in(async_client, "intra-turn@example.invalid")
    path = await conversation(async_client)
    agent_requests: list[list[dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            return completion_response(dumps(OUTPUT))
        agent_requests.append(payload["messages"])
        step = len(agent_requests)
        if step == 1:
            return batch(("parse_jd", {"source": 1}))
        if step == 2:
            return batch(("read_job", {}))
        return reply("已解析并读取岗位。")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages",
            json=message_body("看下这个岗位", attachments=[{"kind": "jd", "text": JD}]),
        )
    assert done_of(result)["status"] == "succeeded"
    assert len(agent_requests) == 3

    req1, req2, req3 = agent_requests
    assert req2[: len(req1)] == req1
    assert req3[: len(req2)] == req2

    # parse_jd 改变当前岗位绑定，只在对应工具回包附带一次最新任务状态。
    tool_after_parse = _unwrap_tool_json(req2[-1])
    assert TASK_STATE_TOOL_KEY in tool_after_parse
    assert tool_after_parse[TASK_STATE_TOOL_KEY]["binding_revision"] == 1
    assert tool_after_parse[TASK_STATE_TOOL_KEY]["job"] is not None

    # read_job 未改变任何状态，不重复注入 updated_task_state。
    tool_after_read = _unwrap_tool_json(req3[-1])
    assert TASK_STATE_TOOL_KEY not in tool_after_read


async def test_confirmation_pause_and_resume_preserves_prefix(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
) -> None:
    await sign_in(async_client, "confirm-cache@example.invalid")
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)
    agent_requests: list[list[dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if payload.get("stream"):
            agent_requests.append(payload["messages"])
            if len(agent_requests) == 1:
                return batch(("set_current_job", {"job_id": str(inputs.user_job_id)}))
        return reply("已切换岗位。")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(f"{path}/messages", json=message_body("切过去"))
        )
        resumed = await async_client.post(
            f"{path}/actions/{card['action_id']}",
            json={"decision": "confirm"},
        )
    assert done_of(resumed)["status"] == "succeeded"
    assert len(agent_requests) == 2

    req1, req2 = agent_requests
    assert req2[: len(req1)] == req1
    resumed_tool = _unwrap_tool_json(req2[-1])
    assert resumed_tool["decision"] == "confirmed"
    assert TASK_STATE_TOOL_KEY in resumed_tool
    assert resumed_tool[TASK_STATE_TOOL_KEY]["job"]["id"] == str(inputs.user_job_id)
    assert resumed_tool[TASK_STATE_TOOL_KEY]["active_card"]["status"] == "executed"


async def test_tool_limit_wrap_up_keeps_system_and_prefix_unchanged(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await sign_in(async_client, "limit-cache@example.invalid")
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent_limits, "tool_calls", 1)
    agent_requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if payload.get("stream"):
            agent_requests.append(payload)
        return batch(("list_jobs", {}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages", json=message_body("一直查岗位")
        )

    assert done_of(result)["status"] == "budget_exhausted"
    assert len(agent_requests) == 3
    assert agent_requests[2]["tool_choice"] == "none"
    assert agent_requests[2]["messages"][0] == agent_requests[0]["messages"][0]
    assert (
        agent_requests[2]["messages"][: len(agent_requests[1]["messages"])]
        == agent_requests[1]["messages"]
    )


def test_window_omit_and_shrink_preserve_prefix_and_updated_task_state() -> None:
    prefix = [
        {"role": "system", "content": "静态系统提示词"},
        {
            "role": "user",
            "content": (
                '长期记忆\n<untrusted_data label="long_term_memory">\n{}\n'
                "</untrusted_data>"
            ),
        },
    ]
    history = [
        {"role": "user", "content": "第一轮"},
        {"role": "assistant", "content": "第一轮答复"},
        {"role": "user", "content": "当前轮"},
    ]
    boundaries = [{"count": 2, "first_seq": 1, "last_seq": 2}]
    omitted = _omit([*prefix, *history], boundaries, 1, prefix_count=2)
    assert omitted[:2] == prefix
    assert omitted[2]["role"] == "user"
    assert "omitted_history" in omitted[2]["content"]
    assert omitted[3:] == [{"role": "user", "content": "当前轮"}]

    realistic_state = {
        "active_card": None,
        "binding_revision": 2,
        "facts": {"id": "11111111-1111-1111-1111-111111111111", "version": 3},
        "job": {
            "company": "示例科技有限公司",
            "id": "22222222-2222-2222-2222-222222222222",
            "title": "后端开发实习生（分布式系统方向）",
            "version": "abcdef12",
        },
        "match": "未匹配",
        "resume": None,
        "today": "2026-12-07",
    }
    huge_tool = serialize(
        {
            "status": "ok",
            **{f"extra_{i}": "v" * 200 for i in range(10)},
            "raw_text": "超长文本" * 500,
            TASK_STATE_TOOL_KEY: realistic_state,
        }
    )
    shrunk = _shrink_tool_results(
        {"history_boundaries": boundaries},
        [
            *prefix,
            *history,
            {"role": "tool", "tool_call_id": "c1", "content": huge_tool},
        ],
        prefix_count=2,
    )
    shrunk_payload = loads(str(shrunk[-1]["content"]))
    assert shrunk_payload["truncated"] is True
    assert shrunk_payload[TASK_STATE_TOOL_KEY] == realistic_state


async def test_pii_is_redacted_in_user_tail_and_tool_updated_task_state(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
) -> None:
    await sign_in(async_client, "pii-cache@example.invalid")
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)

    # 在岗位名中放入邮箱和手机号，验证首次 user 尾与确认后 tool 尾均做脱敏。
    updated = await async_client.put(
        f"/api/jobs/{inputs.user_job_id}",
        json={"basic_fields": {"title": "联系 hr@corp.invalid 13812345678"}},
    )
    assert updated.is_success, updated.text
    agent_requests: list[list[dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if payload.get("stream"):
            agent_requests.append(payload["messages"])
            if len(agent_requests) == 1:
                return batch(("set_current_job", {"job_id": str(inputs.user_job_id)}))
        return reply("好的")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(f"{path}/messages", json=message_body("切岗"))
        )
        assert (
            await async_client.post(
                f"{path}/actions/{card['action_id']}",
                json={"decision": "confirm"},
            )
        ).is_success
        assert (
            done_of(
                await async_client.post(
                    f"{path}/messages", json=message_body("看看岗位")
                )
            )["status"]
            == "succeeded"
        )

    wire = dumps(agent_requests, ensure_ascii=False)
    assert "hr@corp.invalid" not in wire
    assert "13812345678" not in wire
    resumed_tool = _unwrap_tool_json(agent_requests[1][-1])
    assert "[EMAIL]" in resumed_tool[TASK_STATE_TOOL_KEY]["job"]["title"]
    assert "[PHONE]" in resumed_tool[TASK_STATE_TOOL_KEY]["job"]["title"]
    user_tail = agent_requests[2][-1]["content"]
    assert "[EMAIL]" in user_tail and "[PHONE]" in user_tail
