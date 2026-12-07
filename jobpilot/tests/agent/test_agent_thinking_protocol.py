"""固定带工具的请求在思考模式下的协议形状。

DeepSeek 思考模式要求带 tools 的请求完整回传之前 assistant 消息的 reasoning_content，
所以同一轮里调用过工具的回复要原样带回推理内容；应用自己发起的提问卡（岗位选择、
澄清）不是模型输出的工具调用，不能替模型伪造一条来配对工具结果。
"""

from json import dumps, loads
from uuid import UUID

import httpx
import pytest

from jobpilot.api.deps import get_model_client
from jobpilot.config import settings
from jobpilot.main import app
from jobpilot.services.agent.questions import JOB_CHOICE_QUESTION
from jobpilot.tests.agent.test_agent_api import (
    batch,
    card_of,
    conversation,
    done_of,
    message_body,
    reply,
    sign_in,
    tool_call,
)
from jobpilot.tests.agent.test_agent_gateway import stream_response
from jobpilot.tests.agent.test_agent_resume_actions import _resume
from jobpilot.tests.jobs.test_jobs_api import JD, OUTPUT
from jobpilot.tests.platform.test_call_accounting import (
    completion_response,
    fake_upstream,
)
from jobpilot.tests.tailoring.test_tailoring_graph import Factory, seed_inputs


def _has_tool_result(payload: dict) -> bool:
    return any(message["role"] == "tool" for message in payload["messages"])


def _function_names(messages: list[dict]) -> list[str]:
    return [
        call["function"]["name"]
        for message in messages
        for call in message.get("tool_calls", [])
    ]


async def test_job_choice_card_is_not_forged_as_a_model_tool_call(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    first = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)
    bound = await async_client.put(
        path, json={"current_job_id": str(first.user_job_id)}
    )
    assert bound.status_code == 200
    agent_requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            return completion_response(dumps(OUTPUT))
        agent_requests.append(payload)
        if _has_tool_result(payload):
            return reply()
        return batch(("parse_jd", {"source": 1}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(
                f"{path}/messages",
                json=message_body(attachments=[{"kind": "jd", "text": JD}]),
            )
        )
        decided = await async_client.post(
            f"{path}/actions/{card['action_id']}",
            json={"decision": "confirm", "job_choice": "switch"},
        )

    assert done_of(decided)["status"] == "succeeded"
    assert len(agent_requests) == 2
    final_turn = agent_requests[1]["messages"]
    # 模型只调用过 parse_jd；岗位选择卡由应用发起，回答作为用户消息交给模型。
    assert _function_names(final_turn) == ["parse_jd"]
    answer = final_turn[-1]
    assert answer["role"] == "user"
    assert JOB_CHOICE_QUESTION in answer["content"]
    assert "切换当前岗位" in answer["content"]
    # 卡片记录和切换结果不变，界面和撤销仍按原来的数据工作。
    assert done_of(decided)["action"]["result"]["decision"] == "switch"
    current = (await async_client.get(path)).json()["current_job_id"]
    assert current == card["args"]["job_id"]


async def test_clarification_card_is_not_forged_as_a_model_tool_call(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    resume = await _resume(
        async_client,
        session_factory,
        "clarify-card@example.invalid",
        with_citation=True,
    )
    path = await conversation(async_client)
    agent_requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            return completion_response(
                dumps({"verdict": "supported", "unsupported_spans": []})
            )
        agent_requests.append(payload)
        if _has_tool_result(payload):
            return reply()
        return batch(
            (
                "edit_resume_item",
                {
                    "run_id": str(resume.run_id),
                    "bullet_id": resume.bullet_id,
                    "mode": "replace",
                    "quote": "和本轮消息无关的一句话",
                },
            )
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(
                f"{path}/messages", json=message_body("帮我改一下简历")
            )
        )
        assert card["kind"] == "question"
        decided = await async_client.post(
            f"{path}/actions/{card['action_id']}",
            json={"decision": "confirm", "answers": {"q1": "第一条改成：参与接口开发"}},
        )

    assert done_of(decided)["status"] == "succeeded"
    assert len(agent_requests) == 2
    final_turn = agent_requests[1]["messages"]
    assert _function_names(final_turn) == ["edit_resume_item"]
    answer = final_turn[-1]
    assert answer["role"] == "user"
    assert card["args"]["questions"][0]["text"] in answer["content"]
    assert "第一条改成：参与接口开发" in answer["content"]


async def test_tool_call_reply_passes_its_reasoning_back_within_the_run(
    async_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sign_in(async_client)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent, "thinking", True)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        requests.append(payload)
        if _has_tool_result(payload):
            return reply("岗位在这里")
        return stream_response(
            {"role": "assistant", "reasoning_content": "用户要看岗位，"},
            {"reasoning_content": "先查岗位库。"},
            {
                "tool_calls": [
                    tool_call("list_jobs", {})["tool_calls"][0] | {"index": 0}
                ]
            },
            finish_reason="tool_calls",
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages", json=message_body("有哪些岗位")
        )

    assert done_of(result)["status"] == "succeeded"
    assert requests[0]["thinking"] == {"type": "enabled"}
    call_reply = requests[1]["messages"][-2]
    assert call_reply["tool_calls"][0]["function"]["name"] == "list_jobs"
    assert call_reply["reasoning_content"] == "用户要看岗位，先查岗位库。"


async def test_confirmation_resume_passes_reasoning_back(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent, "thinking", True)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        requests.append(payload)
        if _has_tool_result(payload):
            return reply("已切换")
        return stream_response(
            {"role": "assistant", "reasoning_content": "用户要换岗位，先提议切换。"},
            {
                "tool_calls": [
                    tool_call(
                        "set_current_job",
                        {"job_id": str(inputs.user_job_id)},
                        call_id="call-switch",
                    )["tool_calls"][0]
                    | {"index": 0}
                ]
            },
            finish_reason="tool_calls",
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(
                f"{path}/messages", json=message_body("换到另一个岗位")
            )
        )
        resumed = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )

    assert done_of(resumed)["status"] == "succeeded"
    call_reply = requests[1]["messages"][-2]
    assert call_reply["tool_calls"][0]["function"]["name"] == "set_current_job"
    assert call_reply["reasoning_content"] == "用户要换岗位，先提议切换。"


def _streamed_tool_call_without_reasoning() -> httpx.Response:
    # 思考模式下模型对简单的工具调用可以不产生推理（2026-11-28 实测），
    # 所以流里没有推理增量。
    return batch(("list_jobs", {}))


async def test_tool_call_without_reasoning_keeps_the_field_in_thinking_mode(
    async_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """接口要求带工具调用的 assistant 消息带回 reasoning_content 字段。

    模型没有推理时也要有空值，否则下一次请求 400。
    """
    await sign_in(async_client)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent, "thinking", True)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        requests.append(payload)
        if _has_tool_result(payload):
            return reply("下午三点")
        return _streamed_tool_call_without_reasoning()

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages", json=message_body("几点了")
        )

    assert done_of(result)["status"] == "succeeded"
    call_reply = requests[1]["messages"][-2]
    assert call_reply["tool_calls"][0]["function"]["name"] == "list_jobs"
    assert call_reply["reasoning_content"] == ""


async def test_tool_call_without_reasoning_sends_no_field_when_thinking_is_off(
    async_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sign_in(async_client)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent, "thinking", False)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        requests.append(payload)
        if _has_tool_result(payload):
            return reply("下午三点")
        return _streamed_tool_call_without_reasoning()

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages", json=message_body("几点了")
        )

    assert done_of(result)["status"] == "succeeded"
    # 思考模式关时接口不要求这个字段，没有推理就不发。
    assert "reasoning_content" not in requests[1]["messages"][-2]


async def test_second_turn_replays_history_without_tool_calls(
    async_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨轮的历史从业务消息重建，没有带工具调用的 assistant 消息，也就不需要推理内容。

    2026-11-28 用真实接口探测确认：带工具的请求只强制「带工具调用的 assistant 消息要有
    reasoning_content 字段」，上一轮的最终答复不带也不会被拒。
    """
    await sign_in(async_client)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent, "thinking", True)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        requests.append(payload)
        if _has_tool_result(payload):
            return reply("下午三点")
        if len(requests) == 1:
            return _streamed_tool_call_without_reasoning()
        return reply("明天也是这个时间")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        first = await async_client.post(f"{path}/messages", json=message_body("几点了"))
        second = await async_client.post(
            f"{path}/messages", json=message_body("明天呢")
        )

    assert done_of(first)["status"] == done_of(second)["status"] == "succeeded"
    history = requests[-1]["messages"][1:-1]
    assert [item["role"] for item in history] == ["user", "assistant", "assistant"]
    assert not any(item.get("tool_calls") for item in history)
    assert not any("reasoning_content" in item for item in history)
