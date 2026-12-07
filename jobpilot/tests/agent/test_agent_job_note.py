"""验证只针对单个岗位的表态经确认后记到岗位备注，并可撤销。"""

from json import loads
from uuid import UUID

import httpx

from jobpilot.api.deps import get_model_client
from jobpilot.main import app
from jobpilot.tests.agent.test_agent_api import (
    batch,
    card_of,
    conversation,
    done_of,
    message_body,
    reply,
    sign_in,
)
from jobpilot.tests.platform.test_call_accounting import fake_upstream
from jobpilot.tests.tailoring.test_tailoring_graph import Factory, seed_inputs

NOTE = "外包驻场，这家不考虑"


async def _confirmed_note(
    client: httpx.AsyncClient, session_factory: Factory
) -> tuple[str, str]:
    await sign_in(client)
    user_id = UUID((await client.get("/api/me")).json()["user_id"])
    job_id = str((await seed_inputs(session_factory, user_id)).user_job_id)
    assert (
        await client.put(f"/api/jobs/{job_id}", json={"note": "HR 姓王"})
    ).is_success
    path = await conversation(client)

    def respond(request: httpx.Request) -> httpx.Response:
        messages = loads(request.content)["messages"]
        if messages[-1]["role"] == "tool":
            return reply()
        return batch(("add_job_note", {"job_id": job_id, "text": NOTE}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await client.post(
                f"{path}/messages", json=message_body("这家我不考虑外包。")
            )
        )
        assert card["tool"] == "add_job_note"
        assert card["args"]["text"] == NOTE
        assert (await client.get(f"/api/jobs/{job_id}")).json()["note"] == "HR 姓王"
        confirmed = await client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
    assert done_of(confirmed)["status"] == "succeeded"
    return job_id, card["action_id"]


async def test_job_note_appends_after_confirmation_and_can_be_undone(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    job_id, action_id = await _confirmed_note(async_client, session_factory)
    note = (await async_client.get(f"/api/jobs/{job_id}")).json()["note"]
    assert note == f"HR 姓王\n{NOTE}"
    assert (await async_client.post(f"/api/actions/{action_id}/undo")).is_success
    assert (await async_client.get(f"/api/jobs/{job_id}")).json()["note"] == "HR 姓王"


async def test_job_note_undo_refuses_after_manual_edit(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    job_id, action_id = await _confirmed_note(async_client, session_factory)
    assert (
        await async_client.put(f"/api/jobs/{job_id}", json={"note": "手改过"})
    ).is_success
    undo = await async_client.post(f"/api/actions/{action_id}/undo")
    assert undo.status_code == 409
    assert (await async_client.get(f"/api/jobs/{job_id}")).json()["note"] == "手改过"
