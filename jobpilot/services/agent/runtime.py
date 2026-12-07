"""后台进程执行或恢复图。SSE 订阅者离开时，业务任务继续执行。"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Sequence
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from typing import Any
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command, StateSnapshot
from openai import APIConnectionError, AsyncOpenAI
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from jobpilot.config import settings
from jobpilot.db.checkpoints import checkpoint_saver
from jobpilot.db.conversations import (
    add_message,
    conversation_thread,
    find_action,
    find_conversation,
    latest_confirmation,
    owned_agent_run,
    waiting_agent_runs,
)
from jobpilot.db.models import (
    ActionStatus,
    AgentAction,
    AiRun,
    MessageRole,
    RunStatus,
    StopReason,
)
from jobpilot.db.runs import ACTIVE_RUN_STATUSES, finish_run
from jobpilot.diagnostics import describe_error, error_locations
from jobpilot.services.agent.context.citations import (
    extract_validated_citations,
    resolve_citation_locators,
)
from jobpilot.services.agent.context.compaction import (
    CompactConflict,
    CompactSchedule,
    schedule_compaction,
)
from jobpilot.services.agent.context.context import serialize
from jobpilot.services.agent.context.window_messages import CurrentInputOverflow
from jobpilot.services.agent.graph import build_agent_graph
from jobpilot.services.agent.questions import load_question_card
from jobpilot.services.agent.tools import TOOLS
from jobpilot.services.agent.types import (
    AgentDeps,
    CancelRuns,
    Payload,
    _keep_running,
)
from jobpilot.services.llm.llm_gateway import DailyModelQuotaError
from jobpilot.services.memory.message_index import index_finished_run

logger = logging.getLogger("uvicorn.error").getChild("agent")
_TIMEOUT_REPLY = "本轮已达到时长上限。已完成的步骤保留在对话中。"
_ERROR_REPLY = "本轮对话未完成。可以查看已完成步骤，或重新发消息。"
# 网关已经按 model_max_attempts 重发过仍连不上，多半是网络或代理，告诉用户该查什么。
_CONNECTION_REPLY = (
    "这一轮没有完成：连不上模型服务（网络超时或中断）。检查网络或代理后重新发送即可。"
)
LaunchTask = Callable[[UUID, Coroutine[Any, Any, None]], None]


class ConfirmationStatus(StrEnum):
    """等确认的运行对外的三种状态：等用户决定、决定已保存但没有进程在执行、本进程正在执行决定。"""

    WAITING_DECISION = "waiting_decision"
    DECISION_SAVED = "decision_saved"
    RECOVERING = "recovering"


def confirmation_status(
    run: AiRun,
    card: AgentAction | None,
    recovery_action_id: UUID | None = None,
) -> ConfirmationStatus | None:
    """从已公开的卡和进程中的恢复任务推导状态。"""
    if run.status != RunStatus.WAITING_CONFIRMATION or card is None:
        return None
    if card.status == ActionStatus.PENDING:
        return ConfirmationStatus.WAITING_DECISION
    if card.decision_json is None:
        return None
    # 业务写入后，图仍可能尚未提交下一张卡或最终回复。
    if recovery_action_id == card.action_id:
        return ConfirmationStatus.RECOVERING
    return ConfirmationStatus.DECISION_SAVED


class EventStream:
    """同一进程内重连可旁听当前执行。数据库保存可以跨进程重读的步骤。"""

    def __init__(self, action_id: UUID | None = None) -> None:
        self.action_id = action_id
        self.events: list[tuple[str, Payload]] = []
        self.changed = asyncio.Event()
        self.closed = False

    def emit(self, name: str, event: Payload) -> None:
        self.events.append((name, event))
        self.changed.set()

    def close(self) -> None:
        self.closed = True
        self.changed.set()

    async def iterate(self) -> AsyncIterator[str]:
        offset = 0
        while True:
            while offset < len(self.events):
                name, payload = self.events[offset]
                offset += 1
                yield f"event: {name}\ndata: {serialize(payload)}\n\n"
            if self.closed:
                return
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=15)
            except TimeoutError:
                yield ": keep-alive\n\n"


def card_payload(action: AgentAction) -> Payload:
    """确认卡和提问卡推给界面、存进消息步骤时用的同一份格式。"""
    asks_question = action.tool == "ask_user"
    args = (
        load_question_card(action.args_json).model_dump(mode="json")
        if asks_question
        else action.args_json
    )
    return {
        "action_id": str(action.action_id),
        "run_id": str(action.run_id),
        "tool": action.tool,
        "args": args,
        "status": action.status,
        "kind": "question" if asks_question else "confirmation",
        # 界面据此显示撤销入口；写在工具注册表上，不在这里再列一份名单。
        # 已经下线的工具没有标注，按不能撤销处理。
        "undoable": TOOLS[action.tool].undoable if action.tool in TOOLS else False,
    }


def action_result(action: AgentAction) -> Payload:
    return {
        "action_id": str(action.action_id),
        "tool": action.tool,
        "status": ActionStatus.EXECUTED
        if action.status == ActionStatus.UNDONE
        else action.status,
        "result": action.result_json,
    }


def done_event(run: AiRun, action: AgentAction | None = None) -> Payload:
    """一段执行结束时的 done 事件；带上刚执行的卡，界面据此更新那张卡。"""
    result = {
        "run_id": str(run.run_id),
        "status": run.status,
        "stop_reason": run.stop_reason,
    }
    if action:
        result["action"] = action_result(action)
    return result


class AgentRuntime:
    """管理可旁听的执行片段，写入的幂等性由数据库保证。"""

    def __init__(self) -> None:
        self.streams: dict[UUID, EventStream] = {}

    def open(self, run_id: UUID, action_id: UUID | None) -> EventStream:
        stream = EventStream(action_id)
        self.streams[run_id] = stream
        return stream

    def start(
        self,
        sessions: async_sessionmaker[AsyncSession],
        client: AsyncOpenAI,
        run: AiRun,
        launch: LaunchTask,
        *,
        action_id: UUID | None = None,
        cancel_runs: CancelRuns | None = None,
    ) -> EventStream:
        """认领当前执行片段，重复请求订阅已存在的执行。"""
        current = self.streams.get(run.run_id)
        if current is not None and current.action_id == action_id:
            return current
        engine = sessions.kw["bind"]
        if not isinstance(engine, AsyncEngine):
            raise RuntimeError("对话 Agent 需要异步数据库引擎")
        stream = self.open(run.run_id, action_id)
        launch(
            run.run_id,
            self.run(
                sessions,
                engine.url,
                client,
                run,
                stream,
                action_id=action_id,
                launch=launch,
                cancel_runs=cancel_runs,
            ),
        )
        return stream

    async def recover_decided_runs(
        self,
        sessions: async_sessionmaker[AsyncSession],
        client: AsyncOpenAI,
        launch: LaunchTask,
    ) -> None:
        """启动时补做已经保存的决定。仍待用户决定的卡保持等待。"""
        async with sessions() as session:
            for run in await waiting_agent_runs(session):
                card = await latest_confirmation(run.user_id, session, run.run_id)
                current = self.streams.get(run.run_id)
                if (
                    confirmation_status(
                        run, card, current.action_id if current else None
                    )
                    == ConfirmationStatus.DECISION_SAVED
                ):
                    self.start(sessions, client, run, launch, action_id=card.action_id)

    async def run(
        self,
        sessions: async_sessionmaker[AsyncSession],
        database_url: URL,
        client: AsyncOpenAI,
        run: AiRun,
        stream: EventStream,
        *,
        action_id: UUID | None = None,
        launch: LaunchTask | None = None,
        cancel_runs: CancelRuns | None = None,
    ) -> None:
        """执行一段并保证收尾：出了异常也要把运行标成结束，并关闭事件流。

        这一轮结束后顺带安排自动压缩，最后把新消息写入跨对话索引。
        """
        try:
            finished = await _drive(
                sessions, database_url, client, run, stream, action_id, cancel_runs
            )
            if finished and launch is not None:
                await _auto_compact(
                    CompactSchedule(
                        sessions,
                        client,
                        launch,
                        run.user_id,
                        run.conversation_id,
                        automatic=True,
                    )
                )
        except Exception as error:
            await _finish_after_error(sessions, run, stream, error, action_id)
        finally:
            if self.streams.get(run.run_id) is stream:
                self.streams.pop(run.run_id)
            stream.close()
        await index_finished_run(sessions, run.user_id, run.run_id)


async def _auto_compact(schedule: CompactSchedule) -> None:
    """自动压缩只是顺带安排，失败不影响这一轮；已有压缩在进行时直接跳过。"""
    try:
        await schedule_compaction(schedule)
    except CompactConflict:
        return
    except Exception as error:
        logger.warning("自动压缩安排失败（%s）", describe_error(error))


# recursion_limit 数的是图的节点步数，不是工具次数。一次工具调用最多经过
# select_tool → propose_action → await_confirmation → apply_action，
# 之后还要再调一次模型，按每次 6 步估算留出余量；
# 另加建上下文、首次调用模型和收尾的固定步数。
_STEPS_PER_TOOL_CALL = 6
_FIXED_STEPS = 12


def _graph_config(run: AiRun) -> RunnableConfig:
    return {
        "configurable": {"thread_id": run.thread_id},
        "recursion_limit": settings.agent_limits.tool_calls * _STEPS_PER_TOOL_CALL
        + _FIXED_STEPS,
    }


def _interrupted_action(snapshot: StateSnapshot) -> UUID | None:
    """图停在等待确认节点时，返回它在等的那张卡。"""
    if not snapshot.interrupts:
        return None
    return UUID(snapshot.interrupts[0].value["action_id"])


@dataclass(frozen=True)
class _GraphStart:
    """图这一段从哪里开始跑，以及这一段还能用多少秒。

    input_state 为 None 表示沿检查点继续；Command(resume=True) 表示从等待确认处接着跑。
    """

    input_state: dict[str, str] | Command | None
    has_work: bool
    seconds: float


def _new_turn(run: AiRun) -> _GraphStart:
    return _GraphStart({"run_id": str(run.run_id)}, True, settings.agent_limits.seconds)


def _resumed_turn(snapshot: StateSnapshot) -> _GraphStart:
    """用户对卡做了决定后，从检查点接着跑。

    时长预算用检查点里剩下的秒数，用户考虑的时间不算在内。检查点没停在卡上、
    但还有下一个节点，说明上次进程在执行中退出，沿检查点继续；两者都没有，
    说明图在上次进程里已经跑完、只是没来得及收尾，这时不再执行图，直接收尾。
    """
    card = _interrupted_action(snapshot)
    return _GraphStart(
        Command(resume=True) if card else None,
        card is not None or bool(snapshot.next),
        snapshot.values["seconds_left"],
    )


def _other_pending_card(
    snapshot: StateSnapshot, run: AiRun, action_id: UUID
) -> UUID | None:
    """恢复前核对检查点，图已经停在另一张卡上时返回那张卡。

    这说明 action_id 那张卡的决定已经执行过，图往前走到了下一张卡，
    这次恢复不用再跑图，只要重新等那张新卡。
    """
    if snapshot.values.get("run_id") != str(run.run_id):
        raise ValueError("检查点不属于当前对话运行")
    card = _interrupted_action(snapshot)
    return card if card is not None and card != action_id else None


def _agent_deps(
    sessions: async_sessionmaker[AsyncSession],
    client: AsyncOpenAI,
    run: AiRun,
    stream: EventStream,
    cancel_runs: CancelRuns | None,
    seconds: float,
) -> AgentDeps:
    """图节点要用的依赖；计时从创建这一刻开始。"""
    return AgentDeps(
        sessions,
        client,
        run.user_id,
        run.conversation_id,
        run.run_id,
        stream.emit,
        monotonic(),
        seconds,
        cancel_runs or _keep_running,
    )


async def _drive(
    sessions: async_sessionmaker[AsyncSession],
    database_url: URL,
    client: AsyncOpenAI,
    run: AiRun,
    stream: EventStream,
    action_id: UUID | None,
    cancel_runs: CancelRuns | None,
) -> bool:
    """执行新的一轮，或在用户对卡做了决定后（action_id）恢复执行。

    返回 True 表示这一轮已经结束；停下来等用户确认时返回 False。
    """
    if run.thread_id != conversation_thread(run.user_id, run.conversation_id):
        raise ValueError("对话运行的检查点线程不匹配")
    config = _graph_config(run)
    start = _new_turn(run)
    async with checkpoint_saver(database_url) as saver:
        deps = _agent_deps(sessions, client, run, stream, cancel_runs, start.seconds)
        graph = build_agent_graph(deps, saver)
        if action_id is not None:
            snapshot = await graph.aget_state(config)
            other = _other_pending_card(snapshot, run, action_id)
            if other is not None:
                await _pause(sessions, run, stream, other, action_id)
                return False
            start = _resumed_turn(snapshot)
            # 剩余秒数变了，节点里的计时要按新的预算重建。
            deps = _agent_deps(
                sessions, client, run, stream, cancel_runs, start.seconds
            )
            graph = build_agent_graph(deps, saver)
        async with asyncio.timeout(start.seconds):
            if start.has_work:
                await graph.ainvoke(start.input_state, config, durability="sync")
            snapshot = await graph.aget_state(config)
    return await _close_turn(sessions, run, stream, snapshot, action_id)


async def _close_turn(
    sessions: async_sessionmaker[AsyncSession],
    run: AiRun,
    stream: EventStream,
    snapshot: StateSnapshot,
    action_id: UUID | None,
) -> bool:
    """按图停下时的检查点收尾：停在卡上就等用户，否则把这一轮标成结束。"""
    if interrupted := _interrupted_action(snapshot):
        await _pause(sessions, run, stream, interrupted, action_id)
        return False
    values = snapshot.values
    # 额度用完时回复是程序写的固定提示，不是模型答复。
    notice = values.get("budget_exhausted", False)
    stopped = notice or values.get("tool_limit_reached", False)
    await _finish(
        sessions,
        run,
        stream,
        RunStatus.BUDGET_EXHAUSTED if stopped else RunStatus.SUCCEEDED,
        values.get("reply", ""),
        action_id,
        StopReason.BUDGET_EXHAUSTED if stopped else None,
        from_model=not notice,
        citation_sources=values.get("citation_sources", ()) if not notice else (),
    )
    return True


async def _finish_after_error(
    sessions: async_sessionmaker[AsyncSession],
    run: AiRun,
    stream: EventStream,
    error: Exception,
    action_id: UUID | None,
) -> None:
    """按异常种类收尾，保证订阅者收到结束事件，界面不会一直等。

    输入超出窗口和当日额度用完是用户能处理的，原样告诉用户；超时按额度用完处理；
    其他异常记日志，只给用户通用提示。
    """
    if isinstance(error, (CurrentInputOverflow, DailyModelQuotaError)):
        await _finish(sessions, run, stream, RunStatus.FAILED, str(error), action_id)
        return
    if isinstance(error, TimeoutError):
        await _finish(
            sessions,
            run,
            stream,
            RunStatus.BUDGET_EXHAUSTED,
            _TIMEOUT_REPLY,
            action_id,
            StopReason.BUDGET_EXHAUSTED,
        )
        return
    logger.warning(
        "对话运行 %s 退出（%s），调用栈：%s",
        run.run_id,
        describe_error(error),
        error_locations(error),
    )
    reply = _CONNECTION_REPLY if isinstance(error, APIConnectionError) else _ERROR_REPLY
    await _finish(sessions, run, stream, RunStatus.FAILED, reply, action_id)


async def _lock_open_run(session: AsyncSession, original: AiRun) -> AiRun | None:
    """锁住运行行再改状态；运行已经结束时返回 None，不覆盖已经写下的结束状态。"""
    run = await owned_agent_run(
        original.user_id,
        session,
        original.conversation_id,
        original.run_id,
        lock=True,
    )
    if run is None or run.status not in ACTIVE_RUN_STATUSES:
        return None
    return run


async def _pause(
    sessions: async_sessionmaker[AsyncSession],
    original: AiRun,
    stream: EventStream,
    next_action_id: UUID,
    completed_action: UUID | None,
) -> None:
    """把运行标成等待确认，并把新卡推给界面。

    completed_action 是这次恢复刚执行完的卡，随 done 事件带回它的结果。
    """
    async with sessions.begin() as session:
        conversation = await find_conversation(
            original.user_id, session, original.conversation_id, lock=True
        )
        run = await _lock_open_run(session, original)
        if conversation is None or run is None:
            return
        action = await find_action(
            original.user_id,
            session,
            next_action_id,
            conversation_id=original.conversation_id,
        )
        previous = (
            await find_action(original.user_id, session, completed_action)
            if completed_action
            else None
        )
        if action is None or action.status != ActionStatus.PENDING:
            raise ValueError("检查点没有对应的待确认卡")
        card = card_payload(action)
        await add_message(
            session,
            run,
            MessageRole.TOOL,
            f"confirm:{next_action_id}",
            "",
            steps=[{"confirm": card}],
        )
        run.status = RunStatus.WAITING_CONFIRMATION
    stream.emit("confirm", card)
    stream.emit("done", done_event(run, previous))


async def _finish(
    sessions: async_sessionmaker[AsyncSession],
    original: AiRun,
    stream: EventStream,
    status: RunStatus,
    reply: str,
    action_id: UUID | None,
    stop_reason: StopReason | None = None,
    *,
    from_model: bool = False,
    citation_sources: Sequence[Payload] = (),
) -> None:
    """把运行标成结束，保存最后一条助手消息，再把结束事件推给订阅者。

    from_model 区分模型写的答复和程序给的固定提示，只有模型答复要抽取引用。
    action_id 是这次恢复刚执行完的卡，随 done 事件带回它的结果。
    """
    citations = (
        extract_validated_citations(reply, citation_sources)
        if from_model and reply
        else []
    )
    steps = [{"citations": citations}] if citations else []
    resolved_citations: list[Payload] = []
    async with sessions.begin() as session:
        run = await _lock_open_run(session, original)
        if run is None:
            return
        await finish_run(session, run.user_id, run.run_id, status)
        run.stop_reason = stop_reason
        # 程序生成的固定提示另用键名，跨对话索引只收模型写的答复。
        key = "final" if from_model else "notice"
        await add_message(session, run, MessageRole.ASSISTANT, key, reply, steps=steps)
        if citations:
            resolved_citations = await resolve_citation_locators(
                session, run.user_id, citations
            )
        action = (
            await find_action(run.user_id, session, action_id) if action_id else None
        )
    _emit_finish(stream, run, status, reply, action, from_model, resolved_citations)


def _emit_finish(
    stream: EventStream,
    run: AiRun,
    status: RunStatus,
    reply: str,
    action: AgentAction | None,
    from_model: bool,
    citations: list[Payload],
) -> None:
    """先按情况补发至多一个事件（失败、卡执行出错、固定提示或引用），最后发 done。"""
    if status == RunStatus.FAILED:
        stream.emit("error", {"message": reply})
    elif action and action.result_json and "error" in action.result_json:
        stream.emit("error", action.result_json)
    elif status == RunStatus.BUDGET_EXHAUSTED and not from_model:
        # 固定提示没有经过模型流，要单独发；发前先清掉之前可能流出的草稿文字。
        stream.emit("text_reset", {})
        stream.emit("text", {"text": reply})
    elif citations:
        stream.emit("citations", {"citations": citations})
    stream.emit("done", done_event(run, action))
