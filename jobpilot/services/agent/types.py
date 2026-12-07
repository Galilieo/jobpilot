"""Agent 节点之间可持久化的数据与一次后台执行的依赖。"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from typing import Annotated, Any, NotRequired
from uuid import UUID

from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typing_extensions import TypedDict

from jobpilot.services.llm.llm_gateway import AgentModelBudget

Payload = dict[str, Any]
SendEvent = Callable[[str, Payload], None]
# 停掉一组业务运行在进程内的任务（删除岗位后用）。
CancelRuns = Callable[[Iterable[UUID]], None]
# 一张提问卡最多的问题数：模型的提问参数、合并后的卡和用户的回答都按这个数限制。
MAX_QUESTIONS_PER_CARD = 10


class ToolCategory(StrEnum):
    READ = "read"
    GENERATE = "generate"
    WRITE = "write"
    RECORD = "record"
    ASK = "ask"


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Decision(StrEnum):
    CONFIRM = "confirm"
    REJECT = "reject"


class JobChoice(StrEnum):
    NEW = "new"
    SWITCH = "switch"
    KEEP = "keep"


AnswerText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
]


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    decision: Decision
    answers: dict[str, AnswerText] | None = Field(
        default=None, max_length=MAX_QUESTIONS_PER_CARD
    )
    job_choice: JobChoice | None = None
    # 发布事实库的卡片：勾选生效的条目。事实和教育用 ID，求职条件用字段名。
    item_ids: list[str] | None = Field(default=None, max_length=200)


class ToolCall(TypedDict):
    call_id: str
    name: str
    arguments: str
    key: str
    # 应用自己发起的提问卡（岗位选择、澄清）：走卡片的流程，但不是模型输出的调用。
    app_card: NotRequired[bool]


class HistoryBoundary(TypedDict):
    count: int
    first_seq: int
    last_seq: int


class AgentState(TypedDict, total=False):
    prefix_count: int
    last_task_state: str
    history_boundaries: list[HistoryBoundary]
    work_summary: Payload | None
    run_id: str
    messages: list[ChatCompletionMessageParam]
    calls: list[ToolCall]
    tools_left: int
    seconds_left: float
    next_tool: str
    action_id: str
    reply: str
    budget_exhausted: bool
    # 工具次数用完后已让模型不调工具再答一次；运行仍记为额度用完。
    tool_limit_reached: bool
    asked: bool
    citation_sources: list[Payload]
    message_used_as_jd: bool
    input_clean: bool
    external_context_read: bool
    clarification: str | None
    switch_job_id: str | None
    generation_results: dict[str, dict[str, Payload]]


def _keep_running(_run_ids: Iterable[UUID]) -> None:
    """没有接到任务启动器时（例如启动时恢复的运行），进程里本来也没有在跑的任务。"""


@dataclass(frozen=True)
class AgentDeps:
    sessions: async_sessionmaker[AsyncSession]
    client: AsyncOpenAI
    user_id: UUID
    conversation_id: UUID
    run_id: UUID
    emit: SendEvent
    started: float
    seconds: float
    # 删除岗位后，停掉这个进程里还在为它的改写运行干活的任务；与页面删除岗位的收尾相同。
    cancel_runs: Callable[[Iterable[UUID]], None] = _keep_running

    @property
    def seconds_left(self) -> float:
        return max(0.0, self.seconds - (monotonic() - self.started))


@dataclass(frozen=True)
class ToolContext:
    agent: AgentDeps
    call: ToolCall
    message_used_as_jd: bool = False

    @property
    def budget(self) -> AgentModelBudget:
        return AgentModelBudget(self.agent.run_id)


class ToolError(ValueError):
    """可回给模型或前端的业务错误，只包含固定业务提示。"""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status
