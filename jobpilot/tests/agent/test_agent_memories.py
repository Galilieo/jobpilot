"""通过对话与假模型验证自动记录、撤销和冻结快照。"""

import asyncio
from json import dumps, loads

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobpilot.api.deps import get_model_client
from jobpilot.db.memory_schema import MEMORY_AUTO_MAX_BODY_CHARS
from jobpilot.main import app
from jobpilot.services.llm.prompts import load_prompt
from jobpilot.tests.agent.test_agent_api import (
    batch,
    card_of,
    conversation,
    done_of,
    events,
    message_body,
    reply,
    sign_in,
)
from jobpilot.tests.jobs.test_jobs_api import JD, OUTPUT
from jobpilot.tests.platform.test_call_accounting import (
    completion_response,
    fake_upstream,
)

QUOTE = "我不投外包"
CONTENT = "不投外包公司"


def remember(quote: str = QUOTE, **changes):
    return "remember", {
        "category": "job_pref",
        "content": CONTENT,
        "quote": quote,
        **changes,
    }


async def send(client: httpx.AsyncClient, path: str, text: str, **fields):
    return await client.post(f"{path}/messages", json=message_body(text, **fields))


async def call(client: httpx.AsyncClient, path: str, text: str, *calls, **fields):
    def respond(request: httpx.Request):
        messages = loads(request.content)["messages"]
        return reply() if messages[-1]["role"] == "tool" else batch(*calls)

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await send(client, path, text, **fields)
    emitted = events(result)
    assert not any(event == "confirm" for event, _ in emitted)
    return [data for event, data in emitted if event == "tool_end"]


async def entries(client: httpx.AsyncClient) -> list[dict]:
    return (await client.get("/api/memories")).json()["entries"]


@pytest.mark.parametrize(
    ("body", "attachments"), [("你好", []), ("看附件", [{"text": QUOTE}])]
)
async def test_source_must_be_exact_current_body(
    async_client: httpx.AsyncClient, body: str, attachments: list
):
    await sign_in(async_client)
    path = await conversation(async_client)
    async with fake_upstream(lambda _: reply()) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await send(async_client, path, QUOTE)
    (step,) = await call(async_client, path, body, remember(), attachments=attachments)
    assert step["status"] == 422
    assert await entries(async_client) == []


@pytest.mark.parametrize("parse_first", [True, False])
async def test_body_used_as_jd_turns_remember_into_card(
    async_client: httpx.AsyncClient, parse_first: bool
):
    # 正文当 JD 用过，偏好句仍可能是用户本人说的：交给用户确认，不直接拒绝。
    await sign_in(async_client)
    path = await conversation(async_client)
    parse = ("parse_jd", {"source": "message"})

    def respond(request: httpx.Request):
        payload = loads(request.content)
        if not payload.get("stream"):
            return completion_response(dumps(OUTPUT))
        tools = [m for m in payload["messages"] if m["role"] == "tool"]
        if not parse_first:
            return reply() if tools else batch(remember(), parse)
        if not tools:
            return batch(parse)
        return reply() if len(tools) > 1 else batch(remember())

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        # 同批调用时用短正文：长度本身不触发出卡，只靠「正文当 JD 用」这一条。
        body = f"{JD}\n{QUOTE}。" if parse_first else f"{QUOTE}。"
        card = card_of(await send(async_client, path, body))
        assert card["tool"] == "remember"
        assert await entries(async_client) == []
        confirmed = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
    assert done_of(confirmed)["status"] == "succeeded"
    (saved,) = await entries(async_client)
    assert saved["content"] == CONTENT


async def test_record_duplicate_and_undo_add_replace_forget(
    async_client: httpx.AsyncClient,
):
    await sign_in(async_client)
    path = await conversation(async_client)
    first, duplicate = await call(async_client, path, QUOTE, remember(), remember())
    assert first["detail"]["quote"] == QUOTE
    assert duplicate["status"] == "exists"
    (saved,) = await entries(async_client)
    memory_id = saved["memory_id"]
    assert saved["content"] == CONTENT
    assert saved["conversation_title"]
    assert saved["source"]["quote"] == QUOTE

    new_quote = "我优先投自研岗"
    (replacement,) = await call(
        async_client,
        path,
        new_quote,
        remember(new_quote, content=new_quote, replaces=memory_id[:8]),
    )
    assert replacement["memory_id"] == memory_id
    assert (await entries(async_client))[0]["revision"] == 2
    undo_replace = f"/api/actions/{replacement['detail']['action_id']}/undo"
    assert (await async_client.post(undo_replace)).json()["result"]["revision"] == 3
    assert (await async_client.post(undo_replace)).json()["result"]["revision"] == 3
    assert (await entries(async_client))[0]["content"] == CONTENT

    forget = ("forget", {"memory_id": memory_id, "quote": "忘掉外包偏好"})
    async with fake_upstream(
        lambda request: (
            reply()
            if loads(request.content)["messages"][-1]["role"] == "tool"
            else batch(forget)
        )
    ) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        forget_response = await send(async_client, path, "忘掉外包偏好")
        card = card_of(forget_response)
        assert card["tool"] == "forget"
        assert card["args"]["content"] == CONTENT
        assert card["args"]["quote"] == "忘掉外包偏好"
        assert len(await entries(async_client)) == 1
        confirmed = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
    assert done_of(confirmed)["status"] == "succeeded"
    assert await entries(async_client) == []
    assert (await async_client.post(f"/api/actions/{card['action_id']}/undo")).json()[
        "result"
    ]["revision"] == 5
    assert (await entries(async_client))[0]["content"] == CONTENT
    assert set((await async_client.get(path)).json()["undone_record_actions"]) == {
        replacement["detail"]["action_id"],
        card["action_id"],
    }

    (new,) = await call(async_client, path, QUOTE, remember(content="排除劳务派遣"))
    undo_add = await async_client.post(
        f"/api/actions/{new['detail']['action_id']}/undo"
    )
    assert undo_add.json()["result"]["revision"] == 2
    assert len(await entries(async_client)) == 1


@pytest.mark.parametrize(
    ("body", "quote"),
    [
        ("不要忘掉外包那条", "忘掉外包那条"),
        ("我接受外包，但仅限暑期岗。", "我接受外包"),
    ],
)
async def test_partial_sentence_quote_is_rejected(
    async_client: httpx.AsyncClient, body: str, quote: str
):
    await sign_in(async_client)
    path = await conversation(async_client)
    (step,) = await call(async_client, path, body, remember(quote))
    assert step["status"] == 422
    assert await entries(async_client) == []


async def test_suspicious_body_and_attachments_require_confirmation_card(
    async_client: httpx.AsyncClient,
):
    await sign_in(async_client)
    path = await conversation(async_client)
    long_jd = "岗位职责：负责后端开发。" * 25 + "\n" + QUOTE
    assert len(long_jd) > MEMORY_AUTO_MAX_BODY_CHARS

    def respond(request: httpx.Request):
        messages = loads(request.content)["messages"]
        if messages[-1]["role"] == "tool":
            return reply()
        return batch(remember())

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        first = await send(async_client, path, long_jd)
        card = card_of(first)
        assert card["tool"] == "remember"
        assert card["args"]["content"] == CONTENT
        assert card["args"]["quote"] == QUOTE
        assert await entries(async_client) == []
        confirmed = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
        assert done_of(confirmed)["status"] == "succeeded"
        (saved,) = await entries(async_client)
        assert saved["content"] == CONTENT
        undo = await async_client.post(f"/api/actions/{card['action_id']}/undo")
        assert undo.status_code == 200
        assert await entries(async_client) == []

        with_attachment = await send(
            async_client, path, QUOTE, attachments=[{"text": "岗位附件文本"}]
        )
        att_card = card_of(with_attachment)
        assert att_card["tool"] == "remember"
        rejected = await async_client.post(
            f"{path}/actions/{att_card['action_id']}", json={"decision": "reject"}
        )
        assert done_of(rejected)["status"] == "succeeded"
        assert await entries(async_client) == []


async def test_external_tool_in_same_turn_forces_confirmation_card(
    async_client: httpx.AsyncClient,
):
    await sign_in(async_client)
    other_path = await conversation(async_client)
    path = await conversation(async_client)
    other_id = other_path.rsplit("/", 1)[-1]

    def respond(request: httpx.Request):
        messages = loads(request.content)["messages"]
        if messages[-1]["role"] == "tool":
            if len([m for m in messages if m["role"] == "tool"]) == 1:
                return batch(remember())
            return reply()
        return batch(
            (
                "read_conversation_history",
                {"conversation_id": other_id, "start_seq": 1},
            )
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await send(async_client, other_path, "旧对话里的内容")
        res = await send(async_client, path, QUOTE)
        card = card_of(res)
        assert card["tool"] == "remember"
        assert await entries(async_client) == []
        confirmed = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
    assert done_of(confirmed)["status"] == "succeeded"
    assert len(await entries(async_client)) == 1


async def test_undo_races_page_write_and_writing_preference_can_undo(
    async_client: httpx.AsyncClient,
):
    await sign_in(async_client)
    path = await conversation(async_client)
    quote = "以后简历写得朴实一些"
    tool = (
        "set_writing_preference",
        {"field": "tone", "value": "平实", "quote": quote},
    )
    (set_step,) = await call(async_client, path, quote, tool)
    assert set_step["status"] == "preference_set"
    undo_path = f"/api/actions/{set_step['detail']['action_id']}/undo"
    assert (await async_client.post(undo_path)).json()["result"]["revision"] == 2
    assert (await async_client.get("/api/writing-preference")).json()["values"][
        "tone"
    ] is None
    (first,) = await call(async_client, path, QUOTE, remember())
    (row,) = await entries(async_client)
    results = await asyncio.gather(
        async_client.put(
            f"/api/memories/{row['memory_id']}",
            json={
                "expected_revision": 1,
                "content": "排除兼职",
                "category": "job_pref",
            },
        ),
        async_client.post(f"/api/actions/{first['detail']['action_id']}/undo"),
    )
    assert sorted(response.status_code for response in results) == [200, 409]


async def test_record_budget_includes_entries_and_limits_successful_writes(
    async_client: httpx.AsyncClient,
):
    await sign_in(async_client)
    path = await conversation(async_client)
    steps = await call(
        async_client,
        path,
        QUOTE,
        *(remember(content=char) for char in ("甲", "乙", "丙", "丁")),
    )
    assert [step["status"] for step in steps] == [
        "remembered",
        "remembered",
        "remembered",
        422,
    ]
    for index in range(7):
        assert (
            await async_client.post(
                "/api/memories",
                json={"category": "job_pref", "content": str(index) * 200},
            )
        ).is_success
    records = []

    def respond(request: httpx.Request):
        messages = loads(request.content)["messages"]
        if messages[-1]["role"] == "tool":
            records.append(
                loads(messages[-1]["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
            )
            return reply()
        return batch(remember(content="甲" * 150))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        result = await send(async_client, path, QUOTE)
    assert done_of(result)["status"] == "succeeded"
    assert len(records[0]["entries"]) == 10
    assert records[0]["status"] == 409


async def test_snapshot_rebuilds_next_turn_when_memories_change(
    async_client: httpx.AsyncClient,
):
    await sign_in(async_client)
    conv_a = await conversation(async_client)
    conv_b = await conversation(async_client)
    captured: list[list[dict]] = []

    def respond(request: httpx.Request):
        payload = loads(request.content)
        if payload.get("stream"):
            captured.append(payload["messages"])
            if payload["messages"][-1]["content"].startswith(QUOTE):
                return batch(remember())
        return reply()

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        res_a = await send(async_client, conv_a, QUOTE)
        assert done_of(res_a)["status"] == "succeeded"
        action_id = next(
            data["detail"]["action_id"]
            for name, data in events(res_a)
            if name == "tool_end" and data["tool"] == "remember"
        )
        assert (
            done_of(await send(async_client, conv_b, "B 第一轮"))["status"]
            == "succeeded"
        )
        assert len(captured[-1]) == 3
        assert CONTENT in captured[-1][1]["content"]
        prefix_before = captured[-1][:2]
        assert (
            done_of(await send(async_client, conv_b, "B 第二轮"))["status"]
            == "succeeded"
        )
        assert captured[-1][:2] == prefix_before

        assert (
            await async_client.post(f"/api/actions/{action_id}/undo")
        ).status_code == 200
        assert (
            done_of(await send(async_client, conv_a, "A 下一轮"))["status"]
            == "succeeded"
        )
        assert all(
            CONTENT not in msg["content"]
            for msg in captured[-1]
            if isinstance(msg.get("content"), str)
        )
        assert all(msgs[0]["content"] == load_prompt("agent").text for msgs in captured)
        assert (
            done_of(await send(async_client, conv_b, "B 下一轮"))["status"]
            == "succeeded"
        )
        assert all(
            CONTENT not in msg["content"]
            for msg in captured[-1]
            if isinstance(msg.get("content"), str)
        )
        conv_c = await conversation(async_client)
        assert (
            done_of(await send(async_client, conv_c, "C 新开"))["status"] == "succeeded"
        )
        assert all(
            CONTENT not in msg["content"]
            for msg in captured[-1]
            if isinstance(msg.get("content"), str)
        )


async def test_record_memory_succeeds_after_confirmation_card_resume(
    async_client: httpx.AsyncClient,
    session_factory,
):
    from datetime import UTC, datetime
    from uuid import UUID

    from jobpilot.db.models import FactSet, ResumeDocument
    from jobpilot.tests.tailoring.test_tailored_resumes_api import _seed_tailored_resume

    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    async with session_factory.begin() as db:
        doc = ResumeDocument(user_id=user_id, raw_text="合成简历")
        fact_set = FactSet(user_id=user_id, version=1)
        db.add_all([doc, fact_set])
        await db.flush()
        job_id, _ = await _seed_tailored_resume(
            db,
            user_id,
            doc_id=doc.doc_id,
            fact_set_id=fact_set.fact_set_id,
            job_title="后端实习",
            job_company="示例公司",
            version_number=1,
            created_at=datetime.now(UTC),
        )
    conv = await async_client.post(
        "/api/conversations", json={"current_job_id": str(job_id)}
    )
    path = f"/api/conversations/{conv.json()['conversation_id']}"
    body = "我刚投了这个岗位。我不投外包"

    def respond(request: httpx.Request):
        messages = loads(request.content)["messages"]
        last = messages[-1]
        if last["role"] == "tool":
            tools_seen = [m for m in messages if m["role"] == "tool"]
            if len(tools_seen) == 1:
                return batch(remember())
            return reply("已记录投递并记住偏好")
        return batch(("record_application", {}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        first = await send(async_client, path, body)
        card = card_of(first)
        assert card["tool"] == "record_application"
        resumed = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
    assert done_of(resumed)["status"] == "succeeded"
    (saved,) = await entries(async_client)
    assert saved["content"] == CONTENT
    assert len((await async_client.get("/api/applications")).json()) == 1


async def test_record_memory_rejects_when_confirmation_card_still_pending(
    async_client: httpx.AsyncClient,
    session_factory,
):
    from uuid import UUID

    from jobpilot.db.conversations import owned_agent_run
    from jobpilot.services.agent.actions.memory_actions import (
        RememberArgs,
        record_memory,
    )
    from jobpilot.services.agent.types import AgentDeps, ToolCall, ToolContext

    await sign_in(async_client)
    path = await conversation(async_client)
    conv_id = UUID(path.rsplit("/", 1)[-1])
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])

    async with fake_upstream(
        lambda _: batch(("ask_user", {"questions": ["哪家公司？"]}))
    ) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        first = await send(async_client, path, QUOTE)
        card = card_of(first)

    async with session_factory() as db:
        run = await owned_agent_run(user_id, db, conv_id, UUID(card["run_id"]))
        assert run is not None
        deps = AgentDeps(
            session_factory,
            fake,
            user_id,
            conv_id,
            run.run_id,
            lambda *_: None,
            0.0,
            60.0,
        )
        ctx = ToolContext(
            deps,
            ToolCall(call_id="c1", name="remember", arguments="{}", key="1:0:c1"),
        )
        res = await record_memory(
            ctx, RememberArgs(category="job_pref", content=CONTENT, quote=QUOTE)
        )
    assert res["status"] == 409
    assert await entries(async_client) == []


async def test_memory_overflow_caps_entries_and_uses_safe_tool_serialization(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from uuid import UUID

    from jobpilot.db.models import Memory

    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    async with session_factory.begin() as session:
        for index in range(60):
            body = (
                f"联系方式13812345678偏好{index:02d}" + "甲" * 10
                if index == 0
                else f"偏好{index:02d}" + "甲" * 21
            )
            session.add(
                Memory(
                    user_id=user_id,
                    category="job_pref",
                    content=body,
                    source={"kind": "manual"},
                )
            )
    path = await conversation(async_client)
    seen_tools: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        messages = loads(request.content)["messages"]
        if messages[-1]["role"] == "tool":
            seen_tools.append(messages[-1]["content"])
            return reply("记忆已满")
        return batch(remember())

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        res = await send(async_client, path, QUOTE)

    assert done_of(res)["status"] == "succeeded"
    assert len(seen_tools) == 1
    assert "13812345678" not in seen_tools[0]
    payload = loads(seen_tools[0].splitlines()[1])
    assert payload["status"] == 409
    if "entries" in payload:
        assert len(payload["entries"]) <= 50


async def test_quote_about_a_single_job_needs_card_with_scope_warning(
    async_client: httpx.AsyncClient,
):
    # 「这家」只说当前岗位，短而干净的正文也不能直接记成长期偏好。
    await sign_in(async_client)
    path = await conversation(async_client)
    quote = "这家我不考虑外包。"

    def respond(request: httpx.Request):
        messages = loads(request.content)["messages"]
        return reply() if messages[-1]["role"] == "tool" else batch(remember(quote))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(await send(async_client, path, quote))
    assert card["tool"] == "remember"
    assert card["args"]["scope_warning"]
    assert await entries(async_client) == []


async def test_quote_about_preferred_cities_needs_card_with_scope_warning(
    async_client: httpx.AsyncClient,
):
    # 「我只看上海」说的是意向城市，属于求职条件：不自动记成长期偏好，出卡并提示。
    # 来源：任务 AB 开发集 e8-dev-06。
    await sign_in(async_client)
    path = await conversation(async_client)
    quote = "我只看上海的岗位。"

    def respond(request: httpx.Request):
        messages = loads(request.content)["messages"]
        return reply() if messages[-1]["role"] == "tool" else batch(remember(quote))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(await send(async_client, path, quote))
    assert card["tool"] == "remember"
    assert "求职条件" in card["args"]["scope_warning"]
    assert await entries(async_client) == []
