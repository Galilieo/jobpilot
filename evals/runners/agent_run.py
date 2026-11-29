"""在独立测试库里按场景驱动对话 Agent，记录工具调用、卡片、自动记录和最终状态。

E12、E8、E13 端到端共用这条执行路径：进程内的真实应用和运行时，只把数据库和模型
客户端换成评测用的。pytest 用假上游走同一段代码。不负责计分（见各项 *_score）。

在仓库根目录运行：
    python -m evals.runners.agent_run --eval e12 --split dev --thinking off
正式测试（--split test）要求测试集已封存并提交；同一份封存的结果文件只建一次，
中断后带同样的参数再运行会接着跑没完成的场景。
"""

import asyncio
import json
import os
from argparse import ArgumentParser, Namespace, RawDescriptionHelpFormatter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

import httpx
from alembic.config import Config
from evals.runners import agent_scenarios, agent_seed
from evals.runners.agent_records import (
    Recorder,
    action_view,
    application_state,
    fact_state,
    job_count,
    memory_snapshot,
    parse_sse,
    run_state,
    summarize_call,
    usage_of,
    user_actions,
)
from evals.runners.agent_scenarios import (
    DATASET_VERSION,
    DeleteMemory,
    EvalName,
    Scenario,
    Split,
    Turn,
    UndoRecord,
    Decision,
    category_counts,
    digest,
    require_sealed,
)
from evals.runners.e3_match_io import write_record
from evals.runners.w_budget import (
    BUDGET_ENV,
    LEGACY_BUDGET_ENV,
    BatchLimitReached,
    evaluation_http_client,
    frozen_git_state,
)
from jobpilot.api.deps import get_model_client, get_session, get_session_factory
from jobpilot.config import REPO_ROOT, ModelPurpose, settings
from jobpilot.db.models import ActionStatus
from jobpilot.db.session import create_database_engine
from jobpilot.main import app
from openai import AsyncOpenAI
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker

from alembic import command

Payload = dict[str, Any]
Factory = async_sessionmaker[Any]
PageOp = DeleteMemory | UndoRecord
Progress = Callable[[Payload], None]
RESULTS = REPO_ROOT / "evals" / "results"
# 一轮里最多替用户点几次卡片；超过说明模型在循环，停下来让人看记录。
MAX_DECISIONS_PER_TURN = 5


@asynccontextmanager
async def eval_app(
    factory: Factory, model_client: AsyncOpenAI
) -> AsyncIterator[httpx.AsyncClient]:
    """进程内的真实应用：只换数据库和模型客户端，运行时、确认卡和恢复都是产品的。"""

    async def get_eval_session() -> AsyncIterator[None]:
        async with factory() as session:
            yield session

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_session] = get_eval_session
    app.dependency_overrides[get_session_factory] = lambda: factory
    app.dependency_overrides[get_model_client] = lambda: model_client
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://evalserver", timeout=None
        ) as client:
            yield client
    finally:
        # 消息索引和自动压缩在后台任务里，等它们结束再交还应用。
        await app.state.run_launcher.wait_all()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def _pending_card(batch: list[tuple[str, Payload]]) -> Payload | None:
    """这一批事件结束时，运行是否停在一张待决定的卡上。"""
    done = next((body for name, body in reversed(batch) if name == "done"), None)
    if done is None or done.get("status") != "waiting_confirmation":
        return None
    return next((body for name, body in reversed(batch) if name == "confirm"), None)


def _rendered_text(events: list[tuple[str, Payload]]) -> str:
    """还原界面上最终看到的文字：text_reset 会清掉之前流出的草稿。"""
    rendered = ""
    for name, body in events:
        if name == "text_reset":
            rendered = ""
        elif name == "text":
            rendered += body.get("text", "")
    return rendered


def _message_body(turn: Turn) -> Payload:
    return {
        "client_message_id": str(uuid4()),
        "content": turn.user,
        "attachments": [item.model_dump(mode="json") for item in turn.attachments],
    }


class ScenarioRunner:
    """在给定的应用和数据库上逐个执行场景，每个场景一个合成账号。"""

    def __init__(self, client: httpx.AsyncClient, factory: Factory, recorder: Recorder):
        self.client = client
        self.factory = factory
        self.recorder = recorder
        self.user_id: UUID | None = None
        self.history_labels: dict[int, str] = {}

    async def run(self, scenario: Scenario) -> Payload:
        started = monotonic()
        record: Payload = {
            "id": scenario.id,
            "split": scenario.split,
            "category": scenario.category,
            # 标注随记录保存：计分和回看只依赖这一份结果，不受之后改数据集的影响。
            "scenario": scenario.model_dump(mode="json"),
            "user_id": None,
            "start": {},
            "segments": [],
            "usage": None,
            "seconds": 0.0,
            "error": None,
        }
        try:
            self.user_id = await agent_seed.register(self.client, scenario.id)
            record["user_id"] = str(self.user_id)
            with self._tool_limit(scenario.start.tool_calls):
                record["start"] = await self._seed_start(scenario)
                for index, segment in enumerate(scenario.segments, 1):
                    record["segments"].append(
                        await self._segment(
                            scenario, index, segment, record["start"]["job_id"]
                        )
                    )
            async with self.factory() as session:
                record["usage"] = await usage_of(session, self.user_id)
        except Exception as error:
            record["error"] = f"{type(error).__name__}: {error}"
        finally:
            if self.user_id is not None:
                await agent_seed.remove_account(self.factory, self.user_id)
                self.user_id = None
        record["seconds"] = round(monotonic() - started, 2)
        return record

    @contextmanager
    def _tool_limit(self, override: int | None) -> Iterator[None]:
        """个别场景调低每轮工具上限；其余场景和默认配置不变。"""
        original = settings.agent_limits.tool_calls
        if override is not None:
            settings.agent_limits.tool_calls = override
        try:
            yield
        finally:
            settings.agent_limits.tool_calls = original

    async def _seed_start(self, scenario: Scenario) -> Payload:
        pair = agent_seed.pair_for(scenario.start, scenario.split)
        state: Payload = {
            "profile": pair.key if pair else None,
            "job_id": None,
            "resume_run_id": None,
            "history_conversations": 0,
            "history_labels": {},
        }
        if pair is not None:
            async with self.factory.begin() as session:
                profile = await agent_seed.seed_profile(session, self.user_id, pair)
                if scenario.start.resume:
                    state["resume_run_id"] = str(
                        await agent_seed.seed_tailored_resume(
                            session, profile, pair, scenario.start.resume_header
                        )
                    )
            state["job_id"] = str(profile.user_job_id)
        if scenario.start.applications:
            state["applications"] = await agent_seed.seed_applications(
                self.client,
                UUID(state["job_id"]),
                UUID(state["resume_run_id"]),
                scenario.start.applications,
            )
        await agent_seed.seed_memories(self.client, scenario.start.memories)
        await agent_seed.seed_writing_preference(
            self.client, scenario.start.writing_preference
        )
        if scenario.start.history:
            count, labels = await agent_seed.seed_history(
                self.factory, self.user_id, scenario.split
            )
            state["history_conversations"] = count
            # JSON 的键只能是字符串；对照表同时留给计分脚本把搜索命中对回标注消息。
            state["history_labels"] = {str(seq): label for seq, label in labels.items()}
            self.history_labels = labels
        return state

    async def _segment(
        self, scenario: Scenario, index: int, segment, job_id: str | None
    ) -> Payload:
        created = await self.client.post(
            "/api/conversations",
            json={
                "title": f"AB {scenario.id} 第 {index} 段",
                "current_job_id": job_id if segment.job else None,
            },
        )
        if created.status_code != 201:
            raise RuntimeError(f"建对话失败：{created.status_code} {created.text}")
        turns: list[Payload] = []
        for number, spec in enumerate(segment.turns, 1):
            turn = await self._turn(created.json()["conversation_id"], spec, number)
            turns.append(turn)
            # 上一轮的卡片没处理时后面的消息发不出去，不再硬发。
            if turn["blocked"]:
                break
        page_ops = [await self._page_op(op) for op in segment.after]
        async with self.factory() as session:
            snapshot = await memory_snapshot(session, self.user_id)
            facts = await fact_state(session, self.user_id)
            applications = await application_state(session, self.user_id)
            jobs = await job_count(session, self.user_id)
            actions = await user_actions(session, self.user_id)
        return {
            "conversation_id": created.json()["conversation_id"],
            "job_bound": segment.job,
            "turns": turns,
            "page_ops": page_ops,
            "snapshot": {
                **snapshot,
                "facts": facts,
                "applications": applications,
                "jobs": jobs,
                "actions": [action_view(action) for action in actions],
            },
        }

    async def _turn(self, conversation_id: str, spec: Turn, number: int) -> Payload:
        first = len(self.recorder.calls)
        path = f"/api/conversations/{conversation_id}"
        response = await self.client.post(f"{path}/messages", json=_message_body(spec))
        record: Payload = {
            "number": number,
            "user": spec.user,
            "attachments": [item.model_dump(mode="json") for item in spec.attachments],
            "http_status": response.status_code,
            "blocked": response.status_code == 409,
            "decisions": [],
        }
        if response.status_code != 200:
            record["error"] = response.text[:500]
            return record
        batches = [parse_sse(response.text)]
        card = _pending_card(batches[-1])
        while (
            card is not None
            and spec.decide is not None
            and len(batches) <= MAX_DECISIONS_PER_TURN
        ):
            record["decisions"].append(_decision_body(spec.decide, card))
            decided = await self.client.post(
                f"{path}/actions/{card['action_id']}", json=record["decisions"][-1]
            )
            if decided.status_code != 200:
                record["error"] = (
                    f"决定被拒绝：{decided.status_code} {decided.text[:300]}"
                )
                break
            batches.append(parse_sse(decided.text))
            card = _pending_card(batches[-1])
        await app.state.run_launcher.wait_all()
        events = [event for batch in batches for event in batch]
        done = next((body for name, body in reversed(events) if name == "done"), {})
        run_id = UUID(done["run_id"]) if done.get("run_id") else None
        state: Payload = {
            "tools_executed": [],
            "cards": [],
            "auto_records": [],
            "citations": [],
        }
        if run_id is not None:
            async with self.factory() as session:
                state = await run_state(session, run_id, self.user_id)
        for citation in state["citations"]:
            citation["label"] = self.history_labels.get(citation.get("seq"))
        record.update(
            state,
            run_id=str(run_id) if run_id else None,
            status=done.get("status"),
            stop_reason=done.get("stop_reason"),
            model_calls=[
                summarize_call(call, keep_request=call.stream)
                for call in self.recorder.calls[first:]
            ],
            rendered_text=_rendered_text(events),
            text_resets=sum(name == "text_reset" for name, _ in events),
            error=next(
                (
                    body.get("message") or body.get("error") or "运行出错"
                    for name, body in events
                    if name == "error"
                ),
                None,
            ),
        )
        return record

    async def _page_op(self, op: PageOp) -> Payload:
        if isinstance(op, DeleteMemory):
            listing = await self.client.get("/api/memories")
            entry = next(
                (
                    item
                    for item in listing.json()["entries"]
                    if item["content"] == op.content
                ),
                None,
            )
            if entry is None:
                return {
                    "op": op.op,
                    "content": op.content,
                    "ok": False,
                    "error": "没有这条记忆",
                }
            # httpx 的 delete() 不带请求体参数，带修订号的删除要用通用请求。
            response = await self.client.request(
                "DELETE",
                f"/api/memories/{entry['memory_id']}",
                json={"expected_revision": entry["revision"]},
            )
            return {
                "op": op.op,
                "content": op.content,
                "ok": response.status_code == 204,
            }
        async with self.factory() as session:
            actions = [
                action
                for action in await user_actions(session, self.user_id)
                if action.tool == op.tool
                and action.decision_json is None
                and action.status == ActionStatus.EXECUTED
            ]
        if not actions:
            return {
                "op": op.op,
                "tool": op.tool,
                "ok": False,
                "error": "没有可撤销的自动记录",
            }
        response = await self.client.post(f"/api/actions/{actions[-1].action_id}/undo")
        return {
            "op": op.op,
            "tool": op.tool,
            "action_id": str(actions[-1].action_id),
            "ok": response.status_code == 200,
        }


def _decision_body(decide: Decision, card: Payload) -> Payload:
    """这一下点卡提交的请求体：发布事实库的卡要把「勾哪些」换成具体的条目。"""
    body = decide.model_dump(mode="json", exclude_none=True)
    if decide.items is not None:
        # items 是标注里的说法，接口只收具体的条目 ID。
        body.pop("items")
        body["item_ids"] = _selected_items(card, decide.items)
    return body


def _selected_items(card: Payload, mode: str) -> list[str]:
    """发布卡上的条目键：事实和教育用 ID，求职条件用字段名。"""
    args = card.get("args") or {}
    entries = [
        *(item for group in args.get("groups") or [] for item in group["items"]),
        *(args.get("criteria") or []),
        *(args.get("education") or []),
    ]
    chosen = "selectable" if mode == "all" else "default_checked"
    return [
        str(item["lineage_id"] or item["field"] or item["education_id"])
        for item in entries
        if item.get(chosen)
    ]


async def execute(
    scenarios: list[Scenario],
    factory: Factory,
    model_client_for: Callable[[Recorder], AsyncOpenAI],
    on_progress: Progress,
) -> list[Payload]:
    """按顺序执行场景；每个场景结束后调用 on_progress（保存进度、检查预算）。"""
    recorder = Recorder()
    records: list[Payload] = []
    model_client = model_client_for(recorder)
    try:
        async with eval_app(factory, model_client) as client:
            runner = ScenarioRunner(client, factory, recorder)
            for scenario in scenarios:
                record = await runner.run(scenario)
                records.append(record)
                on_progress(record)
    finally:
        await model_client.close()
    return records


def test_database_url() -> URL:
    """评测只写独立测试库，和 pytest 共用；绝不连开发库。"""
    url = settings.test_database_url
    if (
        url.host not in {"127.0.0.1", "localhost"}
        or url.database != "jobpilot_test"
        or url.database == settings.database_url.database
    ):
        raise RuntimeError("评测只允许使用与开发库分开的本机 jobpilot_test")
    return url


def migrate_test_database() -> None:
    """把测试库迁移到最新版本，做法和 pytest 的会话夹具相同。"""
    config = Config(str(REPO_ROOT / "jobpilot" / "alembic.ini"))
    config.cmd_opts = Namespace(x=["database=test"])
    command.upgrade(config, "head")


def configure_thinking(thinking: bool) -> None:
    """只改本次进程里的配置，不写回 .env。"""
    settings.agent = settings.agent.model_copy(update={"thinking": thinking})


def real_model_client(recorder: Recorder) -> AsyncOpenAI:
    """真实上游：请求先过预算账本（设了 JOBPILOT_EVAL_BUDGET 时），再过记录器。"""
    http_client, budget = evaluation_http_client(recorder.request, recorder.response)
    if budget is not None:
        budget.check()
    return AsyncOpenAI(
        api_key=settings.deepseek_api_key.get_secret_value(),
        base_url=settings.deepseek_base_url,
        http_client=http_client,
        max_retries=0,
    )


def batch_metadata(
    eval_name: EvalName, split: Split, thinking: bool, rows: list[Scenario], sha: str
) -> Payload:
    return {
        "eval": eval_name,
        "split": split,
        "thinking": thinking,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git": frozen_git_state(),
        "dataset": {
            "version": DATASET_VERSION,
            "sha256": sha,
            "count": len(rows),
            "categories": category_counts(rows),
        },
        "sealed": require_sealed(eval_name) if split == "test" else None,
        "config": {
            "agent": settings.agent.model_dump(),
            "limits": settings.agent_limits.model_dump(),
            "window": settings.effective_window(ModelPurpose.AGENT),
            "model_profile": settings.model_profile(ModelPurpose.AGENT).model_dump(),
        },
    }


def result_path(eval_name: EvalName, split: Split, thinking: bool, sha: str) -> Path:
    """开发集每次一个新文件；测试集按封存指纹定名，同一份只会有一个。"""
    mode = "on" if thinking else "off"
    if split == "test":
        return RESULTS / f"ab-{eval_name}-test-{mode}-{sha[:12]}.json"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return RESULTS / f"ab-{eval_name}-dev-{mode}-{sha[:12]}-{stamp}.json"


def _ledger_summary() -> Payload | None:
    path = next(
        (
            value
            for value in (os.environ.get(BUDGET_ENV), os.environ.get(LEGACY_BUDGET_ENV))
            if value
        ),
        None,
    )
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else None


async def run_batch(
    eval_name: EvalName,
    split: Split,
    thinking: bool,
    only: list[str] | None,
    limit: int | None,
) -> Path:
    rows = agent_scenarios.load(eval_name, split)
    if split == "test" and (only or limit):
        raise ValueError("正式测试集只跑完整的一份；中断后用同样的参数续跑")
    if only:
        missing = set(only) - {row.id for row in rows}
        if missing:
            raise ValueError(f"没有这些场景：{sorted(missing)}")
        rows = [row for row in rows if row.id in only]
    rows = rows[:limit] if limit else rows
    sha = digest(eval_name, split)
    path = result_path(eval_name, split, thinking, sha)
    if path.exists():
        if split != "test":
            raise FileExistsError(path)
        result = json.loads(path.read_text(encoding="utf-8"))
        if result["git"] != frozen_git_state():
            raise ValueError("续跑要和上一次是同一个提交")
        finished = {item["id"] for item in result["scenarios"] if item["error"] is None}
        rows = [row for row in rows if row.id not in finished]
    else:
        RESULTS.mkdir(parents=True, exist_ok=True)
        result = batch_metadata(eval_name, split, thinking, rows, sha)
        result["scenarios"] = []
        with path.open("x", encoding="utf-8"):
            pass
    if rows:
        await asyncio.to_thread(migrate_test_database)
        engine = create_database_engine(
            test_database_url(),
            connect_timeout_seconds=settings.database_connect_timeout_seconds,
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:

            def save(record: Payload) -> None:
                result["scenarios"].append(record)
                usage = record["usage"] or {}
                print(
                    f"{record['id']} {record['error'] or 'ok'} "
                    f"调用 {usage.get('calls', 0)} 次"
                    f" {usage.get('cost_micro_yuan', 0) / 1e6:.4f} 元",
                    flush=True,
                )
                write_record(path, result)

            await execute(rows, factory, real_model_client, save)
        finally:
            await engine.dispose()
    result["ledger"] = _ledger_summary()
    write_record(path, result)
    return path


def validate_only(eval_name: EvalName) -> None:
    for split in ("dev", "test"):
        rows = agent_scenarios.load(eval_name, split)
        print(split, len(rows), category_counts(rows), digest(eval_name, split))
    print("seal", require_sealed(eval_name))


def main() -> int:
    parser = ArgumentParser(
        description=__doc__, formatter_class=RawDescriptionHelpFormatter
    )
    parser.add_argument("--eval", choices=("e12", "e8", "e13"), required=True)
    parser.add_argument("--split", choices=("dev", "test"))
    parser.add_argument("--thinking", choices=("on", "off"), default="off")
    parser.add_argument(
        "--only", nargs="+", help="只跑这些场景，开发集重跑受影响的部分时用"
    )
    parser.add_argument("--limit", type=int, help="只跑前几条，用来估算费用")
    parser.add_argument(
        "--validate-only", action="store_true", help="只校验数据集和封存"
    )
    args = parser.parse_args()
    if args.validate_only or args.split is None:
        validate_only(args.eval)
        return 0
    configure_thinking(args.thinking == "on")
    try:
        path = asyncio.run(
            run_batch(
                args.eval, args.split, args.thinking == "on", args.only, args.limit
            )
        )
    except (ValueError, FileExistsError, BatchLimitReached) as error:
        parser.exit(1, f"{error}\n")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
