"""验证 Agent 改定制简历页头：须本轮原话、出卡确认、存新版本、可撤销。"""

from datetime import UTC, datetime
from json import loads
from uuid import UUID, uuid4

import httpx

from jobpilot.api.deps import get_model_client
from jobpilot.db.models import CheckStatus, SectionKind
from jobpilot.main import app
from jobpilot.services.tailoring.resume_content import (
    Entry,
    ResumeContent,
    ResumeSection,
    bullet_of,
)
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
from jobpilot.tests.tailoring.test_tailored_resumes_api import _seed_tailored_resume
from jobpilot.tests.tailoring.test_tailoring_graph import (
    FACT_ROWS,
    INTERN,
    Factory,
    seed_inputs,
)

AVAILABILITY = "2026 年 12 月起可到岗，每周可到岗 4 天"
NEW_AVAILABILITY = "2026 年 12 月起可到岗，每周可到岗 5 天"
REQUEST = "这份简历抬头改成每周可到岗 5 天"


async def _resume_path(client: httpx.AsyncClient, factory: Factory) -> tuple[str, UUID]:
    await sign_in(client)
    user_id = UUID((await client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(factory, user_id)
    bullet = bullet_of(
        uuid4(), FACT_ROWS[0][-1], [inputs.fact_ids[0]], CheckStatus.PASSED, []
    )
    content = ResumeContent(
        header=["测试同学", AVAILABILITY],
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
    return f"/api/tailor-runs/{run_id}/resume", run_id


def _responder(run_id: UUID, *, line: int = 1, quote: str = "改成每周可到岗 5 天"):
    def respond(request: httpx.Request) -> httpx.Response:
        if loads(request.content)["messages"][-1]["role"] == "tool":
            return reply()
        return batch(
            (
                "edit_resume_header",
                {
                    "run_id": str(run_id),
                    "line": line,
                    "text": NEW_AVAILABILITY,
                    "quote": quote,
                },
            )
        )

    return respond


async def test_header_edit_needs_confirmation_saves_version_and_can_undo(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    resume_path, run_id = await _resume_path(async_client, session_factory)
    original = (await async_client.get(resume_path)).json()
    path = await conversation(async_client)

    async with fake_upstream(_responder(run_id)) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(f"{path}/messages", json=message_body(REQUEST))
        )
        assert card["tool"] == "edit_resume_header"
        assert card["args"]["previous_text"] == AVAILABILITY
        assert card["args"]["text"] == NEW_AVAILABILITY
        assert (await async_client.get(resume_path)).json()["version"] == 1
        confirmed = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
    assert done_of(confirmed)["status"] == "succeeded"
    edited = (await async_client.get(resume_path)).json()
    assert edited["version"] == 2
    assert edited["content"]["header"] == ["测试同学", NEW_AVAILABILITY]
    assert edited["content"]["sections"] == original["content"]["sections"]

    undo = await async_client.post(f"/api/actions/{card['action_id']}/undo")
    assert undo.status_code == 200, undo.text
    restored = (await async_client.get(resume_path)).json()
    assert restored["version"] == 3
    assert restored["content"]["header"] == ["测试同学", AVAILABILITY]


async def test_header_edit_rejects_quote_not_in_this_turn_and_unknown_line(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    resume_path, run_id = await _resume_path(async_client, session_factory)
    path = await conversation(async_client)

    for responder in (
        _responder(run_id, quote="每周可到岗 6 天"),
        _responder(run_id, line=5),
    ):
        async with fake_upstream(responder) as fake:
            app.dependency_overrides[get_model_client] = lambda: fake
            result = await async_client.post(
                f"{path}/messages", json=message_body(REQUEST)
            )
        assert not any(name == "confirm" for name, _ in events(result))
        (step,) = [body for name, body in events(result) if name == "tool_end"]
        assert step["status"] in {404, 422}
    assert (await async_client.get(resume_path)).json()["version"] == 1
