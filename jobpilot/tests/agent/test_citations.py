"""验证跨对话结构化引用编号、送达校验、断点恢复、跨轮隔离与删除随源。"""

from json import dumps, loads
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobpilot.api.deps import get_model_client
from jobpilot.config import settings
from jobpilot.db.account_export import export_business_records
from jobpilot.db.models import Message, MessageRole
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
)
from jobpilot.tests.platform.test_call_accounting import fake_upstream
from jobpilot.tests.tailoring.test_tailoring_graph import seed_inputs


@pytest.fixture
def ollama_inputs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    inputs: list[str] = []

    async def embed(
        _transport: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        assert request.url.path == "/api/embed"
        texts = loads(request.content)["input"]
        inputs.extend(texts)
        embeddings = [
            (
                [1, *([0] * 1023)]
                if "Temporal" in text
                or "工作流" in text
                or "高并发" in text
                or "分布式锁" in text
                else [0, 1, *([0] * 1022)]
            )
            for text in texts
        ]
        return httpx.Response(200, json={"embeddings": embeddings})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", embed)
    return inputs


def _tool_payload(message: dict) -> dict:
    content = message["content"]
    return loads(content[content.index("\n") + 1 : content.rindex("\n")])


def _citations_of(response: httpx.Response) -> list[dict]:
    items = [
        body["citations"] for name, body in events(response) if name == "citations"
    ]
    return items[-1] if items else []


async def test_central_ref_dedup_current_conv_isolation_and_locator_storage(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    ollama_inputs: list[str],
) -> None:
    await sign_in(async_client)
    conv_a = await conversation(async_client)
    conv_b = await conversation(async_client)
    target = await conversation(async_client)
    conv_a_id = conv_a.rsplit("/", 1)[-1]
    conv_b_id = conv_b.rsplit("/", 1)[-1]
    target_id = target.rsplit("/", 1)[-1]
    assert (
        await async_client.put(conv_a, json={"title": "木槿一面复盘"})
    ).status_code == 200
    assert (
        await async_client.put(conv_b, json={"title": "星光项目沟通"})
    ).status_code == 200

    seen_tools: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        messages = loads(request.content)["messages"]
        last = messages[-1]
        if last["role"] == "tool":
            seen_tools.extend(_tool_payload(m) for m in messages if m["role"] == "tool")
            step_count = sum(1 for m in messages if m["role"] == "tool")
            if step_count == 1:
                return batch(
                    (
                        "read_conversation_history",
                        {"conversation_id": conv_a_id, "start_seq": 1},
                    ),
                    (
                        "read_conversation_history",
                        {"conversation_id": conv_b_id, "start_seq": 1},
                    ),
                    ("read_conversation_history", {"start_seq": 1}),
                )
            return reply(
                "一面聊过 Temporal [S1]，星光也用过 Redis [S2]，还有误编 [S99]。"
            )
        if last.get("content", "").startswith("帮我核对之前的聊法"):
            return batch(("search_conversations", {"query": "Temporal"}))
        return reply()

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await async_client.post(
            f"{conv_a}/messages",
            json=message_body(
                "木槿一面重点问了 Temporal 状态机",
                attachments=[{"kind": "jd", "text": "附件里不该给引用号"}],
            ),
        )
        await app.state.run_launcher.wait_all()
        await async_client.post(
            f"{conv_b}/messages",
            json=message_body("星光项目当时主用 Redis 缓存"),
        )
        await app.state.run_launcher.wait_all()

        client_message_id = "00000000-0000-0000-0000-000000000501"
        res = await async_client.post(
            f"{target}/messages",
            json={
                "client_message_id": client_message_id,
                **message_body("帮我核对之前的聊法"),
            },
        )
        await app.state.run_launcher.wait_all()
        replay_res = await async_client.post(
            f"{target}/messages",
            json={
                "client_message_id": client_message_id,
                **message_body("帮我核对之前的聊法"),
            },
        )

    stream_names = [name for name, _ in events(res)]
    assert stream_names.index("citations") < stream_names.index("done")
    live_cits = _citations_of(res)
    assert [c["ref"] for c in live_cits] == ["S1", "S2"]
    assert live_cits[0]["title"] == "木槿一面复盘"
    assert "Temporal" in live_cits[0]["snippet"]
    assert live_cits[0]["source_deleted"] is False
    assert live_cits[1]["title"] == "星光项目沟通"

    # 幂等重放流也发出相同 citations。
    assert _citations_of(replay_res) == live_cits

    # 检查工具回包里的编号分配：search 与同消息历史共享 S1；附件与当前对话无 ref。
    search_res, hist_a, hist_b, hist_self = seen_tools[-4:]
    assert search_res["hits"][0]["ref"] == "S1"
    a_user_row = next(r for r in hist_a["rows"] if r["source"] == "user_body")
    a_att_row = next(r for r in hist_a["rows"] if r["source"] == "attachment")
    assert a_user_row["ref"] == "S1"
    assert "ref" not in a_att_row
    b_user_row = next(r for r in hist_b["rows"] if r["source"] == "user_body")
    assert b_user_row["ref"] == "S2"
    assert all("ref" not in row for row in hist_self["rows"])

    # 数据库只存定位，不存 title/snippet 副本。
    async with session_factory() as session:
        rows = list(
            await session.scalars(
                select(Message)
                .where(
                    Message.conversation_id == UUID(target_id),
                    Message.role == MessageRole.ASSISTANT,
                )
                .order_by(Message.seq)
            )
        )
    saved_cits = next(
        step["citations"] for step in rows[-1].steps_json if "citations" in step
    )
    assert [c["ref"] for c in saved_cits] == ["S1", "S2"]
    assert all("title" not in c and "snippet" not in c for c in saved_cits)

    detail = (await async_client.get(target)).json()
    assert detail["messages"][-1]["citations"] == live_cits


async def test_undelivered_truncated_ref_is_dropped_from_citations(
    async_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    ollama_inputs: list[str],
) -> None:
    await sign_in(async_client)
    conv_a = await conversation(async_client)
    conv_b = await conversation(async_client)
    target = await conversation(async_client)
    padding = "，补充细节" * 80
    seen_hits: list[list[dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        messages = loads(request.content)["messages"]
        last = messages[-1]
        if last["role"] == "tool":
            seen_hits.append(_tool_payload(last).get("hits", []))
            return reply("我引用了 [S1] 和 [S2]。")
        if last.get("content", "").startswith("搜两段"):
            return batch(("search_conversations", {"query": "工作流", "limit": 5}))
        return reply()

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await async_client.post(
            f"{conv_b}/messages",
            json=message_body(f"长工作流说明{padding}"),
        )
        await app.state.run_launcher.wait_all()
        await async_client.post(
            f"{conv_a}/messages",
            json=message_body("短工作流"),
        )
        await app.state.run_launcher.wait_all()
        monkeypatch.setattr(settings.agent_limits, "tool_result_bytes", 1300)
        res = await async_client.post(f"{target}/messages", json=message_body("搜两段"))
        await app.state.run_launcher.wait_all()

    assert len(seen_hits) == 1 and len(seen_hits[0]) == 1
    delivered_ref = seen_hits[0][0]["ref"]
    cits = _citations_of(res)
    assert [c["ref"] for c in cits] == [delivered_ref]
    detail = (await async_client.get(target)).json()
    assert detail["messages"][-1]["citations"] == cits


async def test_citations_survive_confirmation_card_pause_and_resume(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    ollama_inputs: list[str],
) -> None:
    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(session_factory, user_id)
    conv_a = await conversation(async_client)
    target = await conversation(async_client)
    assert (
        await async_client.put(conv_a, json={"title": "高并发项目历史"})
    ).status_code == 200

    def respond(request: httpx.Request) -> httpx.Response:
        messages = loads(request.content)["messages"]
        if not any(
            m["role"] == "user" and m.get("content", "").startswith("查高并发并切岗")
            for m in messages
        ):
            return reply()
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        if not tool_msgs:
            return batch(("search_conversations", {"query": "高并发"}))
        if len(tool_msgs) == 1:
            return batch(("set_current_job", {"job_id": str(inputs.user_job_id)}))
        return reply("切换后仍引用高并发经验 [S1]。")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await async_client.post(
            f"{conv_a}/messages", json=message_body("高并发架构优化过网关")
        )
        await app.state.run_launcher.wait_all()
        card = card_of(
            await async_client.post(
                f"{target}/messages", json=message_body("查高并发并切岗")
            )
        )
        resumed = await async_client.post(
            f"{target}/actions/{card['action_id']}",
            json={"decision": "confirm"},
        )
        await app.state.run_launcher.wait_all()

    assert done_of(resumed)["status"] == "succeeded"
    cits = _citations_of(resumed)
    assert [c["ref"] for c in cits] == ["S1"]
    assert cits[0]["title"] == "高并发项目历史"
    detail = (await async_client.get(target)).json()
    assert detail["messages"][-1]["citations"] == cits


async def test_deleted_source_cross_turn_strip_and_export_cleanliness(
    async_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    ollama_inputs: list[str],
) -> None:
    await sign_in(async_client)
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    conv_a = await conversation(async_client)
    target = await conversation(async_client)
    captured_turns: list[list[dict]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        messages = loads(request.content)["messages"]
        captured_turns.append(messages)
        last = messages[-1]
        if last["role"] == "tool":
            return reply("根据历史你做过分布式锁 [S1]。")
        if last.get("content", "").startswith("查分布式锁"):
            return batch(("search_conversations", {"query": "分布式锁"}))
        return reply("下一轮直接总结。")

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        await async_client.post(
            f"{conv_a}/messages", json=message_body("做过 Redis 分布式锁")
        )
        await app.state.run_launcher.wait_all()
        await async_client.post(f"{target}/messages", json=message_body("查分布式锁"))
        await app.state.run_launcher.wait_all()
        await async_client.post(f"{target}/messages", json=message_body("继续下一轮"))
        await app.state.run_launcher.wait_all()

    # 第二轮送给模型的上一轮 assistant 历史已剥离 [S1]。
    turn2_history = captured_turns[-1]
    prior_assistant = [
        m for m in turn2_history if m["role"] == "assistant" and m.get("content")
    ]
    assert prior_assistant
    assert all("[S1]" not in m["content"] for m in prior_assistant)

    # 导出数据不得包含来源对话的 title / snippet。
    async with session_factory() as session:
        exported = await export_business_records(session, user_id)
    assert "Redis 分布式锁" in dumps(exported, ensure_ascii=False, default=str)
    target_id = target.rsplit("/", 1)[-1]
    target_assistant = [
        m
        for m in exported["messages"]
        if str(m["conversation_id"]) == target_id and m["role"] == "assistant"
    ]
    assert target_assistant
    for msg in target_assistant:
        for step in msg["steps_json"]:
            if "citations" in step:
                assert all(
                    "title" not in c and "snippet" not in c for c in step["citations"]
                )

    # 删除来源对话后，引用实时解析为 source_deleted: True。
    assert (await async_client.delete(conv_a)).status_code == 204
    detail = (await async_client.get(target)).json()
    first_assistant = next(
        m for m in detail["messages"] if m["role"] == "assistant" and m.get("citations")
    )
    cit = first_assistant["citations"][0]
    assert cit["ref"] == "S1"
    assert cit["source_deleted"] is True
    assert cit.get("title") is None
    assert cit.get("snippet") is None
