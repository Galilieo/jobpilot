"""把只针对单个岗位的表态追加到岗位备注：出卡确认、执行与撤销。

长期偏好走记忆工具；这里只处理某一个岗位自己的备注，不改岗位解析结果。
"""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, StringConstraints
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.conversations import find_conversation
from jobpilot.db.jobs import get_user_job
from jobpilot.db.models import AgentAction, UserJob
from jobpilot.services.agent.types import Payload, ToolArgs, ToolContext, ToolError
from jobpilot.services.jobs.jobs import JOB_NOTE_MAX_CHARS, effective_parsed_job

JOB_NOTE_ENTRY_MAX_CHARS = 200


class AddJobNoteArgs(ToolArgs):
    # 省略时用当前岗位。
    job_id: UUID | SkipJsonSchema[None] = None
    text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=JOB_NOTE_ENTRY_MAX_CHARS
        ),
    ]


class JobNoteCard(BaseModel):
    job_id: UUID
    text: str
    title: str | None
    company: str | None


class JobNoteUndo(BaseModel):
    job_id: UUID
    previous_note: str | None
    applied_note: str


def _appended(note: str | None, text: str) -> str:
    combined = f"{note}\n{text}" if note else text
    if len(combined) > JOB_NOTE_MAX_CHARS:
        raise ToolError("岗位备注已接近字数上限，请先到岗位详情精简备注", 422)
    return combined


async def prepare_job_note(context: ToolContext, args: AddJobNoteArgs) -> Payload:
    agent = context.agent
    async with agent.sessions() as session:
        job_id = args.job_id
        if job_id is None:
            conversation = await find_conversation(
                agent.user_id, session, agent.conversation_id
            )
            job_id = conversation.current_job_id if conversation else None
        if job_id is None:
            raise ToolError("请先选定要备注的岗位")
        row = await get_user_job(session, agent.user_id, job_id)
    if row is None:
        raise ToolError("岗位不存在", 404)
    _appended(row[1].note, args.text)
    fields = effective_parsed_job(*row).basic_fields
    return JobNoteCard(
        job_id=job_id, text=args.text, title=fields.title, company=fields.company
    ).model_dump(mode="json")


async def _locked_job(session: AsyncSession, user_id: UUID, job_id: UUID) -> UserJob:
    row = await get_user_job(session, user_id, job_id, for_update=True)
    if row is None:
        raise ToolError("岗位不存在", 404)
    return row[1]


async def apply_job_note(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload]:
    card = JobNoteCard.model_validate(action.args_json)
    job = await _locked_job(session, action.user_id, card.job_id)
    previous = job.note
    job.note = _appended(previous, card.text)
    undo = JobNoteUndo(
        job_id=card.job_id, previous_note=previous, applied_note=job.note
    )
    result = {"job_id": str(card.job_id), "text": card.text}
    return result, undo.model_dump(mode="json")


async def undo_job_note(
    session: AsyncSession, action: AgentAction, undo: Payload
) -> Payload:
    saved = JobNoteUndo.model_validate(undo)
    job = await _locked_job(session, action.user_id, saved.job_id)
    # 备注之后在岗位页手改过，就不覆盖用户的新内容。
    if job.note != saved.applied_note:
        raise ToolError("岗位备注已在别处修改，无法撤销", 409)
    job.note = saved.previous_note
    return {"job_id": str(saved.job_id)}
