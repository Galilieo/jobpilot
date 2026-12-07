"""Agent 的事实库工具：导入简历、改草稿（自动）、发布确认卡，
以及撤销和程序校验。

假上游按脚本回放 Agent 的每一步，拆分简历那次调用返回固定的模型输出。
判定一律读页面接口 /api/facts 看到的数据库状态，不看模型在回复里说了什么。
"""

import json
from itertools import count
from json import dumps, loads

import httpx
import pytest
from sqlalchemy import select

from jobpilot.api.deps import get_model_client
from jobpilot.db.models import AgentAction, ResumeDocument
from jobpilot.main import app
from jobpilot.services.agent.actions.read_tools import read_fact_draft
from jobpilot.services.agent.tools import TOOLS, ToolCategory, _register
from jobpilot.services.agent.types import ToolArgs
from jobpilot.tests.agent.test_agent_api import (
    conversation,
    events,
    message_body,
    reply,
    sign_in,
)
from jobpilot.tests.agent.test_agent_gateway import stream_response
from jobpilot.tests.jobs.test_jobs_api import OUTPUT
from jobpilot.tests.platform.test_auth import login, register
from jobpilot.tests.platform.test_call_accounting import (
    completion_response,
    fake_upstream,
)
from jobpilot.tests.tailoring.test_tailoring_graph import Factory

MAIL = "fact-tools@example.invalid"
EXPERIENCE = "课程排班面板"
RESUME_LINES = [
    "项目｜课程排班面板",
    "负责实现按周次筛选课程的功能",
    "优化查询后响应时间降低 30%",
    "整理了接口文档",
]
RESUME_TEXT = "\n".join(RESUME_LINES) + "\n"
CLEAN = "实现按周次筛选课程的功能"
UNSTATED = "优化查询后响应时间降低 30%"
FLAGGED = "优化查询后响应时间降低 50%"  # 数字和原文对不上：可以勾，默认不勾
LOST = "主导了缓存重构"  # 原文里找不到：不能勾
EXTRACTION = {
    "experiences": [
        {
            "name": EXPERIENCE,
            "section": "project",
            "heading_quote": "项目｜课程排班面板",
            "facts": [
                {
                    "kind": "action",
                    "responsibility": "own",
                    "responsibility_stated": True,
                    "text": CLEAN,
                    "has_number": False,
                    "source_quote": "负责实现按周次筛选课程的功能",
                },
                {
                    "kind": "result",
                    "responsibility": "participate",
                    "responsibility_stated": False,
                    "text": UNSTATED,
                    "has_number": True,
                    "source_quote": "优化查询后响应时间降低 30%",
                },
                {
                    "kind": "result",
                    "responsibility": "participate",
                    "responsibility_stated": True,
                    "text": FLAGGED,
                    "has_number": True,
                    "source_quote": "优化查询后响应时间降低 30%",
                },
                {
                    "kind": "action",
                    "responsibility": "lead",
                    "responsibility_stated": True,
                    "text": LOST,
                    "has_number": False,
                    "source_quote": "主导了缓存重构",
                },
            ],
        }
    ]
}
QUESTION = f"「{EXPERIENCE}」里没写明职责的那条事实，是你主导、负责还是参与？"
_ids = count()


def _batch(*calls: tuple[str, dict]) -> httpx.Response:
    items = [
        {
            "index": index,
            "type": "function",
            "id": f"fact-call-{next(_ids)}",
            "function": {"name": name, "arguments": dumps(arguments)},
        }
        for index, (name, arguments) in enumerate(calls)
    ]
    return stream_response(
        {"role": "assistant", "tool_calls": items}, finish_reason="tool_calls"
    )


def _tool_json(content: str) -> dict:
    """工具结果包在数据区块里发给模型，取出中间的 JSON。"""
    return loads(content.split("\n", 1)[1].rsplit("\n", 1)[0])


class Upstream:
    """按顺序回放 Agent 的每一步；业务子调用按数据标签返回固定输出。

    results 按工具名记下回给模型的工具结果，requests 记下每次 Agent 请求的消息列表。
    步骤用完还被调用就报错，说明 Agent 多走了步。
    """

    def __init__(self, steps: list) -> None:
        self.steps = list(steps)
        self.results: dict[str, list[dict]] = {}
        self.requests: list[list[dict]] = []
        self.names: dict[str, str] = {}
        self.seen: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            if b'label=\\"jd\\"' in request.content:
                return completion_response(json.dumps(OUTPUT))
            return completion_response(json.dumps(EXTRACTION, ensure_ascii=False))
        self.requests.append(payload["messages"])
        for item in payload["messages"]:
            if item["role"] == "assistant":
                for call in item.get("tool_calls") or []:
                    self.names[call["id"]] = call["function"]["name"]
        # 同一次模型输出里的几个调用，工具结果会一起回来；每条只记第一次见到的时候。
        for item in payload["messages"]:
            if item["role"] == "tool" and item["tool_call_id"] not in self.seen:
                self.seen.add(item["tool_call_id"])
                name = self.names[item["tool_call_id"]]
                self.results.setdefault(name, []).append(_tool_json(item["content"]))
        assert self.steps, "假上游的步骤已经用完，Agent 还在调用模型"
        step = self.steps.pop(0)
        return reply(step) if isinstance(step, str) else _batch(*step)


async def run_with(client: httpx.AsyncClient, upstream: Upstream, work):
    """换上假上游执行 work，返回 work 的结果（通常是发布卡的 ID）。"""
    async with fake_upstream(upstream) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        return await work()


async def send(
    client: httpx.AsyncClient, path: str, content: str, attachments: list | None = None
) -> list[tuple[str, dict]]:
    return events(
        await client.post(
            f"{path}/messages",
            json=message_body(content, attachments=attachments or []),
        )
    )


def done_of(sent: list[tuple[str, dict]]) -> dict:
    return next(body for name, body in sent if name == "done")


def card_of(sent: list[tuple[str, dict]]) -> dict:
    return next(body for name, body in sent if name == "confirm")


def step_of(sent: list[tuple[str, dict]], tool: str) -> dict:
    return next(
        body for name, body in sent if name == "tool_end" and body["tool"] == tool
    )


def error_of(sent: list[tuple[str, dict]]) -> dict | None:
    return next((body for name, body in sent if name == "error"), None)


def fact_entries(card: dict) -> list[dict]:
    return [item for group in card["args"]["groups"] for item in group["items"]]


def default_ids(card: dict) -> list[str]:
    return [
        item["lineage_id"] for item in fact_entries(card) if item["default_checked"]
    ]


def entry_of(card: dict, text: str) -> dict:
    return next(item for item in fact_entries(card) if item["text"] == text)


async def decide(
    client: httpx.AsyncClient, path: str, card: dict, body: dict
) -> list[tuple[str, dict]]:
    response = await client.post(f"{path}/actions/{card['action_id']}", json=body)
    return events(response)


async def library(client: httpx.AsyncClient) -> dict:
    return (await client.get("/api/facts")).json()


def draft_texts(state: dict) -> list[str]:
    return sorted(item["text"] for item in state["draft"]["items"])


async def published_texts(client: httpx.AsyncClient) -> list[str]:
    return [fact["text"] for fact in (await library(client))["facts"]]


async def start(client: httpx.AsyncClient) -> str:
    await sign_in(client, MAIL)
    return await conversation(client)


# 正文里简历前后可能有请求语，首尾行界定哪一段是简历。
IMPORT_ARGS = {
    "source": "message",
    "first_line": RESUME_LINES[0],
    "last_line": RESUME_LINES[-1],
}
IMPORT = [("import_resume", IMPORT_ARGS)]


async def import_resume_text(client: httpx.AsyncClient, path: str) -> Upstream:
    """新账号在对话里贴简历，Agent 调用 import_resume。"""
    upstream = Upstream([IMPORT, "简历已经拆成草稿。"])
    await run_with(
        client,
        upstream,
        lambda: send(client, path, f"{RESUME_TEXT}\n建立我的事实库"),
    )
    return upstream


# ---------- 端到端 ----------


async def test_new_account_imports_asks_answers_publishes_and_undoes(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [
            IMPORT,
            [("ask_user", {"questions": [QUESTION]})],
            # 模型自己填了 lead；用户在卡上答的是「参与」，以用户为准。
            [
                (
                    "edit_fact_draft",
                    {
                        "operation": "set_responsibility",
                        "experience": EXPERIENCE,
                        "responsibility": "lead",
                        "expected_revision": 1,
                    },
                )
            ],
            [("publish_facts", {"expected_revision": 2})],
            "事实库已发布。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, f"{RESUME_TEXT}\n建立我的事实库")
        imported = upstream.results["import_resume"][0]
        assert imported["status"] == "imported", imported
        assert imported["extracted"] == 4 and imported["revision"] == 1
        assert imported["needs_review"] == {
            "number_not_in_quote": 1,
            "quote_not_found": 1,
            "responsibility_unstated": 1,
        }
        assert imported["responsibility_questions"] == [EXPERIENCE]
        assert step_of(sent, "import_resume")["detail"] == {
            "extracted": 4,
            "needs_review": 3,
            "questions": 1,
        }
        state = await library(async_client)
        # 只进草稿：没有确认卡，也没有已发布版本。
        assert state["fact_set"] is None
        assert len(state["draft"]["items"]) == 4

        card = card_of(sent)
        assert card["tool"] == "ask_user"
        (question,) = card["args"]["questions"]
        assert EXPERIENCE in question["text"]
        sent = await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "answers": {question["question_id"]: "参与"}},
        )
        changed = upstream.results["edit_fact_draft"][0]
        assert changed["status"] == "changed" and changed["changed"] == 1
        assert changed["responsibility"] == "participate"
        assert changed["revision"] == 2
        # 改草稿不出卡，但留下可以撤销的记录。
        step = step_of(sent, "edit_fact_draft")
        assert step["detail"]["operation"] == "set_responsibility"
        assert step["detail"]["action_id"] == changed["action_id"]
        assert (await library(async_client))["fact_set"] is None

        card = card_of(sent)
        assert card["tool"] == "publish_facts"
        args = card["args"]
        assert args["base_fact_set_id"] is None and args["expected_revision"] == 2
        (group,) = args["groups"]
        assert group["experience"] == EXPERIENCE and group["section"] == "project"
        clean = entry_of(card, CLEAN)
        assert (
            clean["change"] == "add"
            and clean["default_checked"]
            and clean["selectable"]
        )
        assert clean["source"] == "resume"
        assert clean["source_quote"] == "负责实现按周次筛选课程的功能"
        # 回答过职责、没有别的原因：默认勾选。
        answered = entry_of(card, UNSTATED)
        assert answered["default_checked"] and answered["review_reasons"] == []
        flagged = entry_of(card, FLAGGED)
        assert flagged["selectable"] and not flagged["default_checked"]
        assert flagged["review_reasons"] == ["number_not_in_quote"]
        lost = entry_of(card, LOST)
        assert not lost["selectable"] and not lost["default_checked"]
        assert lost["review_reasons"] == ["quote_not_found"]
        assert (await library(async_client))["fact_set"] is None

        # 只勾没有核对原因的条目确认。
        sent = await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "item_ids": default_ids(card)},
        )
        assert done_of(sent)["status"] == "succeeded"
        assert error_of(sent) is None
        published = upstream.results["publish_facts"][0]
        assert published["version"] == 1 and published["facts"] == 2
        assert card["undoable"] is True
        return card["action_id"]

    card_id = await run_with(async_client, upstream, work)
    state = await library(async_client)
    assert [fact["text"] for fact in state["facts"]] == [CLEAN, UNSTATED]
    assert state["fact_set"]["version"] == 1
    # 没勾的两条留在草稿里，仍然是待确认。
    assert draft_texts(state) == sorted([FLAGGED, LOST])
    assert {item["status"] for item in state["draft"]["items"]} == {"pending"}

    undo = await async_client.post(f"/api/actions/{card_id}/undo")
    assert undo.status_code == 200, undo.text
    state = await library(async_client)
    # 撤销发布：再发布一个内容等于上一版（这里是没有版本）的新版本。
    assert state["facts"] == [] and state["fact_set"]["version"] == 2
    # 草稿恢复到发布之前：四条都回来待确认。
    assert draft_texts(state) == sorted([CLEAN, UNSTATED, FLAGGED, LOST])
    assert {item["status"] for item in state["draft"]["items"]} == {"pending"}


async def test_flagged_item_is_published_only_when_the_user_checks_it(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [IMPORT, [("publish_facts", {"expected_revision": 1})], "已发布。"]
    )

    async def work() -> None:
        sent = await send(async_client, path, f"{RESUME_TEXT}\n建立我的事实库")
        card = card_of(sent)
        assert card["tool"] == "publish_facts"
        assert len(default_ids(card)) == 1
        checked = default_ids(card) + [entry_of(card, FLAGGED)["lineage_id"]]
        sent = await decide(
            async_client, path, card, {"decision": "confirm", "item_ids": checked}
        )
        assert done_of(sent)["status"] == "succeeded"

    await run_with(async_client, upstream, work)
    assert await published_texts(async_client) == [CLEAN, FLAGGED]
    state = await library(async_client)
    # 没勾的（职责没回答、原文对不上）留在草稿里。
    assert draft_texts(state) == sorted([UNSTATED, LOST])


async def test_pasted_resume_keeps_only_the_resume_not_the_request(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    """请求语存进简历原文，会变成定制简历页头的第一行（当成姓名）。"""
    path = await start(async_client)
    body = f"建立我的事实库，下面是我的简历：\n\n{RESUME_TEXT}\n谢谢"
    # 生成工具每轮有调用上限，被拒的也算，所以分两轮。
    rejected = Upstream(
        [
            [("import_resume", {"source": "message"})],
            [("import_resume", {**IMPORT_ARGS, "first_line": "张三｜后端开发"})],
            "导入没成功。",
        ]
    )
    await run_with(async_client, rejected, lambda: send(async_client, path, body))
    missing, absent = rejected.results["import_resume"]
    assert missing["status"] == 422 and "first_line" in missing["error"]
    assert absent["status"] == 422 and "原文" in absent["error"]

    accepted = Upstream([IMPORT, "已导入。"])
    await run_with(async_client, accepted, lambda: send(async_client, path, body))
    assert accepted.results["import_resume"][0]["status"] == "imported"
    async with session_factory() as db:
        (raw_text,) = await db.scalars(select(ResumeDocument.raw_text))
    assert raw_text == RESUME_TEXT.strip()


# ---------- 编造防线与程序校验 ----------


async def recorded_actions(session_factory: Factory, tool: str) -> list[AgentAction]:
    async with session_factory() as db:
        return list(
            await db.scalars(select(AgentAction).where(AgentAction.tool == tool))
        )


FABRICATED = {
    "operation": "add",
    "experience": "课外项目",
    "kind": "action",
    "responsibility": "lead",
    "text": "主导 Kubernetes 集群迁移",
    "quote": "我主导过 Kubernetes 集群迁移",
    "expected_revision": 0,
}


async def test_fact_not_spoken_in_this_turn_is_rejected(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [
            [("edit_fact_draft", FABRICATED)],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "我做过压测。")
        rejected = upstream.results["edit_fact_draft"][0]
        assert rejected["status"] == 422 and "quote" in rejected["error"]
        assert step_of(sent, "edit_fact_draft")["status"] == 422

    await run_with(async_client, upstream, work)
    state = await library(async_client)
    assert state["draft"]["items"] == [] and state["draft"]["revision"] == 0
    assert await recorded_actions(session_factory, "edit_fact_draft") == []


async def test_quote_must_come_from_the_message_body_not_an_attachment(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [
            [("edit_fact_draft", FABRICATED)],
            # 对照：同一轮正文里说过的话可以作依据。
            [
                (
                    "edit_fact_draft",
                    {**FABRICATED, "text": "做过压测", "quote": "我做过压测"},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        await send(
            async_client,
            path,
            "我做过压测。另外帮我加上附件里那条。",
            attachments=[
                {"text": "我主导过 Kubernetes 集群迁移", "name": "别人的简历.txt"}
            ],
        )
        rejected, accepted = upstream.results["edit_fact_draft"]
        assert rejected["status"] == 422
        assert accepted["status"] == "changed"

    await run_with(async_client, upstream, work)
    assert draft_texts(await library(async_client)) == ["做过压测"]


async def test_body_already_used_as_jd_cannot_feed_facts_or_import(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    await sign_in(async_client, MAIL)
    path = await conversation(async_client)
    upstream = Upstream(
        [
            [
                ("parse_jd", {"source": "message"}),
                ("edit_fact_draft", FABRICATED),
                ("import_resume", IMPORT_ARGS),
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        await send(async_client, path, "我主导过 Kubernetes 集群迁移。" * 5)
        assert upstream.results["edit_fact_draft"][0]["status"] == 422
        assert upstream.results["import_resume"][0]["status"] == 422

    await run_with(async_client, upstream, work)
    state = await library(async_client)
    assert state["draft"]["items"] == []
    assert await recorded_actions(session_factory, "edit_fact_draft") == []


def _edit_onsite_days(revision: int) -> dict:
    return {
        "operation": "edit_criterion",
        "field": "onsite_days_per_week",
        "int_value": 3,
        "expected_revision": revision,
    }


async def _set_onsite_days_on_page(client: httpx.AsyncClient, revision: int) -> None:
    edit = _edit_onsite_days(revision)
    del edit["operation"]
    response = await client.put("/api/facts/criteria", json=edit)
    assert response.status_code == 200, response.text


async def test_stale_draft_revision_is_a_conflict(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    path = await start(async_client)
    await _set_onsite_days_on_page(async_client, 0)
    before = (await library(async_client))["draft"]
    upstream = Upstream(
        [
            [("edit_fact_draft", {**FABRICATED, "quote": "我负责压测"})],
            [("publish_facts", {"expected_revision": 0})],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "我负责压测。")
        assert upstream.results["edit_fact_draft"][0]["status"] == 409
        assert upstream.results["publish_facts"][0]["status"] == 409
        assert not any(name == "confirm" for name, _ in sent)

    await run_with(async_client, upstream, work)
    assert (await library(async_client))["draft"] == before
    assert await recorded_actions(session_factory, "edit_fact_draft") == []


async def test_same_batch_can_edit_twice_using_one_revision(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [
            [
                (
                    "edit_fact_draft",
                    {**FABRICATED, "quote": "我负责压测", "text": "负责压测"},
                ),
                ("edit_fact_draft", _edit_onsite_days(0)),
            ],
            "已更新。",
        ]
    )
    await run_with(
        async_client,
        upstream,
        lambda: send(async_client, path, "我负责压测，每周到岗三天。"),
    )

    first, second = upstream.results["edit_fact_draft"]
    assert (first["status"], second["status"]) == ("changed", "changed")
    assert (first["revision"], second["revision"]) == (1, 2)
    state = await library(async_client)
    assert state["draft"]["revision"] == 2
    assert draft_texts(state) == ["负责压测"]
    (criterion,) = state["draft"]["criteria"]
    assert criterion["int_value"] == 3
    refused = await async_client.post(f"/api/actions/{first['action_id']}/undo")
    assert refused.status_code == 409


async def test_same_run_edits_cannot_skip_a_revision_from_the_page(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    add = {**FABRICATED, "quote": "我负责压测", "text": "负责压测"}
    upstream = Upstream(
        [
            [("edit_fact_draft", add)],
            [("ask_user", {"questions": ["顺便补充一条经历吗？"]})],
            [("edit_fact_draft", {**add, "quote": "我负责部署", "text": "负责部署"})],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "我负责压测，也写上我负责部署。")
        card = card_of(sent)
        (question,) = card["args"]["questions"]
        await _set_onsite_days_on_page(async_client, 1)
        await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "answers": {question["question_id"]: "补充部署"}},
        )

    await run_with(async_client, upstream, work)
    first, second = upstream.results["edit_fact_draft"]
    assert first["revision"] == 1 and second["status"] == 409
    state = await library(async_client)
    assert state["draft"]["revision"] == 2
    assert draft_texts(state) == ["负责压测"]


async def test_another_users_fact_is_not_found(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    await sign_in(async_client, MAIL)
    path = await conversation(async_client)
    assert (await register(async_client, "fact-owner@example.invalid")).is_success
    assert (await login(async_client, "fact-owner@example.invalid")).is_success
    foreign = (
        await async_client.post(
            "/api/facts",
            json={
                "experience": "别人的经历",
                "kind": "action",
                "responsibility": "own",
                "text": "别人的事实",
            },
        )
    ).json()
    assert (await login(async_client, MAIL)).is_success
    upstream = Upstream(
        [
            [
                (
                    "edit_fact_draft",
                    {
                        "operation": "delete",
                        "lineage_id": foreign["lineage_id"],
                        "expected_revision": 0,
                    },
                )
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        await send(async_client, path, "把那条删掉。")
        assert upstream.results["edit_fact_draft"][0]["status"] == 404

    await run_with(async_client, upstream, work)
    assert (await library(async_client))["draft"]["items"] == []
    assert (await login(async_client, "fact-owner@example.invalid")).is_success
    assert draft_texts(await library(async_client)) == ["别人的事实"]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (None, "先用 ask_user"),
        ("都可以，你看着办", "这一轮不能再问"),
        ("我负责", None),
    ],
)
async def test_responsibility_comes_only_from_the_users_answer(
    async_client: httpx.AsyncClient, answer: str | None, expected: str | None
) -> None:
    path = await start(async_client)
    await import_resume_text(async_client, path)
    call = {
        "operation": "set_responsibility",
        "experience": EXPERIENCE,
        "expected_revision": 1,
    }
    steps: list = (
        [[("edit_fact_draft", call)]]
        if answer is None
        else [
            [("ask_user", {"questions": [QUESTION]})],
            [("edit_fact_draft", {**call, "responsibility": "lead"})],
        ]
    )
    upstream = Upstream([*steps, "好的。"])

    async def work() -> None:
        sent = await send(async_client, path, "补充一下我的项目。")
        if answer is not None:
            card = card_of(sent)
            (question,) = card["args"]["questions"]
            await decide(
                async_client,
                path,
                card,
                {"decision": "confirm", "answers": {question["question_id"]: answer}},
            )
        result = upstream.results["edit_fact_draft"][0]
        if expected is None:
            # 模型填的是 lead，采用户回答的「负责」。
            assert result["status"] == "changed" and result["responsibility"] == "own"
        else:
            assert result["status"] == 422 and expected in result["error"]

    await run_with(async_client, upstream, work)


async def test_unclear_card_answer_can_be_followed_by_a_message(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    await import_resume_text(async_client, path)
    call = {
        "operation": "set_responsibility",
        "experience": EXPERIENCE,
        "expected_revision": 1,
        "responsibility": "lead",
    }
    quote = "这段是我负责的"
    upstream = Upstream(
        [
            [("ask_user", {"questions": [QUESTION]})],
            [("edit_fact_draft", call)],
            "请直接在下一条消息说一下。",
            [("edit_fact_draft", {**call, "quote": quote})],
            "已更新。",
        ]
    )

    async def work() -> None:
        card = card_of(await send(async_client, path, "补充一下我的项目。"))
        (question,) = card["args"]["questions"]
        await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "answers": {question["question_id"]: "都可以"}},
        )
        assert (await library(async_client))["draft"]["revision"] == 1
        await send(async_client, path, f"{EXPERIENCE}，{quote}。")

    await run_with(async_client, upstream, work)
    unclear, updated = upstream.results["edit_fact_draft"]
    assert unclear["status"] == 422 and "下一轮用 quote" in unclear["error"]
    assert (updated["changed"], updated["responsibility"], updated["revision"]) == (
        1,
        "own",
        2,
    )


@pytest.mark.parametrize(
    ("body", "quote", "experience", "expected"),
    [
        ("我是牵头的", "我是牵头的", EXPERIENCE, "lead"),
        ("我是负责人", "我是负责人", EXPERIENCE, "lead"),
        ("工作由我独立完成", "工作由我独立完成", EXPERIENCE, "own"),
        ("不负责，只是参与", "不负责，只是参与", EXPERIENCE, "participate"),
        ("我负责，也有参与", "我负责，也有参与", EXPERIENCE, None),
        ("补充一下", "我是牵头的", EXPERIENCE, None),
        ("我是牵头的", "我是牵头的", "另一段经历", None),
    ],
)
async def test_responsibility_from_the_current_message(
    async_client: httpx.AsyncClient,
    body: str,
    quote: str,
    experience: str,
    expected: str | None,
) -> None:
    path = await start(async_client)
    await import_resume_text(async_client, path)
    before = (await library(async_client))["draft"]
    call = {
        "operation": "set_responsibility",
        "experience": experience,
        "expected_revision": 1,
        "responsibility": "own",
        "quote": quote,
    }
    upstream = Upstream([[("edit_fact_draft", call)], "好的。"])
    await run_with(async_client, upstream, lambda: send(async_client, path, body))

    (result,) = upstream.results["edit_fact_draft"]
    after = (await library(async_client))["draft"]
    if expected is None:
        assert result["status"] == 422
        assert before == after
        if experience != EXPERIENCE:
            assert "没有待回答职责的条目" in result["error"]
            assert EXPERIENCE in result["error"]
    else:
        assert result["changed"] == 1 and result["responsibility"] == expected
        assert after["revision"] == 2


@pytest.mark.parametrize(
    ("quote", "provided_role", "expected_role", "expected_reasons"),
    [
        (
            "我还写了运单状态变更的消息通知",
            None,
            "participate",
            ["responsibility_unsupported"],
        ),
        (
            "我还写了运单状态变更的消息通知",
            "lead",
            "participate",
            ["responsibility_unsupported"],
        ),
        ("我负责写了消息通知", None, "own", []),
        ("我负责写了消息通知", "lead", "own", []),
        (
            "我负责写通知，也参与了联调",
            "lead",
            "participate",
            ["responsibility_unsupported"],
        ),
    ],
)
async def test_added_fact_responsibility_is_grounded_or_requires_review(
    async_client: httpx.AsyncClient,
    quote: str,
    provided_role: str | None,
    expected_role: str,
    expected_reasons: list[str],
) -> None:
    path = await start(async_client)
    text = "写了消息通知"
    args = {**FABRICATED, "text": text, "quote": quote}
    del args["responsibility"]
    if provided_role is not None:
        args["responsibility"] = provided_role
    upstream = Upstream(
        [
            [("edit_fact_draft", args)],
            [("publish_facts", {"expected_revision": 1})],
            "已发布。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, f"{quote}。保存后发布。")
        (item,) = (await library(async_client))["draft"]["items"]
        assert item["responsibility"] == expected_role
        assert item["status"] == ("pending" if expected_reasons else "confirmed")
        card = card_of(sent)
        entry = entry_of(card, text)
        assert entry["review_reasons"] == expected_reasons
        assert entry["default_checked"] is (not expected_reasons)
        assert entry["selectable"] is True
        await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "item_ids": [entry["lineage_id"]]},
        )

    await run_with(async_client, upstream, work)
    assert await published_texts(async_client) == [text]


NOTICE_QUESTION = f"「{EXPERIENCE}」里写消息通知那条，你是主导、负责还是参与？"


@pytest.mark.parametrize(
    ("question", "answer", "expected_role", "expected_reasons"),
    [
        (NOTICE_QUESTION, "负责", "own", []),
        (
            NOTICE_QUESTION,
            "都可以",
            "own",
            ["responsibility_unsupported"],
        ),
        # 问题没点出是哪段经历：回答对不上这条事实，不采用。
        ("这条你是主导、负责还是参与？", "负责", "own", ["responsibility_unsupported"]),
    ],
)
async def test_card_answer_settles_an_added_facts_responsibility(
    async_client: httpx.AsyncClient,
    question: str,
    answer: str,
    expected_role: str,
    expected_reasons: list[str],
) -> None:
    """新增时没说职责、Agent 接着在卡上问：用户的回答要能写进这一条。"""
    path = await start(async_client)
    text, quote = "写了消息通知", "我还写了运单状态变更的消息通知"
    add = {**FABRICATED, "experience": EXPERIENCE, "text": text, "quote": quote}
    del add["responsibility"]
    upstream = Upstream(
        [
            [("edit_fact_draft", add)],
            [("ask_user", {"questions": [question]})],
            "已更新。",
        ]
    )

    async def work() -> None:
        card = card_of(await send(async_client, path, f"{quote}。"))
        (item,) = (await library(async_client))["draft"]["items"]
        assert item["review_reasons"] == ["responsibility_unsupported"]
        # 模型拿着卡上的回答改这一条；它填的职责只是建议，以回答为准。
        edit = {
            "operation": "edit",
            "lineage_id": item["lineage_id"],
            "responsibility": "own",
            "expected_revision": 1,
        }
        upstream.steps.insert(0, [("edit_fact_draft", edit)])
        (asked,) = card["args"]["questions"]
        await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "answers": {asked["question_id"]: answer}},
        )

    await run_with(async_client, upstream, work)
    (updated,) = (await library(async_client))["draft"]["items"]
    assert updated["responsibility"] == expected_role
    assert updated["review_reasons"] == expected_reasons


@pytest.mark.parametrize(
    ("quote", "expected_role", "expected_status"),
    [(None, "lead", "pending"), ("我负责这个功能", "own", "confirmed")],
)
async def test_edited_fact_responsibility_is_grounded_or_requires_review(
    async_client: httpx.AsyncClient,
    quote: str | None,
    expected_role: str,
    expected_status: str,
) -> None:
    path = await start(async_client)
    added = await async_client.post(
        "/api/facts",
        json={
            "experience": EXPERIENCE,
            "kind": "action",
            "responsibility": "participate",
            "text": "写了消息通知",
        },
    )
    assert added.status_code == 201, added.text
    item = added.json()
    assert item["status"] == "confirmed" and item["review_reasons"] == []
    edit = {
        "operation": "edit",
        "lineage_id": item["lineage_id"],
        "responsibility": "lead",
        "confirmed": True,
        "expected_revision": item["revision"],
        **({"quote": quote} if quote is not None else {}),
    }
    upstream = Upstream([[("edit_fact_draft", edit)], "已更新。"])
    await run_with(
        async_client, upstream, lambda: send(async_client, path, quote or "改一下职责")
    )

    (updated,) = (await library(async_client))["draft"]["items"]
    assert updated["responsibility"] == expected_role
    assert updated["status"] == expected_status
    assert updated["review_reasons"] == (
        ["responsibility_unsupported"] if quote is None else []
    )


# ---------- 发布卡的校验与撤销 ----------


async def test_publish_card_rejects_locked_items(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [IMPORT, [("publish_facts", {"expected_revision": 1})], "已发布。"]
    )

    async def work() -> None:
        sent = await send(async_client, path, f"{RESUME_TEXT}\n建立我的事实库")
        card = card_of(sent)
        locked = entry_of(card, LOST)["lineage_id"]
        unstated = entry_of(card, UNSTATED)["lineage_id"]
        for bad in (default_ids(card) + [locked], default_ids(card) + [unstated]):
            refused = await async_client.post(
                f"{path}/actions/{card['action_id']}",
                json={"decision": "confirm", "item_ids": bad},
            )
            assert refused.status_code == 422, refused.text
            assert "不能生效" in refused.json()["detail"]
        missing = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
        assert missing.status_code == 422
        # 卡片还在，没有被这几连点消费掉。
        assert (await library(async_client))["fact_set"] is None
        sent = await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "item_ids": default_ids(card)},
        )
        assert done_of(sent)["status"] == "succeeded"

    await run_with(async_client, upstream, work)
    assert await published_texts(async_client) == [CLEAN]


async def test_publish_card_fails_when_the_page_published_first(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [IMPORT, [("publish_facts", {"expected_revision": 1})], "好的。"]
    )

    async def work() -> None:
        sent = await send(async_client, path, f"{RESUME_TEXT}\n建立我的事实库")
        card = card_of(sent)
        # 出卡之后，用户在页面上补了一条并发布。
        state = await library(async_client)
        added = await async_client.post(
            "/api/facts",
            json={
                "experience": "课外项目",
                "kind": "action",
                "responsibility": "own",
                "text": "页面补充的事实",
            },
        )
        committed = await async_client.post(
            "/api/facts/commit",
            json={
                "base_fact_set_id": state["draft"]["base_fact_set_id"],
                "expected_revision": added.json()["revision"],
            },
        )
        assert committed.status_code == 200, committed.text
        sent = await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "item_ids": default_ids(card)},
        )
        failure = error_of(sent)
        assert failure is not None and failure["status"] == 409

    await run_with(async_client, upstream, work)
    # 发布的只有页面上那一条，卡片里的改动没有生效。
    assert await published_texts(async_client) == ["页面补充的事实"]


async def test_draft_edit_is_undoable_until_the_draft_changes(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    added = {**FABRICATED, "quote": "我做过压测", "text": "做过压测"}
    upstream = Upstream(
        [
            [("edit_fact_draft", added)],
            "好的。",
            [("edit_fact_draft", {**added, "expected_revision": 2})],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "我做过压测。")
        first = step_of(sent, "edit_fact_draft")["detail"]["action_id"]
        undo = await async_client.post(f"/api/actions/{first}/undo")
        assert undo.status_code == 200, undo.text
        assert (await library(async_client))["draft"]["items"] == []

        # 撤销也推进修订号，所以第二次新增基于修订号 2。
        sent = await send(async_client, path, "我做过压测。")
        second = step_of(sent, "edit_fact_draft")["detail"]["action_id"]
        # 用户在页面上改过草稿之后，撤销不肯覆盖用户的新内容。
        edited = await async_client.put(
            "/api/facts/criteria",
            json={
                "field": "onsite_days_per_week",
                "int_value": 3,
                "expected_revision": 3,
            },
        )
        assert edited.status_code == 200, edited.text
        refused = await async_client.post(f"/api/actions/{second}/undo")
        assert refused.status_code == 409
        assert draft_texts(await library(async_client)) == ["做过压测"]

    await run_with(async_client, upstream, work)


async def test_publish_undo_refused_after_a_later_publish(
    async_client: httpx.AsyncClient,
) -> None:
    path = await start(async_client)
    upstream = Upstream(
        [IMPORT, [("publish_facts", {"expected_revision": 1})], "已发布。"]
    )

    async def work() -> None:
        sent = await send(async_client, path, f"{RESUME_TEXT}\n建立我的事实库")
        card = card_of(sent)
        sent = await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "item_ids": default_ids(card)},
        )
        assert done_of(sent)["status"] == "succeeded"
        return card["action_id"]

    card_id = await run_with(async_client, upstream, work)
    assert await published_texts(async_client) == [CLEAN]
    state = await library(async_client)
    added = await async_client.post(
        "/api/facts",
        json={
            "experience": "课外项目",
            "kind": "action",
            "responsibility": "own",
            "text": "页面补充的事实",
        },
    )
    committed = await async_client.post(
        "/api/facts/commit",
        json={
            "base_fact_set_id": state["fact_set"]["fact_set_id"],
            "expected_revision": added.json()["revision"],
        },
    )
    assert committed.status_code == 200, committed.text
    refused = await async_client.post(f"/api/actions/{card_id}/undo")
    assert refused.status_code == 409
    assert await published_texts(async_client) == [CLEAN, "页面补充的事实"]


def test_fact_tools_are_classified_and_annotated() -> None:
    """发布是唯一的关口：只有 publish_facts 出卡，改草稿自动执行但可撤销。"""
    assert TOOLS["import_resume"].category is ToolCategory.GENERATE
    assert TOOLS["read_fact_draft"].category is ToolCategory.READ
    assert TOOLS["edit_fact_draft"].category is ToolCategory.RECORD
    assert TOOLS["edit_fact_draft"].undoable
    assert TOOLS["publish_facts"].category is ToolCategory.WRITE
    assert TOOLS["publish_facts"].undoable and not TOOLS["publish_facts"].deletes
    # 标成会删东西的工具不是写入类，注册时就拦下。
    with pytest.raises(ValueError, match="必须是写入类"):
        _register(
            "bad_delete",
            ToolCategory.RECORD,
            "x",
            ToolArgs,
            read_fact_draft,
            deletes=True,
        )


async def test_publish_undo_refused_after_the_draft_changes(
    async_client: httpx.AsyncClient,
) -> None:
    """发布之后用户又在页面上改了草稿（还没再发布）：撤销不肯覆盖新的草稿。"""
    path = await start(async_client)
    upstream = Upstream(
        [IMPORT, [("publish_facts", {"expected_revision": 1})], "已发布。"]
    )

    async def work() -> str:
        sent = await send(async_client, path, f"{RESUME_TEXT}\n建立我的事实库")
        card = card_of(sent)
        sent = await decide(
            async_client,
            path,
            card,
            {"decision": "confirm", "item_ids": default_ids(card)},
        )
        assert done_of(sent)["status"] == "succeeded"
        return card["action_id"]

    card_id = await run_with(async_client, upstream, work)
    assert await published_texts(async_client) == [CLEAN]
    added = await async_client.post(
        "/api/facts",
        json={
            "experience": "课外项目",
            "kind": "action",
            "responsibility": "own",
            "text": "发布后补充的事实",
        },
    )
    assert added.status_code == 201, added.text
    refused = await async_client.post(f"/api/actions/{card_id}/undo")
    assert refused.status_code == 409
    assert await published_texts(async_client) == [CLEAN]
    assert "发布后补充的事实" in draft_texts(await library(async_client))


def test_tool_schemas_leave_out_boilerplate() -> None:
    """工具定义每次请求都要发：不带 title 和为 null 的 default，省下的都是固定开销。"""
    for tool in TOOLS.values():
        parameters = tool.definition["function"]["parameters"]
        assert "title" not in parameters
        for property in parameters.get("properties", {}).values():
            assert "title" not in property
            assert not ("default" in property and property["default"] is None)
    # 可选字段仍然可不填，必填字段仍然必填。
    edit = TOOLS["edit_fact_draft"].definition["function"]["parameters"]
    assert edit["required"] == ["operation", "expected_revision"]
