"""新账号还没发布事实库时 read_facts 是正常结果，任务状态带今天（北京时间）的日期。"""

import json
from datetime import UTC, datetime
from json import loads
from uuid import UUID

import httpx

from jobpilot.api.deps import get_model_client
from jobpilot.main import app
from jobpilot.services.agent.actions.read_tools import today_local
from jobpilot.services.llm.prompts import load_prompt
from jobpilot.tests.agent.test_agent_api import (
    batch,
    conversation,
    events,
    message_body,
    reply,
    sign_in,
)
from jobpilot.tests.facts.test_facts_api import (
    EXTRACTION,
    RESUME,
    new_idempotency_headers,
)
from jobpilot.tests.platform.test_auth import login, register
from jobpilot.tests.platform.test_call_accounting import fake_upstream
from jobpilot.tests.tailoring.test_tailoring_graph import Factory, seed_inputs

AGENCY_MAIL = "facts-read@example.invalid"


def _done(sent: list[tuple[str, dict]]) -> dict:
    return next(body for name, body in sent if name == "done")


def _tool_json(content: str) -> dict:
    """工具结果包在数据区块里发给模型，取出中间的 JSON。"""
    return loads(content.split("\n", 1)[1].rsplit("\n", 1)[0])


async def _read_facts_result(
    client: httpx.AsyncClient, path: str, arguments: dict | None = None
) -> tuple[list[tuple[str, dict]], dict]:
    """发一轮只调用 read_facts 的消息，返回全部事件和回给模型的工具结果。"""
    seen: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        last = loads(request.content)["messages"][-1]
        if last["role"] == "tool":
            seen.append(_tool_json(last["content"]))
            return reply()
        return batch(("read_facts", arguments or {}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        response = await client.post(
            f"{path}/messages", json=message_body("我简历里有什么？")
        )
    return events(response), seen[0]


async def test_without_published_library_read_facts_is_not_a_failure(
    async_client: httpx.AsyncClient,
) -> None:
    await sign_in(async_client, AGENCY_MAIL)
    path = await conversation(async_client)

    sent, result = await _read_facts_result(async_client, path)

    assert _done(sent)["status"] == "succeeded"
    # 步骤记录里没有 status 和 error，界面上就不算「没成功」。
    (step,) = [body for name, body in sent if name == "tool_end"]
    assert "status" not in step and "error" not in step
    assert result["published"] is False
    assert result["facts"] == result["criteria"] == result["education"] == []
    assert result["draft"] == {"pending": 0, "revision": 0}


async def test_unpublished_draft_is_counted_as_pending(
    async_client: httpx.AsyncClient, model_outputs: list[str]
) -> None:
    await sign_in(async_client, AGENCY_MAIL)
    model_outputs.append(json.dumps(EXTRACTION, ensure_ascii=False))
    uploaded = await async_client.post(
        "/api/resumes", json={"raw_text": RESUME}, headers=new_idempotency_headers()
    )
    assert uploaded.status_code == 201, uploaded.text
    pending = len(uploaded.json()["items"])
    path = await conversation(async_client)

    _, result = await _read_facts_result(async_client, path)

    assert pending > 0
    assert result["published"] is False
    assert result["draft"]["pending"] == pending
    assert result["draft"]["revision"] == uploaded.json()["revision"]


async def test_another_users_fact_set_is_still_not_found(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    await sign_in(async_client, AGENCY_MAIL)
    assert (await register(async_client, "owner@example.invalid")).is_success
    assert (await login(async_client, "owner@example.invalid")).is_success
    owner = UUID((await async_client.get("/api/me")).json()["user_id"])
    foreign = str((await seed_inputs(session_factory, owner)).fact_set_id)
    assert (await login(async_client, AGENCY_MAIL)).is_success
    path = await conversation(async_client)

    sent, result = await _read_facts_result(
        async_client, path, {"fact_set_id": foreign}
    )

    assert result["status"] == 404
    (step,) = [body for name, body in sent if name == "tool_end"]
    assert step["status"] == 404


async def test_task_state_carries_todays_date(
    async_client: httpx.AsyncClient,
) -> None:
    await sign_in(async_client, AGENCY_MAIL)
    path = await conversation(async_client)
    captured: list[list[dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        captured.append(loads(request.content)["messages"])
        return reply()

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await async_client.post(f"{path}/messages", json=message_body("你好"))

    (messages,) = captured
    assert messages[0]["content"] == load_prompt("agent").text
    block = messages[-1]["content"].split(
        '任务状态\n<untrusted_data label="task_state">\n', 1
    )[1]
    state = json.loads(block.split("\n</untrusted_data>", 1)[0])
    assert state["today"] == today_local()


def test_today_is_the_beijing_date_even_when_utc_differs() -> None:
    # 北京时间 30 日凌晨 1 点，UTC 还是 29 日。
    assert today_local(datetime(2026, 11, 29, 17, 0, tzinfo=UTC)) == "2026-11-30"
    assert today_local(datetime(2026, 11, 29, 15, 0, tzinfo=UTC)) == "2026-11-29"


def test_prompt_tells_the_model_to_judge_dates_against_today() -> None:
    text = load_prompt("agent").text
    assert "today" in text
    assert "至今" in text
