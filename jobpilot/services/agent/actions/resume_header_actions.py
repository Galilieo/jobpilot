"""Agent 改定制简历页头的某一行：出卡前核对原话与行号，确认后存为新版本。

页头是姓名、联系方式、到岗时间这类用户自己的信息，不引用事实，所以不做依据检查；
用户确认卡片才算授权。经历条目的修改走 edit_resume_item，不在这里处理。
"""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.conversations import agent_input
from jobpilot.db.models import AgentAction, Message
from jobpilot.services.agent.arguments import ShortText
from jobpilot.services.agent.types import Payload, ToolArgs, ToolContext, ToolError
from jobpilot.services.tailoring.resume_versions import (
    ResumeNotFoundError,
    load_resume,
    save_checked_version,
)

HEADER_LINE_MAX_CHARS = 200

HeaderLine = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=HEADER_LINE_MAX_CHARS
    ),
]


class EditHeaderArgs(ToolArgs):
    run_id: UUID
    line: int = Field(
        ge=0, description="read_resume 返回的 content.header 下标，0 是姓名"
    )
    text: HeaderLine
    quote: ShortText = Field(description="本轮用户正文里提出这项修改的原话，逐字引用")


class PreparedHeader(BaseModel):
    run_id: UUID
    line: int
    text: str
    previous_text: str
    base_version_id: UUID


def requested_this_turn(message: Message | None, quote: str) -> bool:
    # 原话只认本轮正文；附件里的文字可能是 JD 或别人写的，不能当用户的要求。
    if message is None or quote not in message.content:
        return False
    return not any(quote in item["text"] for item in message.attachments_json)


async def prepare_header(context: ToolContext, args: EditHeaderArgs) -> Payload:
    agent = context.agent
    async with agent.sessions() as session:
        try:
            loaded = await load_resume(
                session, agent.user_id, args.run_id, include_history=False
            )
        except ResumeNotFoundError:
            raise ToolError("定制简历不存在", 404) from None
        message = await agent_input(agent.user_id, session, agent.run_id)
    header = loaded.content.header
    if args.line >= len(header):
        raise ToolError(f"页头只有 {len(header)} 行，没有第 {args.line} 行", 404)
    if context.message_used_as_jd or not requested_this_turn(message, args.quote):
        raise ToolError("页头修改须引用本轮你提出修改的原话", 422)
    return PreparedHeader(
        run_id=args.run_id,
        line=args.line,
        text=args.text,
        previous_text=header[args.line],
        base_version_id=loaded.version.resume_version_id,
    ).model_dump(mode="json")


async def apply_header(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, UUID, UUID]:
    """返回工具结果、修改前与修改后的版本 ID；版本冲突由 save_checked_version 抛出。"""
    card = PreparedHeader.model_validate(action.args_json)
    loaded = await load_resume(
        session, action.user_id, card.run_id, include_history=False
    )
    content = loaded.content
    content.header[card.line] = card.text
    saved = await save_checked_version(
        session,
        action.user_id,
        card.run_id,
        base_version_id=card.base_version_id,
        content=content,
    )
    applied = saved.version.resume_version_id
    result = {"run_id": str(card.run_id), "version_id": str(applied), "line": card.line}
    return result, card.base_version_id, applied
