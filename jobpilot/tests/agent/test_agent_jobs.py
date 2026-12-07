"""Agent 修改和删除岗位：前后对照的确认卡、执行、撤销，以及删除的实际影响。

假上游按脚本回放 Agent 的每一步；判定一律读页面接口看到的数据库状态。
"""

from uuid import UUID, uuid4

import httpx
from sqlalchemy import select

from jobpilot.db.models import AiRun
from jobpilot.main import app
from jobpilot.services.agent.tools import TOOLS, ToolCategory
from jobpilot.tests.agent.test_agent_api import conversation, sign_in
from jobpilot.tests.agent.test_agent_facts_tools import (
    Upstream,
    card_of,
    decide,
    done_of,
    run_with,
    send,
)
from jobpilot.tests.applications.test_applications_api import (
    presented_resume as presented_resume,
)
from jobpilot.tests.applications.test_applications_api import save_application
from jobpilot.tests.tailoring.test_tailoring_graph import Factory

Presented = tuple[UUID, str, dict]
CHANGED = {"location", "salary"}


def _job_path(job_id: str) -> str:
    return f"/api/jobs/{job_id}"


async def _fields(client: httpx.AsyncClient, job_id: str) -> dict:
    return (await client.get(_job_path(job_id))).json()["parsed"]["basic_fields"]


async def test_job_field_update_waits_shows_before_and_after_and_undoes(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, _ = presented_resume
    before = await _fields(async_client, job_id)
    path = await conversation(async_client)
    upstream = Upstream(
        [
            [
                (
                    "update_job_fields",
                    {
                        "job_id": job_id,
                        "basic_fields": {"location": "上海", "salary": "300/天"},
                    },
                )
            ],
            # 和岗位上现在一样的修改不出卡。
            [
                (
                    "update_job_fields",
                    {"job_id": job_id, "basic_fields": {"title": before["title"]}},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> str:
        sent = await send(async_client, path, "这家公司地点改成上海，薪资 300 一天。")
        card = card_of(sent)
        assert card["tool"] == "update_job_fields" and card["undoable"] is True
        assert card["args"]["title"] == before["title"]
        changes = {item["field"]: item for item in card["args"]["changes"]}
        assert set(changes) == {"basic_fields.location", "basic_fields.salary"}
        assert changes["basic_fields.location"]["before"] == before["location"]
        assert changes["basic_fields.location"]["after"] == "上海"
        assert changes["basic_fields.salary"]["after"] == "300/天"
        # 没确认之前岗位不变。
        assert await _fields(async_client, job_id) == before

        sent = await decide(async_client, path, card, {"decision": "confirm"})
        assert done_of(sent)["status"] == "succeeded"
        assert not any(name == "confirm" for name, _ in sent)
        assert upstream.results["update_job_fields"][1]["status"] == 422
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    after = await _fields(async_client, job_id)
    assert after["location"] == "上海" and after["salary"] == "300/天"
    # 只给了地点和薪资：卡片经手之后，没给的字段不能被当成「清空」。
    assert {key: value for key, value in after.items() if key not in CHANGED} == {
        key: value for key, value in before.items() if key not in CHANGED
    }

    undo = await async_client.post(f"/api/actions/{action_id}/undo")
    assert undo.status_code == 200, undo.text
    assert await _fields(async_client, job_id) == before

    # 下一轮的历史里，这次修改标着已撤销：模型不能再当用户还要上海。
    later = Upstream(["好的。"])
    await run_with(async_client, later, lambda: send(async_client, path, "现在呢？"))
    past = [
        item["content"]
        for item in later.requests[0]
        if item["role"] == "assistant"
        and '"tool":"update_job_fields"' in item["content"]
    ]
    # 两步：执行了又撤销的那次，和没出卡的那次（不该带标记）。
    assert ['"undone":true' in content for content in past] == [True, False]


async def test_job_field_update_undo_refuses_after_a_manual_edit(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, _ = presented_resume
    path = await conversation(async_client)
    upstream = Upstream(
        [
            [
                (
                    "update_job_fields",
                    {"job_id": job_id, "basic_fields": {"location": "上海"}},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> str:
        sent = await send(async_client, path, "地点改成上海。")
        card = card_of(sent)
        sent = await decide(async_client, path, card, {"decision": "confirm"})
        assert done_of(sent)["status"] == "succeeded"
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    # 用户随后在页面上改了岗位：撤销不肯覆盖用户的新内容。
    edited = await async_client.put(_job_path(job_id), json={"note": "手改的备注"})
    assert edited.status_code == 200, edited.text
    refused = await async_client.post(f"/api/actions/{action_id}/undo")
    assert refused.status_code == 409
    assert (await _fields(async_client, job_id))["location"] == "上海"


async def test_another_users_job_is_not_found(async_client: httpx.AsyncClient) -> None:
    await sign_in(async_client, "job-tools@example.invalid")
    path = await conversation(async_client)
    foreign = str(uuid4())
    upstream = Upstream(
        [
            [
                (
                    "update_job_fields",
                    {"job_id": foreign, "basic_fields": {"location": "上海"}},
                ),
                ("delete_job", {"job_id": foreign}),
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "把那个岗位删了。")
        assert upstream.results["update_job_fields"][0]["status"] == 404
        assert upstream.results["delete_job"][0]["status"] == 404
        assert not any(name == "confirm" for name, _ in sent)

    await run_with(async_client, upstream, work)


async def test_delete_job_card_counts_what_disappears_and_cannot_be_undone(
    async_client: httpx.AsyncClient,
    presented_resume: Presented,
    session_factory: Factory,
    monkeypatch,
) -> None:
    _, job_id, version = presented_resume
    application = await save_application(async_client, job_id, version["version_id"])
    async with session_factory() as db:
        tailor_run = await db.scalar(
            select(AiRun.run_id).where(
                AiRun.user_job_id == UUID(job_id), AiRun.kind == "tailor"
            )
        )
    # 进程里还在为这个岗位干活的任务，删除提交后要停掉：换成一个记下调用的假函数。
    cancelled: list = []
    monkeypatch.setattr(
        app.state.run_launcher, "cancel_runs", lambda run_ids: cancelled.extend(run_ids)
    )
    path = await conversation(async_client)
    upstream = Upstream([[("delete_job", {"job_id": job_id})], "已删除。"])

    async def work() -> str:
        sent = await send(async_client, path, "这个岗位不要了，删掉吧。")
        card = card_of(sent)
        assert card["tool"] == "delete_job" and card["undoable"] is False
        args = card["args"]
        assert args["title"] == (await _fields(async_client, job_id))["title"]
        # 按实际数量写明：一份定制简历（一次改写运行），一条投递记录会失去关联。
        assert args["tailor_runs"] == 1 and args["tailored_resumes"] == 1
        assert args["match_reports"] == 0 and args["applications"] == 1
        assert args["bound_conversations"] == 0
        # 没确认之前岗位还在。
        assert (await async_client.get(_job_path(job_id))).status_code == 200

        sent = await decide(async_client, path, card, {"decision": "confirm"})
        assert done_of(sent)["status"] == "succeeded"
        # 回给模型的结果写明用户已确认、已执行；只给程序用的内部字段不回给模型。
        result = upstream.results["delete_job"][0]
        assert "updated_task_state" in result
        assert {k: v for k, v in result.items() if k != "updated_task_state"} == {
            "job_id": job_id,
            "decision": "confirmed",
        }
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    assert (await async_client.get(_job_path(job_id))).status_code == 404
    kept = (
        await async_client.get(f"/api/applications/{application['application_id']}")
    ).json()
    assert kept["user_job_id"] is None
    assert [str(run_id) for run_id in cancelled] == [str(tailor_run)]
    undo = await async_client.post(f"/api/actions/{action_id}/undo")
    assert undo.status_code == 409


async def test_rejected_delete_keeps_the_job(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, _ = presented_resume
    path = await conversation(async_client)
    upstream = Upstream([[("delete_job", {"job_id": job_id})], "好的，不删。"])

    async def work() -> None:
        sent = await send(async_client, path, "删掉这个岗位。")
        sent = await decide(async_client, path, card_of(sent), {"decision": "reject"})
        assert done_of(sent)["status"] == "succeeded"
        result = upstream.results["delete_job"][0]
        assert "updated_task_state" in result
        assert {k: v for k, v in result.items() if k != "updated_task_state"} == {
            "decision": "rejected",
        }

    await run_with(async_client, upstream, work)
    assert (await async_client.get(_job_path(job_id))).status_code == 200


def test_job_tools_are_annotated() -> None:
    """删除岗位会删掉用户已有的数据：必须是写入类（出卡），而且不能撤销。"""
    update = TOOLS["update_job_fields"]
    assert update.category is ToolCategory.WRITE
    assert update.undoable and not update.deletes
    delete = TOOLS["delete_job"]
    assert delete.category is ToolCategory.WRITE and delete.deletes
    assert not delete.undoable
