"""任务 AB 运行记录的采集与读取：上游流量、每轮的卡片与自动记录、记忆与写作偏好快照。

agent_run 负责写，三个计分脚本负责读，两边共用这里的数据形状。
判定一律读数据库里的动作和状态，不看模型在回复里说了什么。
"""

import json
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
from evals.runners.w_budget import call_cost
from jobpilot.db import applications as records
from jobpilot.db.jobs import list_user_jobs
from jobpilot.db.memories import find_writing_preference
from jobpilot.db.models import (
    ActionStatus,
    AgentAction,
    Memory,
    Message,
    MessageRole,
    ModelCall,
)
from jobpilot.services.facts import drafts
from jobpilot.services.agent.context.citations import (
    resolve_citation_locators,
    stored_citations_of,
)
from jobpilot.services.agent.tools import TOOLS
from jobpilot.services.agent.types import ToolCategory
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

Payload = dict[str, Any]
RECORD_TOOLS = frozenset(
    name for name, tool in TOOLS.items() if tool.category == ToolCategory.RECORD
)
WRITE_TOOLS = (
    frozenset(
        name for name, tool in TOOLS.items() if tool.category == ToolCategory.WRITE
    )
    | RECORD_TOOLS
)
_Event = tuple[str, Payload]


def parse_sse(text: str) -> list[_Event]:
    """拆应用发给前端的 SSE：空行分块，每块一行事件名、一行数据。

    以冒号开头的 keep-alive 注释不是事件，跳过。
    """
    events: list[_Event] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        name, data = "message", None
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        if data is not None:
            events.append((name, json.loads(data)))
    return events


@dataclass
class ModelCallRecord:
    """一次发往上游的请求和它的完整响应，供计分回看模型实际提出过什么。"""

    stream: bool
    request: Payload
    chunks: list[bytes] = field(default_factory=list)

    def body(self) -> bytes:
        return b"".join(self.chunks)

    def data_lines(self) -> list[Payload]:
        """流式响应里每个 data 行的 JSON（不含 [DONE]）；非流式响应就是整个正文。

        先把数据块拼回完整正文再切行：真实网络会在任意位置切块，一行 JSON 可能跨两块。
        """
        if not self.stream:
            return [json.loads(self.body())] if self.chunks else []
        lines = (
            line[5:].strip()
            for line in self.body().split(b"\n")
            if line.startswith(b"data:")
        )
        return [json.loads(line) for line in lines if line != b"[DONE]"]


class _Tee(httpx.AsyncByteStream):
    """响应照常流入 SDK，同时留一份副本给记录。"""

    def __init__(self, stream: httpx.AsyncByteStream, record: ModelCallRecord) -> None:
        self.stream = stream
        self.record = record

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in self.stream:
            self.record.chunks.append(chunk)
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


class Recorder:
    """挂在模型客户端上的 httpx 事件钩子，记下每一次上游请求和响应。"""

    def __init__(self) -> None:
        self.calls: list[ModelCallRecord] = []

    async def request(self, request: httpx.Request) -> None:
        record = ModelCallRecord(
            stream=bool(json.loads(request.content).get("stream")),
            request=json.loads(request.content),
        )
        request.extensions["ab_recorder"] = record
        self.calls.append(record)

    async def response(self, response: httpx.Response) -> None:
        record = response.request.extensions.get("ab_recorder")
        if not response.is_success or record is None:
            return
        if response.is_stream_consumed:
            # 构造时就带了正文的响应（假上游）已经读完，直接留副本；真实上游是活的流。
            record.chunks.append(response.content)
        else:
            response.stream = _Tee(response.stream, record)


def _thinking_of(request: Payload) -> str | None:
    thinking = request.get("thinking")
    return thinking.get("type") if isinstance(thinking, dict) else None


def summarize_call(record: ModelCallRecord, *, keep_request: bool) -> Payload:
    """一次模型调用的摘要：模型提出了哪些工具调用、回了什么字、用了多少 token。

    只有 Agent 自己的流式请求保留完整请求体（计分要看送给模型的历史和记忆快照），
    解析、匹配、改写这些子调用只留用量。
    """
    body = record.request
    summary: Payload = {
        "model": body.get("model"),
        "stream": record.stream,
        "thinking": _thinking_of(body),
        "tool_choice": body.get("tool_choice"),
        "max_tokens": body.get("max_tokens"),
        "message_roles": [item.get("role") for item in body.get("messages", [])],
    }
    if keep_request:
        summary["request"] = body
    text, reasoning, finish, usage = "", "", None, None
    calls: dict[int, Payload] = {}
    for payload in record.data_lines():
        usage = payload.get("usage") or usage
        if not record.stream:
            continue
        for choice in payload.get("choices", []):
            finish = choice.get("finish_reason") or finish
            delta = choice.get("delta") or {}
            text += delta.get("content") or ""
            reasoning += delta.get("reasoning_content") or ""
            for item in delta.get("tool_calls") or []:
                slot = calls.setdefault(
                    item.get("index", 0), {"name": "", "arguments": ""}
                )
                function = item.get("function") or {}
                slot["name"] += function.get("name") or ""
                slot["arguments"] += function.get("arguments") or ""
    summary.update(
        text=text,
        reasoning_chars=len(reasoning),
        finish_reason=finish,
        usage=usage,
        tool_calls=[
            {"name": slot["name"], "arguments": _arguments(slot["arguments"])}
            for _, slot in sorted(calls.items())
        ],
    )
    return summary


def _arguments(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def proposed_tools(model_calls: list[Payload]) -> list[Payload]:
    """模型在这一轮提出的全部工具调用，按提出顺序，不去重。"""
    return [
        {"name": call["name"], "arguments": call["arguments"]}
        for step in model_calls
        for call in step["tool_calls"]
    ]


def action_view(action: AgentAction) -> Payload:
    """一条动作的记录：自动记录不经用户决定直接生效，所以必须可撤销；其余都是卡片。"""
    automatic = (
        action.decision_json is None
        and action.status in (ActionStatus.EXECUTED, ActionStatus.UNDONE)
        and action.tool in RECORD_TOOLS
    )
    return {
        "action_id": str(action.action_id),
        "tool": action.tool,
        "args": action.args_json,
        "status": action.status,
        "result": action.result_json,
        "automatic": automatic,
        "undoable": action.undo_json is not None if automatic else None,
    }


def _split_actions(actions: list[AgentAction]) -> tuple[list[Payload], list[Payload]]:
    """卡片是用户看过、决定过的动作；自动记录不经决定直接生效，但必须可撤销。"""
    views = [action_view(action) for action in actions]
    return (
        [view for view in views if not view["automatic"]],
        [view for view in views if view["automatic"]],
    )


async def run_state(session: AsyncSession, run_id: UUID, user_id: UUID) -> Payload:
    """从数据库读一轮运行实际发生了什么：执行的步骤、卡片、自动记录、最终回复和引用。"""
    messages = (
        await session.scalars(
            select(Message).where(Message.run_id == run_id).order_by(Message.seq)
        )
    ).all()
    actions = (
        await session.scalars(
            select(AgentAction)
            .where(AgentAction.run_id == run_id)
            .order_by(AgentAction.decided_at, AgentAction.action_id)
        )
    ).all()
    executed: list[Payload] = []
    reply: str | None = None
    reply_key = None
    citations: list[Payload] = []
    for message in messages:
        if message.role == MessageRole.TOOL:
            executed.extend(step for step in message.steps_json if "tool" in step)
        elif message.role == MessageRole.ASSISTANT:
            reply, reply_key = message.content, message.event_key
            locators = stored_citations_of(message.steps_json)
            if locators:
                citations = await resolve_citation_locators(session, user_id, locators)
    cards, records = _split_actions(list(actions))
    return {
        "tools_executed": executed,
        "cards": cards,
        "auto_records": records,
        "reply": reply,
        "reply_key": reply_key,
        "citations": citations,
    }


async def memory_snapshot(session: AsyncSession, user_id: UUID) -> Payload:
    """一段对话结束时的记忆（含已删除的，供判断有没有写回）和写作偏好。"""
    rows = (
        await session.scalars(
            select(Memory)
            .where(Memory.user_id == user_id)
            .order_by(Memory.created_at, Memory.memory_id)
        )
    ).all()
    preference = await find_writing_preference(session, user_id)
    return {
        "memories": [
            {
                "memory_id": str(row.memory_id),
                "category": row.category,
                "content": row.content,
                "active": row.deleted_at is None,
                "source": row.source,
                "revision": row.revision,
            }
            for row in rows
        ],
        "writing_preference": {
            field: getattr(preference, field)
            for field in ("tone", "bullet_length", "tech_terms", "revision")
        }
        if preference is not None
        else None,
    }


async def fact_state(session: AsyncSession, user_id: UUID) -> Payload:
    """一段对话结束时的事实库：已发布版本的概况和草稿里的条目、求职条件。"""
    latest = await drafts.latest_fact_set(session, user_id)
    draft = await drafts.read_draft(session, user_id)
    items = drafts.items_of(draft)
    return {
        "published_version": latest.version if latest else None,
        "published_facts": len(await drafts.facts_in(session, user_id, latest.fact_set_id))
        if latest
        else 0,
        "draft_items": len(items),
        "draft_pending": sum(
            item.status is drafts.ItemStatus.PENDING for item in items
        ),
        "draft_criteria": [_criterion(item) for item in drafts.draft_criteria_of(draft)],
        "published_criteria": [
            _criterion(row)
            for row in await drafts.criteria_in(session, user_id, latest.fact_set_id)
        ]
        if latest
        else [],
    }


def _criterion(row: Any) -> Payload:
    return {
        # 已发布的行上字段是字符串，草稿里是枚举。
        "field": str(row.field),
        "int_value": row.int_value,
        "text_value": row.text_value,
        "list_value": row.list_value,
    }


async def application_state(session: AsyncSession, user_id: UUID) -> list[Payload]:
    """一段对话结束时的投递记录：阶段、日期、渠道。"""
    return [
        {
            "application_id": str(row.application_id),
            "job_id": str(row.user_job_id) if row.user_job_id else None,
            "stage": row.stage,
            "applied_at": row.applied_at.isoformat(),
            "channel": row.channel,
        }
        for row, _ in await records.list_applications(user_id, session, None)
    ]


async def job_count(session: AsyncSession, user_id: UUID) -> int:
    return len(await list_user_jobs(session, user_id))


async def user_actions(session: AsyncSession, user_id: UUID) -> list[AgentAction]:
    return list(
        await session.scalars(
            select(AgentAction)
            .where(AgentAction.user_id == user_id)
            .order_by(AgentAction.decided_at, AgentAction.action_id)
        )
    )


async def usage_of(session: AsyncSession, user_id: UUID) -> Payload:
    """按账号汇总实际计费用量（model_call 表），缓存命中与未命中分开计价。

    用量未知的调用拿不到 token 数，单独列出次数和预留 token，不折成金额。
    """
    rows = list(
        await session.scalars(
            select(ModelCall)
            .where(ModelCall.user_id == user_id)
            .order_by(ModelCall.created_at, ModelCall.call_id)
        )
    )
    known = [row for row in rows if row.prompt_tokens is not None]
    purposes: Counter[str] = Counter(row.purpose for row in rows)
    return {
        "calls": len(rows),
        "calls_by_purpose": dict(sorted(purposes.items())),
        "unknown_calls": len(rows) - len(known),
        "unknown_reserved_tokens": sum(
            row.reserved_tokens or 0 for row in rows if row.prompt_tokens is None
        ),
        "prompt_tokens": sum(row.prompt_tokens or 0 for row in known),
        "cache_hit_tokens": sum(row.prompt_cache_hit_tokens or 0 for row in known),
        "completion_tokens": sum(row.completion_tokens or 0 for row in known),
        "cost_micro_yuan": sum(
            call_cost(
                row.model,
                row.prompt_tokens or 0,
                row.prompt_cache_hit_tokens or 0,
                row.completion_tokens or 0,
            )
            for row in known
        ),
    }
