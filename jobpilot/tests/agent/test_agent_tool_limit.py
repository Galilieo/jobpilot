"""验证工具次数上限只拦失控的运行，用完时让模型用已拿到的信息作答。"""

from json import dumps, loads
from uuid import UUID

import httpx
import pytest

from jobpilot.api.deps import get_model_client
from jobpilot.config import settings
from jobpilot.main import app
from jobpilot.tests.agent.test_agent_api import (
    batch,
    card_of,
    conversation,
    done_of,
    events,
    message_body,
    reply,
    sign_in,
    tool_call,
)
from jobpilot.tests.agent.test_agent_gateway import stream_response
from jobpilot.tests.jobs.test_jobs_api import JD, OUTPUT
from jobpilot.tests.platform.test_call_accounting import (
    completion_response,
    fake_upstream,
)
from jobpilot.tests.tailoring.test_tailoring_graph import Factory, seed_inputs


def _tool_results(request: httpx.Request) -> list[dict]:
    return [
        message
        for message in loads(request.content)["messages"]
        if message["role"] == "tool"
    ]


def _payload(message: dict) -> dict:
    # 工具结果发给模型前包在不可信数据标记里，正文在首尾两行之间。
    content = message["content"]
    return loads(content[content.index("\n") + 1 : content.rindex("\n")])


def _texts(response: httpx.Response) -> list[str]:
    return [body["text"] for name, body in events(response) if name == "text"]


async def test_default_limit_allows_a_long_search_and_read_turn(
    async_client: httpx.AsyncClient,
) -> None:
    # 搜一次再翻几段旧对话就要十几次读取，默认上限不能把它当成失控。
    await sign_in(async_client)
    path = await conversation(async_client)

    def respond(request: httpx.Request) -> httpx.Response:
        if len(_tool_results(request)) < 13:
            return batch(("list_jobs", {}))
        return reply("读完了")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages", json=message_body("帮我翻一下")
        )
    assert done_of(result)["status"] == "succeeded"


async def test_exhausted_tools_answer_from_gathered_results(
    async_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sign_in(async_client)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent_limits, "tool_calls", 1)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if not _tool_results(request):
            return batch(("list_jobs", {}), ("list_jobs", {}))
        return reply("按已经查到的回答")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages", json=message_body("列两次岗位")
        )

    assert len(requests) == 2
    executed, skipped = _tool_results(requests[1])
    assert _payload(executed)["total"] == 0
    assert _payload(skipped)["status"] == "tool_limit_reached"
    assert done_of(result)["status"] == "budget_exhausted"
    assert _texts(result) == ["按已经查到的回答"]
    messages = (await async_client.get(path)).json()["messages"]
    assert messages[-1]["content"] == "按已经查到的回答"


async def test_tool_calls_after_the_limit_stop_with_the_notice(
    async_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sign_in(async_client)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent_limits, "tool_calls", 1)
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return batch(("list_jobs", {}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages", json=message_body("一直查")
        )

    # 第二次请求越过上限后再给一次不带工具作答的机会，第三次仍调工具才停。
    assert len(requests) == 3
    assert loads(requests[2].content).get("tool_choice") == "none"
    assert _payload(_tool_results(requests[2])[-1])["status"] == "tool_limit_reached"
    assert done_of(result)["status"] == "budget_exhausted"
    assert _texts(result) == [
        "本轮额度已用完。已完成的步骤保留在对话中，可以发消息继续。"
    ]


async def test_parse_jd_switch_when_tool_limit_exhausted_answers_without_tools(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    first = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)
    assert (
        await async_client.put(path, json={"current_job_id": str(first.user_job_id)})
    ).status_code == 200
    monkeypatch.setattr(settings.agent_limits, "tool_calls", 1)
    agent_requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            return completion_response(dumps(OUTPUT))
        agent_requests.append(payload)
        if payload["messages"][-1]["role"] == "tool":
            return reply("已解析新岗位，按当前信息作答")
        return batch(("parse_jd", {"source": 1}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await async_client.post(
            f"{path}/messages",
            json=message_body(attachments=[{"kind": "jd", "text": JD}]),
        )

    assert len(agent_requests) == 2
    assert agent_requests[1].get("tool_choice") == "none"
    assert done_of(result)["status"] == "budget_exhausted"
    assert _texts(result) == ["已解析新岗位，按当前信息作答"]


async def test_confirmation_resume_when_tool_limit_exhausted_answers_without_tools(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent_limits, "tool_calls", 1)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        requests.append(payload)
        if payload["messages"][-1]["role"] == "tool":
            return reply("已根据确认结果回答")
        return batch(
            ("set_current_job", {"job_id": str(inputs.user_job_id)}),
            ("list_jobs", {}),
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(f"{path}/messages", json=message_body("切过去看看"))
        )
        resumed = await async_client.post(
            f"{path}/actions/{card['action_id']}",
            json={"decision": "confirm"},
        )

    assert len(requests) == 2
    assert requests[1].get("tool_choice") == "none"
    assert done_of(resumed)["status"] == "budget_exhausted"
    assert _texts(resumed) == ["已根据确认结果回答"]


async def test_write_and_ask_batch_exhausted_together_answers_without_tools(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent_limits, "tool_calls", 1)
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        requests.append(payload)
        if payload["messages"][-1]["role"] == "tool":
            return reply("先按已完成的切换回答，不再继续提问")
        return batch(
            ("set_current_job", {"job_id": str(inputs.user_job_id)}),
            ("ask_user", {"questions": ["要不要看报告"]}),
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(f"{path}/messages", json=message_body("切岗并确认"))
        )
        resumed = await async_client.post(
            f"{path}/actions/{card['action_id']}",
            json={"decision": "confirm"},
        )

    assert len(requests) == 2
    assert requests[1].get("tool_choice") == "none"
    assert _payload(requests[1]["messages"][-1])["status"] == "tool_limit_reached"
    assert done_of(resumed)["status"] == "budget_exhausted"
    assert _texts(resumed) == ["先按已完成的切换回答，不再继续提问"]


async def test_draft_text_before_rejected_final_tools_emits_text_reset(
    async_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sign_in(async_client)
    path = await conversation(async_client)
    monkeypatch.setattr(settings.agent_limits, "tool_calls", 1)

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not [m for m in payload["messages"] if m["role"] == "tool"]:
            return batch(("list_jobs", {}), ("list_jobs", {}))
        return stream_response(
            {"role": "assistant", "content": "误发出来的草稿"},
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
            f"{path}/messages", json=message_body("查到超限还要调")
        )

    streamed = events(result)
    reset_idx = next(
        idx for idx, (name, _) in enumerate(streamed) if name == "text_reset"
    )
    rendered = ""
    for name, body in streamed:
        if name == "text_reset":
            rendered = ""
        elif name == "text":
            rendered += body["text"]
    messages = (await async_client.get(path)).json()["messages"]
    assert reset_idx < len(streamed) - 1
    assert rendered == messages[-1]["content"]
    assert rendered == "本轮额度已用完。已完成的步骤保留在对话中，可以发消息继续。"
