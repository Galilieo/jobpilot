"""Agent 对定制简历的两个整份操作：某条改用事实原文、重置。

出卡、版本核对、执行与撤销。
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select

from jobpilot.db.models import CheckStatus, SectionKind, TailoredBullet
from jobpilot.services.agent.actions.actions import RESUME_VERSION_TOOLS
from jobpilot.services.agent.tools import TOOLS, ToolCategory
from jobpilot.services.tailoring.resume_content import (
    Entry,
    ResumeContent,
    ResumeSection,
    bullet_of,
)
from jobpilot.tests.agent.test_agent_api import conversation
from jobpilot.tests.agent.test_agent_facts_tools import (
    Upstream,
    card_of,
    decide,
    done_of,
    run_with,
    send,
)
from jobpilot.tests.tailoring.test_tailored_resumes_api import _seed_tailored_resume
from jobpilot.tests.tailoring.test_tailoring_graph import (
    FACT_ROWS,
    INTERN,
    Factory,
    seed_inputs,
)

REWRITTEN = "负责运单查询接口的开发与缓存设计"  # 改写后的正文，和事实原文不同
FACT_TEXT = FACT_ROWS[0][-1]
HEADER = ["测试同学"]


async def _rewritten_resume(
    client: httpx.AsyncClient, factory: Factory
) -> tuple[str, UUID, UUID]:
    """一份第 1 版的定制简历，只有一条改写过的条目。返回接口路径、运行 ID、条目 ID。"""
    from jobpilot.tests.agent.test_agent_api import sign_in

    await sign_in(client, "resume-tools@example.invalid")
    user_id = UUID((await client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(factory, user_id)
    bullet_id = uuid4()
    bullet = bullet_of(
        bullet_id, REWRITTEN, [inputs.fact_ids[0]], CheckStatus.PASSED, []
    )
    content = ResumeContent(
        header=HEADER,
        sections=[
            ResumeSection(
                title="实习经历",
                kind=SectionKind.INTERNSHIP,
                entries=[
                    Entry(
                        entry_id="e1",
                        experience=INTERN,
                        heading=INTERN,
                        title=INTERN,
                        bullets=[bullet],
                    )
                ],
            )
        ],
    )
    async with factory.begin() as session:
        _, run_id = await _seed_tailored_resume(
            session,
            user_id,
            doc_id=inputs.doc_id,
            fact_set_id=inputs.fact_set_id,
            job_title="虚构后端实习",
            job_company="示例公司",
            version_number=1,
            created_at=datetime.now(UTC),
            content=content,
        )
        # 真实的改写运行会给每条条目留一行；「改用事实原文」按这一行找到条目。
        session.add(
            TailoredBullet(
                bullet_id=bullet_id,
                run_id=run_id,
                user_id=user_id,
                fact_set_id=inputs.fact_set_id,
                section="experience",
                experience=INTERN,
                order_no=0,
                text=REWRITTEN,
                check_status="passed",
                revision_count=0,
                issues_json=[],
            )
        )
    return f"/api/tailor-runs/{run_id}/resume", run_id, bullet_id


async def _resume(client: httpx.AsyncClient, path: str) -> dict:
    return (await client.get(path)).json()


def _with_hand_edit(content: dict) -> dict:
    """用户在编辑器里把每条条目的正文都手改了一遍。"""

    def edit_entry(entry: dict) -> dict:
        bullets = [{**bullet, "text": "手改的正文"} for bullet in entry["bullets"]]
        return {**entry, "bullets": bullets}

    return {
        **content,
        "sections": [
            {**section, "entries": [edit_entry(entry) for entry in section["entries"]]}
            for section in content["sections"]
        ],
    }


def _bullet(resume: dict) -> str:
    (entry,) = resume["content"]["sections"][0]["entries"]
    (bullet,) = entry["bullets"]
    return bullet["text"]


async def _decision(factory: Factory, run_id: UUID) -> str | None:
    async with factory() as db:
        return await db.scalar(
            select(TailoredBullet.user_decision).where(TailoredBullet.run_id == run_id)
        )


async def test_use_facts_for_bullet_waits_saves_a_version_and_undoes(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    path, run_id, bullet_id = await _rewritten_resume(async_client, session_factory)
    conversation_path = await conversation(async_client)
    upstream = Upstream(
        [
            [
                (
                    "use_facts_for_bullet",
                    {"run_id": str(run_id), "bullet_id": str(bullet_id)},
                )
            ],
            "已改用事实原文。",
        ]
    )

    async def work() -> str:
        sent = await send(
            async_client, conversation_path, "第一条别改写了，用事实原文。"
        )
        card = card_of(sent)
        assert card["tool"] == "use_facts_for_bullet" and card["undoable"] is True
        assert card["args"]["before_text"] == REWRITTEN
        assert card["args"]["after_text"] == FACT_TEXT
        assert card["args"]["current_version"] == 1
        # 没确认之前简历不变。
        resume = await _resume(async_client, path)
        assert resume["version"] == 1 and _bullet(resume) == REWRITTEN

        sent = await decide(
            async_client, conversation_path, card, {"decision": "confirm"}
        )
        assert done_of(sent)["status"] == "succeeded"
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    resume = await _resume(async_client, path)
    assert resume["version"] == 2 and _bullet(resume) == FACT_TEXT
    # 页面上「放弃改写」的那个标记也跟着变了。
    assert await _decision(session_factory, run_id) == "rejected"

    undo = await async_client.post(f"/api/actions/{action_id}/undo")
    assert undo.status_code == 200, undo.text
    resume = await _resume(async_client, path)
    assert resume["version"] == 3 and _bullet(resume) == REWRITTEN
    assert await _decision(session_factory, run_id) is None


async def test_resume_tools_refuse_when_the_resume_was_saved_elsewhere(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    path, run_id, bullet_id = await _rewritten_resume(async_client, session_factory)
    conversation_path = await conversation(async_client)
    original = await _resume(async_client, path)
    upstream = Upstream(
        [
            [
                (
                    "use_facts_for_bullet",
                    {"run_id": str(run_id), "bullet_id": str(bullet_id)},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, conversation_path, "第一条用事实原文。")
        card = card_of(sent)
        # 出卡之后，用户在编辑器里又存了一版。
        saved = await async_client.put(
            path,
            json={
                "base_version_id": original["version_id"],
                "content": {
                    **original["content"],
                    "header": ["测试同学", "手改的一版"],
                },
            },
        )
        assert saved.status_code == 200, saved.text
        refused = await async_client.post(
            f"{conversation_path}/actions/{card['action_id']}",
            json={"decision": "confirm"},
        )
        assert refused.status_code == 409, refused.text

    await run_with(async_client, upstream, work)
    resume = await _resume(async_client, path)
    assert resume["version"] == 2 and _bullet(resume) == REWRITTEN


async def test_reset_resume_restores_the_first_version_and_undoes(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    path, run_id, _ = await _rewritten_resume(async_client, session_factory)
    conversation_path = await conversation(async_client)
    first = await _resume(async_client, path)
    # 用户在编辑器里改了页头和条目正文，存成了第 2 版。
    saved = await async_client.put(
        path,
        json={
            "base_version_id": first["version_id"],
            "content": _with_hand_edit({**first["content"], "header": ["改过名字"]}),
        },
    )
    assert saved.status_code == 200, saved.text
    second = await _resume(async_client, path)
    assert second["version"] == 2 and _bullet(second) == "手改的正文"
    upstream = Upstream([[("reset_resume", {"run_id": str(run_id)})], "已重置。"])

    async def work() -> str:
        sent = await send(async_client, conversation_path, "这份简历恢复成原来的样子。")
        card = card_of(sent)
        assert card["tool"] == "reset_resume" and card["undoable"] is True
        assert card["args"]["current_version"] == 2
        assert card["args"]["reset_to_version"] == 1
        sent = await decide(
            async_client, conversation_path, card, {"decision": "confirm"}
        )
        assert done_of(sent)["status"] == "succeeded"
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    reset = await _resume(async_client, path)
    assert reset["version"] == 3
    # 内容等于系统生成的第一版；第 2 版留在历史里。
    assert reset["content"] == first["content"]
    assert [item["version"] for item in reset["versions"]] == [1, 2, 3]

    undo = await async_client.post(f"/api/actions/{action_id}/undo")
    assert undo.status_code == 200, undo.text
    restored = await _resume(async_client, path)
    assert restored["version"] == 4 and restored["content"] == second["content"]


async def test_reset_of_an_unedited_resume_and_foreign_run_do_not_open_a_card(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    path, run_id, _ = await _rewritten_resume(async_client, session_factory)
    conversation_path = await conversation(async_client)
    run = str(run_id)
    upstream = Upstream(
        [
            [("reset_resume", {"run_id": run})],
            [("reset_resume", {"run_id": str(uuid4())})],
            [
                (
                    "use_facts_for_bullet",
                    {"run_id": str(uuid4()), "bullet_id": str(uuid4())},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, conversation_path, "重置这份简历。")
        assert upstream.results["reset_resume"][0]["status"] == 422
        assert upstream.results["reset_resume"][1]["status"] == 404
        assert upstream.results["use_facts_for_bullet"][0]["status"] == 404
        assert not any(name == "confirm" for name, _ in sent)

    await run_with(async_client, upstream, work)
    assert (await _resume(async_client, path))["version"] == 1


def test_resume_tools_are_version_checked() -> None:
    """版本核对与 edit_resume_item 相同：确认前发现简历在别处保存过就拒绝。"""
    for name in ("use_facts_for_bullet", "reset_resume"):
        tool = TOOLS[name]
        assert tool.category is ToolCategory.WRITE and tool.undoable
        assert name in RESUME_VERSION_TOOLS
