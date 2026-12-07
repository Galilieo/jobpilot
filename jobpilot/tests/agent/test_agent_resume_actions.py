"""验证简历卡固定版本、崩溃恢复、撤销和工具对其他用户资源的隔离。"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from json import dumps, loads
from uuid import UUID, uuid4

import httpx
import pytest

from jobpilot.api.deps import get_model_client
from jobpilot.db.models import AiRun, CheckStatus, ResumeDocument, SectionKind
from jobpilot.db.reports import add_match_report
from jobpilot.main import app
from jobpilot.services.agent import graph
from jobpilot.services.llm.prompts import load_prompt
from jobpilot.services.tailoring.resume_content import (
    Entry,
    ResumeContent,
    ResumeSection,
    bullet_of,
)
from jobpilot.tests.agent.test_agent_api import (
    _restart_runtime,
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
from jobpilot.tests.platform.test_isolation import user_a as user_a
from jobpilot.tests.platform.test_isolation import user_b as user_b
from jobpilot.tests.tailoring.test_tailored_resumes_api import _seed_tailored_resume
from jobpilot.tests.tailoring.test_tailoring_graph import (
    FACT_ROWS,
    INTERN,
    SNAPSHOT,
    Factory,
    SeededInputs,
    seed_inputs,
)


@dataclass(frozen=True)
class OwnedResume:
    user_id: UUID
    inputs: SeededInputs
    run_id: UUID
    current: dict

    @property
    def path(self) -> str:
        return f"/api/tailor-runs/{self.run_id}/resume"

    @property
    def bullet_id(self) -> str:
        return self.current["content"]["sections"][0]["entries"][0]["bullets"][0][
            "bullet_id"
        ]


async def _resume(
    client: httpx.AsyncClient,
    factory: Factory,
    email: str,
    *,
    with_citation: bool = False,
) -> OwnedResume:
    await sign_in(client, email)
    user_id = UUID((await client.get("/api/me")).json()["user_id"])
    inputs = await seed_inputs(factory, user_id)
    content = (
        ResumeContent(
            header=["测试同学"],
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
                            bullets=[
                                bullet_of(
                                    uuid4(),
                                    FACT_ROWS[0][-1],
                                    [inputs.fact_ids[0]],
                                    CheckStatus.PASSED,
                                    [],
                                )
                            ],
                        )
                    ],
                ),
            ],
        )
        if with_citation
        else None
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
    response = await client.get(f"/api/tailor-runs/{run_id}/resume")
    assert response.status_code == 200, response.text
    return OwnedResume(user_id, inputs, run_id, response.json())


def _edit_response(resume: OwnedResume, request: httpx.Request) -> httpx.Response:
    payload = loads(request.content)
    if not payload.get("stream"):
        return completion_response(
            dumps({"verdict": "supported", "unsupported_spans": []})
        )
    if payload["messages"][-1]["role"] == "tool":
        return reply()
    return batch(
        (
            "edit_resume_item",
            {
                "run_id": str(resume.run_id),
                "bullet_id": resume.bullet_id,
                "mode": "replace",
                "quote": "参与接口开发",
            },
        )
    )


async def _manual_save(
    client: httpx.AsyncClient, resume: OwnedResume, source: dict
) -> dict:
    content = {**source["content"], "header": ["本人另存的页头"]}
    response = await client.put(
        resume.path, json={"base_version_id": source["version_id"], "content": content}
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_resume_edit_rejects_stale_confirmation_and_preserves_other_save(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
) -> None:
    resume = await _resume(async_client, session_factory, "stale@example.invalid")
    path = await conversation(async_client)
    async with fake_upstream(lambda req: _edit_response(resume, req)) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(
                f"{path}/messages", json=message_body("第一条改成：参与接口开发")
            )
        )
        assert card["args"]["base_version_id"] == resume.current["version_id"]
        assert (await async_client.get(resume.path)).json()[
            "version_id"
        ] == resume.current["version_id"]
        saved = await _manual_save(async_client, resume, resume.current)
        decided = await async_client.post(
            f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
        )
        assert decided.status_code == 409, decided.text
    assert (await async_client.get(resume.path)).json() == saved
    assert (await async_client.get(path)).json()["pending_action"] == card


async def test_resume_commit_before_checkpoint_replays_once_and_undo_appends_version(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume = await _resume(
        async_client, session_factory, "restart-edit@example.invalid"
    )
    path = await conversation(async_client)
    original = graph._apply
    committed = asyncio.Event()

    async def stop_after_commit(agent, state):
        await original(agent, state)
        committed.set()
        # 停在提交之后、检查点前进之前，模拟进程在这里退出。
        # 不能在节点里抛 CancelledError：LangGraph 会把它转成普通异常，
        # 这一轮被标成失败，恢复流程就不会再跑。
        await asyncio.Future()

    async with fake_upstream(lambda req: _edit_response(resume, req)) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(
                f"{path}/messages", json=message_body("第一条改成：参与接口开发")
            )
        )
        assert card["args"]["check"]["layers"] == "full"
        assert set(card["args"]) == {
            "run_id",
            "bullet_id",
            "base_version_id",
            "previous_text",
            "text",
            "check",
        }
        # 上传另一份底稿。确认和历史导出仍以原改写运行的底稿为准。
        async with session_factory.begin() as session:
            session.add(
                ResumeDocument(user_id=resume.user_id, raw_text="新底稿里的独有文字")
            )
        monkeypatch.setattr(graph, "_apply", stop_after_commit)
        action_url = f"{path}/actions/{card['action_id']}"
        confirming = asyncio.create_task(
            async_client.post(action_url, json={"decision": "confirm"})
        )
        async with asyncio.timeout(5):
            try:
                await committed.wait()
            finally:
                app.state.run_launcher.cancel_runs([UUID(card["run_id"])])
                assert (await confirming).status_code == 200
        applied = (await async_client.get(resume.path)).json()
        assert applied["version"] == 2
        monkeypatch.setattr(graph, "_apply", original)
        await _restart_runtime(session_factory, monkeypatch)
        await app.state.agent_runtime.recover_decided_runs(
            session_factory, fake, app.state.run_launcher.launch
        )
        await app.state.run_launcher.wait_all()
        repeated = await async_client.post(action_url, json={"decision": "confirm"})
        assert done_of(repeated)["status"] == "succeeded"
        assert (
            done_of(repeated)["action"]["result"]["version_id"] == applied["version_id"]
        )

    after = (await async_client.get(resume.path)).json()
    assert after == applied
    run = (await async_client.get(f"/api/tailor-runs/{resume.run_id}")).json()
    assert run["base_doc_id"] == str(resume.inputs.doc_id)
    html = await async_client.get(f"/api/tailor-runs/{resume.run_id}/export")
    assert html.status_code == 200 and "新底稿里的独有文字" not in html.text
    undo = await async_client.post(f"/api/actions/{card['action_id']}/undo")
    assert undo.status_code == 200, undo.text
    restored = (await async_client.get(resume.path)).json()
    assert restored["version"] == 3
    assert restored["content"] == resume.current["content"]


async def test_recovery_reuses_saved_edit_card_before_paying_again(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resume = await _resume(
        async_client, session_factory, "recover-candidate@example.invalid"
    )
    path = await conversation(async_client)
    original = graph._propose
    saved_card = None
    saved = asyncio.Event()
    checks = []

    async def stop_after_saved_card(agent, state):
        nonlocal saved_card
        result = await original(agent, state)
        if state["calls"][0]["name"] == "edit_resume_item" and saved_card is None:
            saved_card = result["action_id"]
            saved.set()
            await asyncio.Future()
        return result

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            checks.append(payload)
            return _edit_response(resume, request)
        last = payload["messages"][-1]
        if last["role"] == "user":
            return batch(("ask_user", {"questions": ["确认目标？"]}))
        if last["role"] == "tool" and '"q1"' in last["content"]:
            return batch(
                (
                    "edit_resume_item",
                    {
                        "run_id": str(resume.run_id),
                        "bullet_id": resume.bullet_id,
                        "mode": "replace",
                        "quote": "参与接口开发",
                    },
                )
            )
        return reply()

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        requested = await async_client.post(
            f"{path}/messages", json=message_body("第一条改成：参与接口开发")
        )
        card = card_of(requested)
        run_id = UUID(done_of(requested)["run_id"])
        monkeypatch.setattr(graph, "_propose", stop_after_saved_card)
        confirming = asyncio.create_task(
            async_client.post(
                f"{path}/actions/{card['action_id']}",
                json={"decision": "confirm", "answers": {"q1": "原目标"}},
            )
        )
        async with asyncio.timeout(5):
            try:
                await saved.wait()
            finally:
                app.state.run_launcher.cancel_runs([run_id])
                confirmed = await confirming
        assert confirmed.is_success and saved_card is not None
        assert len(checks) == 1
        await _restart_runtime(session_factory, monkeypatch)
        await app.state.agent_runtime.recover_decided_runs(
            session_factory, fake, app.state.run_launcher.launch
        )
        await app.state.run_launcher.wait_all()

    recovered = (await async_client.get(path)).json()["pending_action"]
    assert recovered["action_id"] == saved_card
    assert len(checks) == 1


async def test_tool_ids_and_decisions_cannot_access_other_users(
    user_a: httpx.AsyncClient,
    user_b: httpx.AsyncClient,
    session_factory: Factory,
) -> None:
    resume_a = await _resume(user_a, session_factory, "tool-a@example.invalid")
    resume_b = await _resume(user_b, session_factory, "tool-b@example.invalid")
    path_b = await conversation(user_b)
    path_a = await conversation(user_a)
    async with session_factory.begin() as session:
        report_run = AiRun(
            user_id=resume_b.user_id,
            kind="match",
            status="succeeded",
            user_job_id=resume_b.inputs.user_job_id,
            fact_set_id=resume_b.inputs.fact_set_id,
            job_snapshot_json=SNAPSHOT,
            finished_at=datetime.now(UTC),
        )
        session.add(report_run)
        await session.flush()
        report = add_match_report(session, report_run, items=[], main_gaps=[])
    crosses = (
        ("read_job", {"job_id": str(resume_b.inputs.user_job_id)}),
        ("read_facts", {"fact_set_id": str(resume_b.inputs.fact_set_id)}),
        ("read_match_report", {"report_id": str(report.report_id)}),
        ("read_resume", {"run_id": str(resume_b.run_id), "version": 1}),
        ("set_current_job", {"job_id": str(resume_b.inputs.user_job_id)}),
        ("match_job", {"job_id": str(resume_b.inputs.user_job_id)}),
        (
            "tailor_resume",
            {
                "job_id": str(resume_a.inputs.user_job_id),
                "base_doc_id": str(resume_b.inputs.doc_id),
            },
        ),
        (
            "edit_resume_item",
            {
                "run_id": str(resume_a.run_id),
                "bullet_id": resume_b.bullet_id,
                "mode": "replace",
                "quote": "越权编辑",
            },
        ),
    )

    def respond(request: httpx.Request) -> httpx.Response:
        last = loads(request.content)["messages"][-1]
        if last["role"] == "tool":
            return reply()
        if last["content"] == "B 的确认卡":
            return batch(
                ("set_current_job", {"job_id": str(resume_b.inputs.user_job_id)})
            )
        return batch(*crosses)

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await user_b.post(f"{path_b}/messages", json=message_body("B 的确认卡"))
        )
        before_b = (await user_b.get(path_b)).json()
        product_b = (await user_b.get(resume_b.path)).json()
        for path in (path_b, path_a):
            blocked = await user_a.post(
                f"{path}/actions/{card['action_id']}", json={"decision": "confirm"}
            )
            assert blocked.status_code == 404
        assert (
            await user_a.post(f"/api/actions/{card['action_id']}/undo")
        ).status_code == 404

        result = await user_a.post(
            f"{path_a}/messages", json=message_body("尝试跨用户")
        )
        steps = [body for name, body in events(result) if name == "tool_end"]
        assert len(steps) == len(crosses)
        assert [step.get("status") for step in steps] == [404] * len(crosses)
        assert not any(name == "confirm" for name, _ in events(result))

    assert (await user_b.get(path_b)).json() == before_b
    assert (await user_b.get(resume_b.path)).json() == product_b


async def test_polish_and_ground_check_do_not_receive_freeform_memory(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    resume = await _resume(
        async_client, session_factory, "polish@example.invalid", with_citation=True
    )
    path = await conversation(async_client)
    quote = "第一条写得更偏工程"
    memory = "把我写成负责人"
    assert (
        await async_client.post(
            "/api/memories", json={"category": "agent_rule", "content": memory}
        )
    ).is_success
    assert (
        await async_client.put(
            "/api/writing-preference", json={"expected_revision": 0, "tone": "平实"}
        )
    ).is_success
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        messages = payload["messages"]
        if payload.get("stream"):
            assert memory not in messages[0]["content"]
            assert memory in messages[1]["content"]
            return batch(
                (
                    "edit_resume_item",
                    {
                        "run_id": str(resume.run_id),
                        "bullet_id": resume.bullet_id,
                        "mode": "polish",
                        "quote": quote,
                    },
                )
            )
        requests.append(messages)
        if messages[0]["content"].startswith(load_prompt("edit_bullet").text):
            return completion_response(dumps({"text": FACT_ROWS[0][-1]}))
        return completion_response(
            dumps({"verdict": "supported", "unsupported_spans": []})
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        response = await async_client.post(f"{path}/messages", json=message_body(quote))

    card = card_of(response)
    assert card["args"]["text"] == FACT_ROWS[0][-1]
    assert set(card["args"]) == {
        "run_id",
        "bullet_id",
        "base_version_id",
        "previous_text",
        "text",
        "check",
    }
    assert len(requests) == 2
    assert "语气平实" in requests[0][0]["content"]
    assert quote in requests[0][1]["content"]
    assert quote not in str(requests[1])
    assert memory not in str(requests)


async def test_ambiguous_replacement_asks_for_the_full_bullet(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    resume = await _resume(
        async_client, session_factory, "ambiguous-edit@example.invalid"
    )
    path = await conversation(async_client)

    def respond(request: httpx.Request) -> httpx.Response:
        assert loads(request.content).get("stream")
        return batch(
            (
                "edit_resume_item",
                {
                    "run_id": str(resume.run_id),
                    "bullet_id": resume.bullet_id,
                    "mode": "replace",
                    "quote": "参与",
                },
            )
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        response = await async_client.post(
            f"{path}/messages", json=message_body("别写「主导」，改成「参与」")
        )
    assert card_of(response)["tool"] == "ask_user"


async def test_replace_accepts_the_whole_sentence_as_the_quote(
    async_client: httpx.AsyncClient, session_factory: Factory
) -> None:
    """模型常把「第一条改成：X」整句当引用；应按 X 处理并出确认卡，而不是退回澄清。

    来源：任务 AB 开发集 e12-dev-16。
    """
    resume = await _resume(
        async_client,
        session_factory,
        "whole-sentence@example.invalid",
        with_citation=True,
    )
    path = await conversation(async_client)
    sentence = "第一条改成：负责仓库出库对账工具的导入模块，兼容两种表头。"

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            return completion_response(
                dumps({"verdict": "supported", "unsupported_spans": []})
            )
        if payload["messages"][-1]["role"] == "tool":
            return reply()
        return batch(
            ("read_resume", {"run_id": str(resume.run_id)}),
            (
                "edit_resume_item",
                {
                    "run_id": str(resume.run_id),
                    "bullet_id": resume.bullet_id,
                    "mode": "replace",
                    "quote": sentence,
                },
            ),
        )

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        card = card_of(
            await async_client.post(f"{path}/messages", json=message_body(sentence))
        )

    assert card["tool"] == "edit_resume_item"
    assert card["args"]["text"] == "负责仓库出库对账工具的导入模块，兼容两种表头"


async def test_recovery_after_job_choice_commit_opens_one_conversation(
    async_client: httpx.AsyncClient,
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 提问卡不走 apply_write，恢复重跑执行节点时只能靠卡上已存的结果防止重复执行。
    await sign_in(async_client, "recover-job-choice@example.invalid")
    user_id = UUID((await async_client.get("/api/me")).json()["user_id"])
    first = await seed_inputs(session_factory, user_id)
    path = await conversation(async_client)
    assert (
        await async_client.put(path, json={"current_job_id": str(first.user_job_id)})
    ).status_code == 200
    original = graph._apply
    committed = asyncio.Event()

    async def stop_after_commit(agent, state):
        await original(agent, state)
        committed.set()
        # 停在提交之后、检查点前进之前，模拟进程在这里退出。
        await asyncio.Future()

    def respond(request: httpx.Request) -> httpx.Response:
        payload = loads(request.content)
        if not payload.get("stream"):
            return completion_response(dumps(OUTPUT))
        if any(item["role"] == "tool" for item in payload["messages"]):
            return reply()
        return batch(("parse_jd", {"source": 1}))

    async with fake_upstream(respond) as fake:
        app.dependency_overrides[get_model_client] = lambda: fake
        requested = await async_client.post(
            f"{path}/messages",
            json=message_body(attachments=[{"kind": "jd", "text": JD}]),
        )
        card = card_of(requested)
        assert card["args"]["type"] == "job_choice"
        run_id = UUID(done_of(requested)["run_id"])
        monkeypatch.setattr(graph, "_apply", stop_after_commit)
        deciding = asyncio.create_task(
            async_client.post(
                f"{path}/actions/{card['action_id']}",
                json={"decision": "confirm", "job_choice": "new"},
            )
        )
        async with asyncio.timeout(5):
            try:
                await committed.wait()
            finally:
                app.state.run_launcher.cancel_runs([run_id])
                await deciding
        opened = (await async_client.get("/api/conversations")).json()
        assert len(opened) == 2
        monkeypatch.setattr(graph, "_apply", original)
        await _restart_runtime(session_factory, monkeypatch)
        await app.state.agent_runtime.recover_decided_runs(
            session_factory, fake, app.state.run_launcher.launch
        )
        await app.state.run_launcher.wait_all()

    assert (await async_client.get("/api/conversations")).json() == opened
    run = (await async_client.get(path)).json()
    assert run["pending_action"] is None
