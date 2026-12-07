"""Agent 读取、修改和删除投递记录：前后对照的确认卡、执行、撤销，删除不可撤销。

假上游按脚本回放 Agent 的每一步；判定一律读页面接口看到的数据库状态。
"""

from datetime import date, timedelta
from uuid import UUID, uuid4

import httpx

from jobpilot.services.agent.tools import TOOLS, ToolCategory
from jobpilot.tests.agent.test_agent_api import conversation, sign_in
from jobpilot.tests.agent.test_agent_facts_tools import (
    Upstream,
    card_of,
    decide,
    done_of,
    error_of,
    run_with,
    send,
)
from jobpilot.tests.applications.test_applications_api import (
    presented_resume as presented_resume,
)
from jobpilot.tests.applications.test_applications_api import save_application

Presented = tuple[UUID, str, dict]


def _path(application_id: str) -> str:
    return f"/api/applications/{application_id}"


async def _detail(client: httpx.AsyncClient, application_id: str) -> dict:
    return (await client.get(_path(application_id))).json()


def _stages(detail: dict) -> list[tuple]:
    return [
        (event["from_stage"], event["to_stage"]) for event in detail["stage_events"]
    ]


async def test_update_application_waits_shows_before_and_after_and_undoes(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, version = presented_resume
    application = await save_application(
        async_client, job_id, version["version_id"], "2026-01-05"
    )
    application_id = application["application_id"]
    path = await conversation(async_client)
    upstream = Upstream(
        [
            [("read_applications", {"job_id": job_id})],
            [
                (
                    "update_application",
                    {
                        "application_id": application_id,
                        "stage": "interviewing",
                        "occurred_at": "2026-01-06",
                    },
                )
            ],
            # 和现在一样的修改不出卡。
            [
                (
                    "update_application",
                    {"application_id": application_id, "stage": "interviewing"},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> str:
        sent = await send(async_client, path, "那个岗位我进面试了，是 1 月 6 号。")
        (listed,) = upstream.results["read_applications"][0]["applications"]
        assert listed["application_id"] == application_id
        assert listed["stage"] == "applied" and listed["revision"] == 1
        assert listed["title"] == "虚构后端实习"

        card = card_of(sent)
        assert card["tool"] == "update_application" and card["undoable"] is True
        changes = {item["field"]: item for item in card["args"]["changes"]}
        assert set(changes) == {"stage", "stage_date"}
        assert changes["stage"]["before"] == "applied"
        assert changes["stage"]["after"] == "interviewing"
        assert changes["stage_date"]["before"] == "2026-01-05"
        assert changes["stage_date"]["after"] == "2026-01-06"
        # 没确认之前记录不变，也没有追加阶段记录。
        assert _stages(await _detail(async_client, application_id)) == [
            (None, "applied")
        ]

        sent = await decide(async_client, path, card, {"decision": "confirm"})
        assert done_of(sent)["status"] == "succeeded"
        assert not any(name == "confirm" for name, _ in sent)
        assert upstream.results["update_application"][1]["status"] == 422
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    detail = await _detail(async_client, application_id)
    assert detail["stage"] == "interviewing" and detail["revision"] == 2
    assert _stages(detail) == [(None, "applied"), ("applied", "interviewing")]

    undo = await async_client.post(f"/api/actions/{action_id}/undo")
    assert undo.status_code == 200, undo.text
    detail = await _detail(async_client, application_id)
    # 阶段回到原样，这次修改追加的阶段记录一并撤掉。
    assert detail["stage"] == "applied" and detail["revision"] == 3
    assert _stages(detail) == [(None, "applied")]
    assert detail["stage_events"][0]["occurred_at"] == "2026-01-05"


async def test_update_application_rejects_future_dates_without_a_card(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, version = presented_resume
    application = await save_application(async_client, job_id, version["version_id"])
    application_id = application["application_id"]
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    path = await conversation(async_client)
    upstream = Upstream(
        [
            [
                (
                    "update_application",
                    {"application_id": application_id, "applied_at": tomorrow},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "投递日期改成明天。")
        rejected = upstream.results["update_application"][0]
        assert rejected["status"] == 422 and "不能晚于今天" in rejected["error"]
        assert not any(name == "confirm" for name, _ in sent)

    await run_with(async_client, upstream, work)
    assert (await _detail(async_client, application_id))["applied_at"] != tomorrow


async def test_update_application_card_fails_when_the_record_changed_first(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, version = presented_resume
    application = await save_application(async_client, job_id, version["version_id"])
    application_id = application["application_id"]
    path = await conversation(async_client)
    upstream = Upstream(
        [
            [
                (
                    "update_application",
                    {"application_id": application_id, "stage": "offer"},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "拿到 offer 了。")
        card = card_of(sent)
        # 出卡之后，用户在页面上先把这条记录改成了未通过。
        edited = await async_client.put(
            _path(application_id),
            json={"expected_revision": 1, "stage": "rejected"},
        )
        assert edited.status_code == 200, edited.text
        sent = await decide(async_client, path, card, {"decision": "confirm"})
        failure = error_of(sent)
        assert failure is not None and failure["status"] == 409

    await run_with(async_client, upstream, work)
    assert (await _detail(async_client, application_id))["stage"] == "rejected"


async def test_update_application_undo_refuses_after_a_later_edit(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, version = presented_resume
    application = await save_application(async_client, job_id, version["version_id"])
    application_id = application["application_id"]
    path = await conversation(async_client)
    upstream = Upstream(
        [
            [
                (
                    "update_application",
                    {"application_id": application_id, "stage": "offer"},
                )
            ],
            "好的。",
        ]
    )

    async def work() -> str:
        sent = await send(async_client, path, "拿到 offer 了。")
        card = card_of(sent)
        sent = await decide(async_client, path, card, {"decision": "confirm"})
        assert done_of(sent)["status"] == "succeeded"
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    edited = await async_client.put(
        _path(application_id), json={"expected_revision": 2, "channel": "内推"}
    )
    assert edited.status_code == 200, edited.text
    refused = await async_client.post(f"/api/actions/{action_id}/undo")
    assert refused.status_code == 409
    detail = await _detail(async_client, application_id)
    assert detail["stage"] == "offer" and detail["channel"] == "内推"


async def test_delete_application_card_cannot_be_undone(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, version = presented_resume
    application = await save_application(async_client, job_id, version["version_id"])
    application_id = application["application_id"]
    path = await conversation(async_client)
    upstream = Upstream(
        [[("delete_application", {"application_id": application_id})], "已删除。"]
    )

    async def work() -> str:
        sent = await send(async_client, path, "这条投递记录删掉。")
        card = card_of(sent)
        assert card["tool"] == "delete_application" and card["undoable"] is False
        assert card["args"]["title"] == "虚构后端实习"
        assert card["args"]["stage"] == "applied"
        assert (await async_client.get(_path(application_id))).status_code == 200

        sent = await decide(async_client, path, card, {"decision": "confirm"})
        assert done_of(sent)["status"] == "succeeded"
        return card["action_id"]

    action_id = await run_with(async_client, upstream, work)
    assert (await async_client.get(_path(application_id))).status_code == 404
    refused = await async_client.post(f"/api/actions/{action_id}/undo")
    assert refused.status_code == 409


async def test_rejected_delete_keeps_the_application(
    async_client: httpx.AsyncClient, presented_resume: Presented
) -> None:
    _, job_id, version = presented_resume
    application = await save_application(async_client, job_id, version["version_id"])
    application_id = application["application_id"]
    path = await conversation(async_client)
    upstream = Upstream(
        [[("delete_application", {"application_id": application_id})], "好的，不删。"]
    )

    async def work() -> None:
        sent = await send(async_client, path, "删掉这条投递。")
        sent = await decide(async_client, path, card_of(sent), {"decision": "reject"})
        assert done_of(sent)["status"] == "succeeded"

    await run_with(async_client, upstream, work)
    assert (await async_client.get(_path(application_id))).status_code == 200


async def test_another_users_application_is_not_found(
    async_client: httpx.AsyncClient,
) -> None:
    await sign_in(async_client, "application-tools@example.invalid")
    path = await conversation(async_client)
    foreign = str(uuid4())
    upstream = Upstream(
        [
            [
                ("read_applications", {}),
                ("update_application", {"application_id": foreign, "stage": "offer"}),
                ("delete_application", {"application_id": foreign}),
            ],
            "好的。",
        ]
    )

    async def work() -> None:
        sent = await send(async_client, path, "把那条投递删了。")
        assert upstream.results["read_applications"][0] == {
            "applications": [],
            "total": 0,
        }
        assert upstream.results["update_application"][0]["status"] == 404
        assert upstream.results["delete_application"][0]["status"] == 404
        assert not any(name == "confirm" for name, _ in sent)

    await run_with(async_client, upstream, work)


def test_application_tools_are_annotated() -> None:
    assert TOOLS["read_applications"].category is ToolCategory.READ
    update = TOOLS["update_application"]
    assert update.category is ToolCategory.WRITE and update.undoable
    delete = TOOLS["delete_application"]
    assert delete.category is ToolCategory.WRITE and delete.deletes
    assert not delete.undoable
