"""用 LangGraph 分离模型、工具提议、等待决定和执行节点。"""

from collections.abc import Callable
from functools import partial
from json import dumps, loads
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from openai import APIError
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.config import ModelPurpose, settings
from jobpilot.db.accounts import lock_active_account
from jobpilot.db.conversations import (
    add_message,
    agent_input,
    find_action,
    find_conversation,
    find_tool_action,
    owned_agent_run,
    propose_action,
    set_job_binding,
)
from jobpilot.db.memories import count_record_actions
from jobpilot.db.models import (
    ActionStatus,
    AgentAction,
    AiRun,
    Conversation,
    MessageRole,
)
from jobpilot.db.runs import ACTIVE_RUN_STATUSES
from jobpilot.db.session import read_snapshot
from jobpilot.services.agent.actions.actions import (
    apply_write,
    bind_job,
    lock_agent_job,
)
from jobpilot.services.agent.actions.history import HistoryArgs
from jobpilot.services.agent.actions.memory_actions import RECORD_TOOLS, prepare_memory
from jobpilot.services.agent.arguments import JobArgs, ParseJobArgs
from jobpilot.services.agent.context.citations import (
    mark_delivered_refs,
    register_citable_sources,
)
from jobpilot.services.agent.context.context import (
    TASK_STATE_TOOL_KEY,
    agent_prefix_and_task_state,
    append_task_state,
    build_context,
    serialize,
    serialize_tool_result,
    summarize_tool_call,
)
from jobpilot.services.agent.context.window_messages import (
    AgentRequest,
    AgentWindow,
    CurrentInputOverflow,
)
from jobpilot.services.agent.questions import (
    JOB_CHOICE_QUESTION,
    JobSelection,
    OrdinaryQuestions,
    load_question_card,
    number_questions,
    question_results,
)
from jobpilot.services.agent.tools import TOOL_DEFINITIONS, TOOLS, Tool
from jobpilot.services.agent.types import (
    MAX_QUESTIONS_PER_CARD,
    AgentDeps,
    AgentState,
    JobChoice,
    Payload,
    ToolArgs,
    ToolCall,
    ToolCategory,
    ToolContext,
    ToolError,
)
from jobpilot.services.facts.facts import TruncatedOutputError
from jobpilot.services.jobs.matching import MatchValidationError
from jobpilot.services.llm.llm_gateway import (
    AgentModelBudget,
    BudgetExhaustedError,
    ContextOverflowError,
    EmptyModelResponseError,
    request_completion,
)
from jobpilot.services.llm.prompts import load_prompt
from jobpilot.services.llm.request_window import (
    InputTokenHistory,
    estimate_request_tokens,
)
from jobpilot.services.memory.memory_scope import SCOPE_RULES
from jobpilot.services.tailoring.resume_versions import ResumeNotFoundError
from jobpilot.services.tailoring.tailoring_store import TailorInputError

_BUDGET_REPLY = "本轮额度已用完。已完成的步骤保留在对话中，可以发消息继续。"
_TOOL_FAILURES = (
    APIError,
    EmptyModelResponseError,
    ValidationError,
    TruncatedOutputError,
    MatchValidationError,
    TailorInputError,
)


_TOOL_LIMIT_RESULT = {
    "status": "tool_limit_reached",
    "error": "本轮工具调用次数已用完，这个调用没有执行。不要再调用工具，"
    "根据已经拿到的信息直接回答；没查全的地方如实告诉用户。",
}


def _exhausted() -> AgentState:
    return {"reply": _BUDGET_REPLY, "budget_exhausted": True, "next_tool": "finish"}


def _answer_without_tools(state: AgentState) -> AgentState:
    """工具次数用完时不丢掉已查到的结果，让模型再答一次。

    未执行的调用也要回一条工具消息，否则请求不符合工具调用协议。
    模型仍要调用工具时才停下并给出固定提示，避免循环。
    """
    if state.get("tool_limit_reached"):
        return _exhausted()
    skipped = [
        {
            "role": "tool",
            "tool_call_id": call["call_id"],
            "content": serialize(_TOOL_LIMIT_RESULT),
        }
        for call in state["calls"]
    ]
    return {
        "messages": [*state["messages"], *skipped],
        "calls": [],
        "switch_job_id": None,
        "clarification": None,
        "tool_limit_reached": True,
        "next_tool": "call_model",
    }


def _model_message(
    completion: ChatCompletion, turn: int
) -> tuple[Payload, list[ToolCall]]:
    """把模型输出拆成存进对话的 assistant 消息和待处理的工具调用。

    每个调用的 key 由轮次和位置组成，恢复时据此找回已经出过的卡。
    """
    message = completion.choices[0].message
    functions = [call for call in message.tool_calls or [] if call.type == "function"]
    # 把问题排到最后，合并同次模型输出中的提问，同时让工具回包顺序对应。
    functions.sort(key=lambda call: call.function.name == "ask_user")
    calls: list[ToolCall] = [
        {
            "call_id": call.id,
            "name": call.function.name,
            "arguments": call.function.arguments,
            "key": f"{turn}:{index}:{call.id}",
        }
        for index, call in enumerate(functions)
    ]
    output = {"role": "assistant", "content": message.content}
    reasoning = getattr(message, "reasoning_content", None)
    if functions and (reasoning or settings.agent.thinking):
        # 思考模式的接口要求带工具调用的 assistant 消息带回这个字段。
        # 模型没有推理时也要带空值，否则下一次请求会被拒（2026-11-28 实测）；
        # 思考模式关时接口不要求，没有推理就不发。
        output["reasoning_content"] = reasoning or ""
    if functions:
        output["tool_calls"] = [
            call.model_dump(include={"id", "type", "function"}) for call in functions
        ]
    return output, calls


def _validate_completion(completion: ChatCompletion) -> None:
    """既没有文字也没有工具调用，或工具调用 ID 重复，都算无效回复。"""
    choice = completion.choices[0]
    message = choice.message
    ids = [call.id for call in message.tool_calls or []]
    if len(ids) != len(set(ids)) or (not ids and not message.content):
        raise EmptyModelResponseError("对话模型未返回有效回复或工具调用")


def _uses_body_as_jd(call: ToolCall) -> bool:
    """这次调用是否把用户本轮正文当 JD 解析；当过 JD 的正文不再当记忆或简历用。"""
    if call["name"] != "parse_jd":
        return False
    try:
        return ParseJobArgs.model_validate_json(call["arguments"]).source == "message"
    except ValidationError:
        return False


def _shrink_tool_content(raw: str, limit: int) -> str:
    """压短工具回包时保留尾部更新的任务状态，避免缩窗后状态丢失。"""
    payload = loads(raw)
    if not isinstance(payload, dict) or TASK_STATE_TOOL_KEY not in payload:
        return serialize_tool_result(payload, limit=limit)
    task_state = payload[TASK_STATE_TOOL_KEY]
    rest = {key: value for key, value in payload.items() if key != TASK_STATE_TOOL_KEY}
    shrunk = loads(serialize_tool_result(rest, limit=limit))
    if isinstance(shrunk, dict):
        return serialize({**shrunk, TASK_STATE_TOOL_KEY: task_state})
    return serialize_tool_result(payload, limit=limit)


def _shrink_tool_results(
    state: AgentState,
    messages: list[ChatCompletionMessageParam],
    *,
    prefix_count: int = 1,
) -> list[ChatCompletionMessageParam]:
    """把本轮新产生的工具结果压短；固定前缀和之前轮次的历史保持原样。"""
    prior_end = prefix_count + sum(
        item["count"] for item in state.get("history_boundaries", [])
    )
    adapted = list(messages)
    limit = max(128, settings.agent_limits.tool_result_bytes // 8)
    for index in range(prior_end, len(adapted)):
        message = adapted[index]
        if message["role"] == "tool" and isinstance(message["content"], str):
            adapted[index] = {
                **message,
                "content": _shrink_tool_content(message["content"], limit),
            }
    return adapted


def _request_for(
    state: AgentState,
    messages: list[ChatCompletionMessageParam],
    window: AgentWindow,
    *,
    prefix_count: int = 1,
    smaller_than: int | None = None,
) -> AgentRequest | None:
    """按窗口组请求；放不下就压短本轮工具结果再试一次，仍放不下返回 None。

    smaller_than 是接口拒绝过的请求大小，重组时要比它小。
    """
    history = state.get("history_boundaries", [])
    request = window.request(
        messages, history, prefix_count=prefix_count, smaller_than=smaller_than
    )
    if request is not None:
        return request
    trimmed = _shrink_tool_results(state, messages, prefix_count=prefix_count)
    return window.request(
        trimmed, history, prefix_count=prefix_count, smaller_than=smaller_than
    )


class _TextRelay:
    """把模型流出的文字转给界面，并记下是否已经流出过。"""

    def __init__(self, agent: AgentDeps) -> None:
        self.agent = agent
        self.emitted = False

    def __call__(self, text: str) -> None:
        self.emitted = True
        self.agent.emit("text", {"text": text})


async def _complete(
    agent: AgentDeps,
    prompt_version: str,
    relay: _TextRelay,
    tool_choice: str | None,
    outbound: AgentRequest,
) -> ChatCompletion:
    return await request_completion(
        agent.sessions,
        agent.user_id,
        agent.run_id,
        client=agent.client,
        purpose=ModelPurpose.AGENT,
        prompt_version=prompt_version,
        messages=outbound.messages,
        json_output=False,
        budget=AgentModelBudget(agent.run_id),
        validate=_validate_completion,
        tools=TOOL_DEFINITIONS,
        tool_choice=tool_choice,
        on_text=relay,
        max_output_tokens=outbound.output_tokens,
    )


def _smaller_request(
    state: AgentState,
    messages: list[ChatCompletionMessageParam],
    window: AgentWindow,
    rejected: AgentRequest,
    *,
    prefix_count: int = 1,
) -> AgentRequest:
    rejected_size = estimate_request_tokens(
        window.outbound(rejected.messages), TOOL_DEFINITIONS
    )
    retry = _request_for(
        state,
        messages,
        window,
        prefix_count=prefix_count,
        smaller_than=rejected_size,
    )
    if retry is None:
        raise CurrentInputOverflow(
            "模型窗口不足，请拆分本轮消息或附件再发送。"
        ) from None
    return retry


async def _send_main(
    agent: AgentDeps,
    state: AgentState,
    messages: list[ChatCompletionMessageParam],
    window: AgentWindow,
    *,
    prefix_count: int = 1,
    tool_choice: str | None = None,
) -> tuple[ChatCompletion, bool]:
    """发主对话请求，返回模型输出和是否已经向界面流出过文字。

    窗口按估算的 token 数组请求，估算偏小被接口拒绝时，按被拒的大小缩小后重发一次；
    已经流出文字就不能重发，否则界面上会出现两段回答。
    """
    request = _request_for(state, messages, window, prefix_count=prefix_count)
    if request is None:
        raise CurrentInputOverflow("本轮输入超出模型窗口，请拆分消息或附件再发送。")
    relay = _TextRelay(agent)
    send = partial(_complete, agent, load_prompt("agent").label, relay, tool_choice)
    try:
        completion = await send(request)
    except ContextOverflowError:
        window.tokens.clear()
        if relay.emitted:
            raise
        request = _smaller_request(
            state, messages, window, request, prefix_count=prefix_count
        )
        completion = await send(request)
    usage = completion.usage
    window.record(request, usage.prompt_tokens if usage is not None else None)
    return completion, relay.emitted


async def _prepare_main_messages(
    agent: AgentDeps, state: AgentState
) -> tuple[
    list[ChatCompletionMessageParam],
    list[ChatCompletionMessageParam],
    int,
    str,
]:
    """拼装主调用消息：静态前缀 + 增量任务状态，避免改写已发送前缀破坏缓存。"""
    async with read_snapshot(agent.sessions) as session:
        prefix, tasks, task_json = await agent_prefix_and_task_state(
            agent, session, summary=state.get("work_summary")
        )
    history = state["messages"]
    # 兼容升级前暂停在等待确认的老检查点：老状态首条可能是系统消息。
    if history and history[0]["role"] == "system":
        history = history[1:]
    conversation = list(history)
    last_state = state.get("last_task_state", "")
    if (
        tasks is not None
        and task_json is not None
        and task_json != last_state
        and conversation
    ):
        conversation[-1] = append_task_state(conversation[-1], tasks, task_json)
        last_state = task_json
    return [*prefix, *conversation], conversation, len(prefix), last_state


async def _call_model(
    agent: AgentDeps, state: AgentState, window: AgentWindow
) -> AgentState:
    """调一次主模型；有工具调用就去选工具，没有就把回复当作本轮答复。"""
    outbound, conversation, prefix_count, last_state = await _prepare_main_messages(
        agent, state
    )
    limit_reached = bool(state.get("tool_limit_reached"))
    try:
        completion, emitted = await _send_main(
            agent,
            state,
            outbound,
            window,
            prefix_count=prefix_count,
            tool_choice="none" if limit_reached else None,
        )
    except BudgetExhaustedError:
        window.tokens.clear()
        return {"seconds_left": agent.seconds_left, **_exhausted()}
    except Exception:
        window.tokens.clear()
        raise
    output, calls = _model_message(completion, len(outbound))
    if calls and emitted:
        # 流出的是调用工具前的过渡文字，工具结果回来后模型会重新写答复。
        agent.emit("text_reset", {})
    return {
        "seconds_left": agent.seconds_left,
        "messages": [*conversation, output],
        "prefix_count": prefix_count,
        "last_task_state": last_state,
        "calls": calls,
        "message_used_as_jd": state.get("message_used_as_jd", False)
        or any(_uses_body_as_jd(call) for call in calls),
        "reply": output["content"] or "",
        "next_tool": "select_tool" if calls else "finish",
    }


_EXTERNAL_CONTEXT_TOOLS = frozenset({"parse_jd", "read_job", "search_conversations"})


def _reads_external_context(agent: AgentDeps, call: ToolCall) -> bool:
    """这次调用是否读入了用户本轮消息以外的内容（JD、岗位、其他对话）。"""
    if call["name"] in _EXTERNAL_CONTEXT_TOOLS:
        return True
    if call["name"] != "read_conversation_history":
        return False
    try:
        args = TOOLS["read_conversation_history"].parse_arguments(call["arguments"])
    except ToolError:
        return False
    return (
        isinstance(args, HistoryArgs)
        and args.conversation_id is not None
        and args.conversation_id != agent.conversation_id
    )


def _needs_memory_confirmation(state: AgentState, call: ToolCall) -> bool:
    """记忆写入是否要先出卡让用户确认，而不是直接自动记录。

    只有用户本轮发的是一段不带附件的短消息、且模型没读过外部内容时才自动记录，
    这样写进长期记忆的只会是用户自己说的话。删除记忆一律要确认。
    """
    if call["name"] not in RECORD_TOOLS:
        return False
    if call["name"] == "forget":
        return True
    return (
        not state.get("input_clean", False)
        or state.get("external_context_read", False)
        or state.get("message_used_as_jd", False)
        or any(_quote_matches(call, rule) for rule, _ in SCOPE_RULES)
    )


def _quote_matches(call: ToolCall, rule: Callable[[str], bool]) -> bool:
    """按范围规则判断这次记忆写入的原话；参数读不出来时不算命中。"""
    try:
        quote = loads(call["arguments"]).get("quote")
    except (ValueError, AttributeError):
        return False
    return isinstance(quote, str) and rule(quote)


def _select_tool(state: AgentState) -> AgentState:
    """决定队首调用怎么走：写操作、提问和要确认的记忆出卡，其余直接执行。"""
    if not state["calls"]:
        return {"next_tool": "call_model"}
    if state["tools_left"] < 1:
        return _answer_without_tools(state)
    tool = TOOLS.get(state["calls"][0]["name"])
    if tool is not None and (
        tool.category in (ToolCategory.WRITE, ToolCategory.ASK)
        or _needs_memory_confirmation(state, state["calls"][0])
    ):
        return {"next_tool": "propose_action"}
    return {"next_tool": "execute_tool"}


async def _owned_run(
    agent: AgentDeps, session: AsyncSession, *, lock: bool = False
) -> AiRun:
    """取当前运行；运行已经结束时报错，不再往里写步骤。"""
    run = await owned_agent_run(
        agent.user_id, session, agent.conversation_id, agent.run_id, lock=lock
    )
    if run is None or run.status not in ACTIVE_RUN_STATUSES:
        raise ToolError("对话运行已结束", 409)
    return run


async def _record(agent: AgentDeps, call: ToolCall, result: Payload) -> None:
    """把一次工具调用存成消息步骤，再通知界面这个工具结束。"""
    summary = summarize_tool_call(call, result)
    async with agent.sessions.begin() as session:
        run = await _owned_run(agent, session, lock=True)
        await add_message(
            session, run, MessageRole.TOOL, "tool:" + call["key"], "", steps=[summary]
        )
    agent.emit("tool_end", summarize_tool_call(call, result, live=True))


def _tool_message(call: ToolCall, result: Payload) -> Payload:
    return {
        "role": "tool",
        "tool_call_id": call["call_id"],
        "content": serialize_tool_result(result),
    }


def _tool_start(agent: AgentDeps, call: ToolCall) -> None:
    agent.emit("tool_start", {"tool": call["name"], "tool_call_id": call["call_id"]})


async def _result_for(
    agent: AgentDeps,
    call: ToolCall,
    args: ToolArgs | None = None,
    *,
    message_used_as_jd: bool = False,
) -> Payload:
    """执行工具，把可预期的失败转成给模型看的错误结果，不让整轮失败。"""
    tool = TOOLS.get(call["name"])
    if tool is None:
        return {"status": 422, "error": "未知工具"}
    try:
        context = ToolContext(agent, call, message_used_as_jd=message_used_as_jd)
        if args is not None:
            return await tool.execute(context, args)
        return await tool.invoke(context)
    except ToolError as error:
        return {"status": error.status, "error": str(error)}
    except ResumeNotFoundError:
        return {"status": 404, "error": "定制简历不存在"}
    except _TOOL_FAILURES:
        return {"status": 502, "error": "工具没有完成，请稍后重试"}


async def _generation_limit(agent: AgentDeps, name: str) -> int:
    """生成类工具本轮的次数上限；解析 JD 按附件数放宽，每个附件都能解析一次。"""
    limits = settings.agent_limits
    if name == "parse_jd":
        async with agent.sessions() as db:
            message = await agent_input(agent.user_id, db, agent.run_id)
        attachment_count = len(message.attachments_json) if message else 0
        return max(attachment_count, limits.parse_jd_without_attachments)
    return {
        "match_job": limits.match_job_calls,
        "tailor_resume": limits.tailor_resume_calls,
        "import_resume": limits.import_resume_calls,
    }[name]


async def _generate_once(
    agent: AgentDeps, state: AgentState, call: ToolCall, tool: Tool
) -> tuple[Payload, AgentState]:
    """按校验后的参数复用结果，只有不同输入才占用生成次数。"""
    try:
        args = tool.parse_arguments(call["arguments"])
    except ToolError as error:
        return {"status": error.status, "error": str(error)}, {}
    if isinstance(args, ParseJobArgs) and args.source == "message":
        async with agent.sessions() as db:
            if await count_record_actions(db, agent.user_id, agent.run_id):
                return {
                    "status": 409,
                    "error": "本轮正文已用于记忆。请单独发送 JD 或使用附件。",
                }, {}
    if isinstance(args, JobArgs) and args.job_id is None:
        # 默认岗位会随确认卡切换。缓存和执行必须使用同一个实际岗位 ID。
        async with agent.sessions() as db:
            conversation = await find_conversation(
                agent.user_id, db, agent.conversation_id
            )
        if conversation is not None:
            args = args.model_copy(update={"job_id": conversation.current_job_id})
    cache = state.get("generation_results", {})
    prior = cache.get(tool.name, {})
    key = dumps(args.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    if key in prior:
        return prior[key], {}
    if len(prior) >= await _generation_limit(agent, tool.name):
        return {"status": 422, "error": "本轮已达到该生成工具的调用上限"}, {}
    # 生成类工具也要知道本轮正文是否已经当作 JD 用过（import_resume 据此拒绝再当简历）。
    result = await _result_for(
        agent, call, args, message_used_as_jd=state.get("message_used_as_jd", False)
    )
    return result, {"generation_results": {**cache, tool.name: {**prior, key: result}}}


async def _bind_parsed_job(agent: AgentDeps, job_id: UUID) -> bool:
    """对话还没有岗位就绑上新解析的岗位。

    返回 True 表示对话已经绑了别的岗位，要出卡问用户是否切换。
    """
    async with agent.sessions.begin() as session:
        conversation = await find_conversation(
            agent.user_id, session, agent.conversation_id, lock=True
        )
        if conversation is None:
            return False
        try:
            if not await lock_agent_job(session, agent.user_id, job_id):
                return False
        except ToolError:
            return False
        if conversation.current_job_id is None:
            set_job_binding(conversation, job_id)
        return conversation.current_job_id != job_id


_JOB_CHOICE_LABELS = {
    JobChoice.NEW: "新开对话",
    JobChoice.SWITCH: "切换当前岗位",
    JobChoice.KEEP: "保持原岗位",
}


def _question_call(name: str, turn: int, question: str) -> ToolCall:
    """应用发起的提问卡（岗位选择、澄清）：只借用卡片的等待与执行流程。

    它不是模型输出的调用，所以不往对话里补一条 assistant 工具调用来配对工具结果；
    思考模式下带工具的请求要求 assistant 消息回传 reasoning_content，补出来的那条没有。
    """
    arguments = dumps({"questions": [question]}, ensure_ascii=False)
    return ToolCall(
        call_id=f"{name}-job",
        key=f"{name}:{turn}",
        name="ask_user",
        arguments=arguments,
        app_card=True,
    )


def _card_answer(card: OrdinaryQuestions | JobSelection, result: Payload) -> Payload:
    """把用户在应用发起的提问卡上的回答，作为一条用户消息交给模型。"""
    if "error" in result:
        content = f"卡片操作没有完成：{result['error']}"
    elif result.get("decision") == "rejected":
        content = "我没有在卡片上作答，这张卡已取消。"
    elif isinstance(card, JobSelection):
        choice = _JOB_CHOICE_LABELS[result["decision"]]
        content = f"关于「{card.question}」，我的选择是：{choice}"
    else:
        content = "\n".join(
            ["我在卡片上回答了你的问题："]
            + [
                f"问：{answer['question']}\n答：{answer['answer']}"
                for answer in result["answers"].values()
            ]
        )
    return {"role": "user", "content": content}


async def _run_tool(
    agent: AgentDeps, state: AgentState, call: ToolCall, tool: Tool | None
) -> tuple[Payload, AgentState]:
    """执行不用确认的工具，返回结果和要并入状态的生成缓存。"""
    if tool and tool.category == ToolCategory.GENERATE:
        return await _generate_once(agent, state, call, tool)
    result = await _result_for(
        agent, call, message_used_as_jd=state.get("message_used_as_jd", False)
    )
    return result, {}


async def _report_result(
    agent: AgentDeps, call: ToolCall, tool: Tool | None, result: Payload
) -> None:
    if (
        tool is not None
        and tool.category is ToolCategory.RECORD
        and "action_id" in result
    ):
        # 自动记录的成功步骤已和改动一起落库，这里只把结果推给界面。
        agent.emit("tool_end", summarize_tool_call(call, result))
    else:
        await _record(agent, call, result)


def _model_tool_reply(
    agent: AgentDeps, state: AgentState, call: ToolCall, result: Payload
) -> tuple[Payload, list[Payload]]:
    """给模型的工具消息，同时给其中能被引用的来源编号。"""
    sources, model_result = register_citable_sources(
        state.get("citation_sources", []),
        call["name"],
        result,
        current_conversation_id=agent.conversation_id,
    )
    tool_msg = _tool_message(call, model_result)
    if sources:
        sources = mark_delivered_refs(sources, str(tool_msg["content"]))
    return tool_msg, sources


async def _execute_tool(agent: AgentDeps, state: AgentState) -> AgentState:
    """执行队首一个不用确认的调用，把结果交还给模型。"""
    call, *remaining = state["calls"]
    _tool_start(agent, call)
    tool = TOOLS.get(call["name"])
    try:
        result, tool_update = await _run_tool(agent, state, call, tool)
    except BudgetExhaustedError:
        await _record(agent, call, {"status": "budget_exhausted"})
        return {"seconds_left": agent.seconds_left, **_exhausted()}
    await _report_result(agent, call, tool, result)
    tool_msg, sources = _model_tool_reply(agent, state, call, result)
    updates: AgentState = {
        **tool_update,
        "seconds_left": agent.seconds_left,
        "messages": [*state["messages"], tool_msg],
        "calls": remaining,
        "tools_left": state["tools_left"] - 1,
        "next_tool": "select_tool",
        "citation_sources": sources,
    }
    if result.get("status") == "budget_exhausted":
        return {**updates, **_exhausted()}
    if _reads_external_context(agent, call) and "error" not in result:
        updates["external_context_read"] = True
    # tool_update 为空表示命中缓存或出错，没有新解析出岗位，不用问是否切换。
    if call["name"] == "parse_jd" and tool_update and (job_id := result.get("job_id")):
        if await _bind_parsed_job(agent, UUID(job_id)):
            updates["switch_job_id"] = job_id
    return updates


def _route_tool(state: AgentState) -> str:
    return state["next_tool"]


def _next_call(state: AgentState) -> AgentState:
    """选下一个调用。模型的调用都处理完后，再看要不要由应用出卡（切换岗位、澄清）。

    本轮已经问过用户就不再出应用卡，一轮只打断用户一次。
    """
    if state["calls"] or state["asked"]:
        return _select_tool(state)
    if state.get("switch_job_id"):
        name, question = "switch", JOB_CHOICE_QUESTION
    elif state.get("clarification"):
        name, question = "clarify", state["clarification"]
    else:
        return _select_tool(state)
    if state["tools_left"] < 1:
        return _answer_without_tools(state)
    call = _question_call(name, len(state["messages"]), question)
    return {"calls": [call], "next_tool": "propose_action"}


async def _ask_arguments(agent: AgentDeps, state: AgentState) -> Payload:
    """提问卡的内容：同一次模型输出里的提问去重后合并成一张卡。"""
    if job_id := state.get("switch_job_id"):
        return JobSelection(job_id=UUID(job_id)).model_dump(mode="json")
    questions = []
    for call in state["calls"][: state["tools_left"]]:
        result = await _result_for(agent, call)
        questions.extend(result.get("questions", []))
    if not questions:
        return {"error": "提问参数无效", "status": 422}
    unique = list(dict.fromkeys(questions))[:MAX_QUESTIONS_PER_CARD]
    return number_questions(unique).model_dump(mode="json")


async def _card_arguments(
    agent: AgentDeps, state: AgentState, call: ToolCall
) -> Payload:
    """算出卡上给用户看的内容；参数不合法时返回带 error 的结果，不出卡。

    写操作在这一步只准备好要写的内容，用户确认后才在 apply_action 节点写入。
    """
    try:
        if call["name"] == "ask_user":
            if state["asked"]:
                return {"error": "本轮已经询问过用户"}
            return await _ask_arguments(agent, state)
        if call["name"] in RECORD_TOOLS:
            parsed_args = TOOLS[call["name"]].parse_arguments(call["arguments"])
            return await prepare_memory(ToolContext(agent, call), parsed_args)
        return await _result_for(
            agent, call, message_used_as_jd=state.get("message_used_as_jd", False)
        )
    except ToolError as error:
        return {"status": error.status, "error": str(error)}


async def _skip_card(
    agent: AgentDeps, state: AgentState, call: ToolCall, args: Payload
) -> AgentState:
    """不出卡，把出错或「已存在」的结果直接交给模型，接着处理下一个调用。"""
    await _record(agent, call, args)
    return {
        "seconds_left": agent.seconds_left,
        "next_tool": "select_tool",
        # 改简历时说不清改哪条会带 clarify，等模型的调用处理完再由应用出澄清卡。
        "clarification": state.get("clarification") or args.get("clarify"),
        "calls": state["calls"][1:],
        "tools_left": state["tools_left"] - 1,
        "messages": [*state["messages"], _tool_message(call, args)],
    }


async def _propose(agent: AgentDeps, state: AgentState) -> AgentState:
    """为要确认的写操作或提问出卡，然后去等用户决定。"""
    call = state["calls"][0]
    async with agent.sessions() as session:
        saved = await find_tool_action(
            session, agent.user_id, agent.run_id, call["key"]
        )
    if saved is not None:
        # 上次进程出卡后就退出了，恢复时重跑这个节点，沿用已经保存的卡。
        return _wait_for_card(agent, saved)
    _tool_start(agent, call)
    try:
        args = await _card_arguments(agent, state, call)
    except BudgetExhaustedError:
        await _record(agent, call, {"status": "budget_exhausted"})
        return {"seconds_left": agent.seconds_left, **_exhausted()}
    if "error" in args or args.get("status") == "exists":
        return await _skip_card(agent, state, call, args)
    async with agent.sessions.begin() as session:
        run = await _owned_run(agent, session, lock=True)
        action = await propose_action(session, run, call["name"], call["key"], args)
    return _wait_for_card(agent, action)


def _wait_for_card(agent: AgentDeps, action: AgentAction) -> AgentState:
    return {
        "seconds_left": agent.seconds_left,
        "next_tool": "await_confirmation",
        "action_id": str(action.action_id),
    }


def _await_confirmation(state: AgentState) -> AgentState:
    # 恢复时这个节点会从头重跑，决定和参数都由下一节点从数据库读取。
    interrupt({"action_id": state["action_id"]})
    return {}


async def _accept_answer(
    session: AsyncSession,
    action: AgentAction,
    conversation: Conversation,
    card: OrdinaryQuestions | JobSelection,
) -> Payload:
    """落实用户在提问卡上的回答。

    普通问题整理成答案；岗位选择卡按选项保持、切换当前岗位或新开一个对话，
    切换时记下撤销需要的信息。
    """
    if isinstance(card, OrdinaryQuestions):
        return question_results(card, action.decision_json)
    choice = action.decision_json.get("job_choice")
    if choice not in card.choices:
        return {"error": "请重新选择岗位操作", "status": 422}
    job_id = card.job_id
    if choice == JobChoice.KEEP:
        return {"decision": choice, "job_id": str(job_id)}
    try:
        if not await lock_agent_job(session, action.user_id, job_id):
            return {"error": "新岗位已删除", "status": 404}
    except ToolError as error:
        return {"error": str(error), "status": error.status}
    if choice == JobChoice.SWITCH:
        action.undo_json = bind_job(conversation, job_id).model_dump(mode="json")
    else:
        conversation = Conversation(
            user_id=action.user_id, title="新岗位对话", current_job_id=job_id
        )
        session.add(conversation)
        await session.flush()
    return {
        "decision": choice,
        "job_id": str(job_id),
        "conversation_id": str(conversation.conversation_id),
    }


async def _lock_decided_action(
    agent: AgentDeps, session: AsyncSession, state: AgentState, call: ToolCall
) -> tuple[Conversation, AgentAction]:
    """锁住账号、对话、运行和卡，并确认用户已经对卡做了决定。"""
    if not await lock_active_account(
        session, agent.user_id, exclusive=call["name"] in RECORD_TOOLS
    ):
        raise ToolError("账号当前无法执行对话操作", 403)
    conversation = await find_conversation(
        agent.user_id, session, agent.conversation_id, lock=True
    )
    if conversation is None:
        raise ToolError("对话不存在", 404)
    await _owned_run(agent, session, lock=True)
    action = await find_action(
        agent.user_id,
        session,
        UUID(state["action_id"]),
        conversation_id=agent.conversation_id,
        lock=True,
    )
    if action is None or action.status == ActionStatus.PENDING:
        raise ToolError("确认卡尚未决定", 409)
    return conversation, action


async def _decided_result(
    session: AsyncSession,
    action: AgentAction,
    conversation: Conversation,
    card: OrdinaryQuestions | JobSelection | None,
) -> Payload:
    """按用户的决定得出卡的结果。

    卡上已有结果说明上次进程执行过（恢复时这个节点会重跑），直接沿用，
    保证一张卡只执行一次。card 为 None 表示这是写操作的确认卡。
    """
    if action.result_json is not None:
        return action.result_json
    if action.status == ActionStatus.REJECTED:
        result: Payload = {"decision": "rejected"}
        action.result_json = result
        return result
    if card is not None:
        result = await _accept_answer(session, action, conversation, card)
        action.result_json = result
        action.status = (
            ActionStatus.FAILED if "error" in result else ActionStatus.EXECUTED
        )
        return result
    return await apply_write(session, action)


async def _answer_calls(
    agent: AgentDeps,
    calls: list[ToolCall],
    card: OrdinaryQuestions | JobSelection | None,
    result: Payload,
) -> list[Payload]:
    """把卡的结果记成步骤，并给每个调用一条交给模型的回复。"""
    replies = []
    for item in calls:
        item_result = (
            _question_tool_result(item, result) if card is not None else result
        )
        await _record(agent, item, item_result)
        # 应用发起的提问卡没有配对的工具调用，用户的回答改用用户消息交给模型。
        replies.append(
            _card_answer(card, item_result)
            if item.get("app_card")
            else _tool_message(item, item_result)
        )
    return replies


async def _apply(agent: AgentDeps, state: AgentState) -> AgentState:
    """用户对卡做了决定后执行它，再把结果交还给模型。

    同一次模型输出里的几个提问合并在同一张卡上，这里一起回复。
    """
    call = state["calls"][0]
    ask = call["name"] == "ask_user"
    calls = state["calls"][: state["tools_left"]] if ask else [call]
    async with agent.sessions.begin() as session:
        conversation, action = await _lock_decided_action(agent, session, state, call)
        card = load_question_card(action.args_json) if ask else None
        result = await _decided_result(session, action, conversation, card)
        if not ask and action.status == ActionStatus.EXECUTED:
            # 和拒绝时的 decision 对称：结果只有对象 ID 时，模型看不出已经执行，
            # 会把做完的事说成「等你确认」。
            result = {**result, "decision": "confirmed"}
    if deleted := result.get("_deleted_runs"):
        # 删除岗位提交之后，停掉这个进程里还在为它的改写运行干活的任务。
        agent.cancel_runs(UUID(run_id) for run_id in deleted)
    replies = await _answer_calls(agent, calls, card, result)
    return {
        "messages": [*state["messages"], *replies],
        "calls": state["calls"][len(calls) :],
        "tools_left": state["tools_left"] - len(calls),
        "asked": state["asked"] or ask,
        "switch_job_id": None if ask else state.get("switch_job_id"),
        "action_id": "",
        "seconds_left": agent.seconds_left,
    }


def _question_tool_result(call: ToolCall, result: Payload) -> Payload:
    """合并到同一张卡的提问各自再核一次参数，不合法的调用拿到错误而不是答案。"""
    try:
        TOOLS["ask_user"].parse_arguments(call["arguments"])
    except ToolError as error:
        return {"status": error.status, "error": str(error)}
    return result


def build_agent_graph(
    agent: AgentDeps, saver: BaseCheckpointSaver
) -> CompiledStateGraph:
    """同一对话线程内以新运行的状态覆盖上一轮，恢复时只沿已有检查点继续。"""

    async def context(_state: AgentState) -> AgentState:
        return await build_context(agent)

    window = AgentWindow(InputTokenHistory(), TOOL_DEFINITIONS)

    async def model(state: AgentState) -> AgentState:
        return await _call_model(agent, state, window)

    async def execute(state: AgentState) -> AgentState:
        return await _execute_tool(agent, state)

    async def propose(state: AgentState) -> AgentState:
        return await _propose(agent, state)

    async def apply(state: AgentState) -> AgentState:
        return await _apply(agent, state)

    graph = StateGraph(AgentState)
    graph.add_node("build_context", context)
    graph.add_node("call_model", model)
    graph.add_node("select_tool", _next_call)
    graph.add_node("execute_tool", execute)
    graph.add_node("propose_action", propose)
    graph.add_node("await_confirmation", _await_confirmation)
    graph.add_node("apply_action", apply)
    graph.add_edge(START, "build_context")
    graph.add_edge("build_context", "call_model")
    graph.add_conditional_edges("call_model", _route_tool, ["select_tool", "finish"])
    graph.add_conditional_edges(
        "select_tool",
        _route_tool,
        ["call_model", "execute_tool", "propose_action", "finish"],
    )
    graph.add_conditional_edges("execute_tool", _route_tool, ["select_tool", "finish"])
    graph.add_conditional_edges(
        "propose_action", _route_tool, ["select_tool", "await_confirmation", "finish"]
    )
    graph.add_edge("await_confirmation", "apply_action")
    graph.add_edge("apply_action", "select_tool")
    graph.add_node("finish", lambda _state: {})
    graph.add_edge("finish", END)
    return graph.compile(checkpointer=saver)
