"""Agent 与投递记录的交互：记录（确认卡）、读取、修改（前后对照、可撤销）、删除。

和投递页共用 services/applications.py 的同一批函数，页面有的校验（日期不能晚于今天、
修订号）这里绕不过。记录投递的卡片绑定具体的简历版本；修改和删除要先 read_applications
拿到记录 ID 和修订号。
"""

from datetime import date, datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db import applications as records
from jobpilot.db.application_schema import ApplicationStage
from jobpilot.db.conversations import find_conversation
from jobpilot.db.jobs import list_user_jobs
from jobpilot.db.models import (
    ActionStatus,
    AgentAction,
    Application,
    ApplicationStageEvent,
)
from jobpilot.services.agent.actions.job_edit_actions import FieldChange
from jobpilot.services.agent.arguments import JobArgs
from jobpilot.services.agent.types import Payload, ToolArgs, ToolContext, ToolError
from jobpilot.services.applications.applications import (
    ApplicationChanges,
    ApplicationError,
    ApplicationInput,
    Channel,
    application_source,
    applications_for_job,
    delete_application,
    record_application,
    require_application,
    require_not_future,
    update_application,
)
from jobpilot.services.jobs.jobs import effective_parsed_job


class RecordApplicationArgs(ToolArgs):
    # 省略字段即可采用默认值，工具定义不重复发布 null 分支。
    job_id: UUID | SkipJsonSchema[None] = None
    resume_version_id: UUID | SkipJsonSchema[None] = None
    applied_at: date | SkipJsonSchema[None] = None
    channel: Channel | SkipJsonSchema[None] = None


class ApplicationCard(ApplicationInput):
    applied_at: date
    title: str | None
    company: str | None
    resume_version: int
    resume_generated_at: datetime | None = None

    def submission(self) -> ApplicationInput:
        return ApplicationInput(
            job_id=self.job_id,
            resume_version_id=self.resume_version_id,
            applied_at=self.applied_at,
            channel=self.channel,
        )


class ApplicationUndo(BaseModel):
    application_id: UUID
    applied_revision: int


async def prepare_application(
    context: ToolContext, args: RecordApplicationArgs
) -> Payload:
    agent = context.agent
    async with agent.sessions() as session:
        conversation = await find_conversation(
            agent.user_id, session, agent.conversation_id
        )
        job_id = args.job_id or (conversation.current_job_id if conversation else None)
        if job_id is None:
            raise ToolError("请先选定已投递的岗位")
        try:
            require_not_future(args.applied_at, "投递日期")
            source = await application_source(
                agent.user_id, session, job_id, args.resume_version_id
            )
        except ApplicationError as error:
            raise ToolError(str(error), error.status) from None
    return ApplicationCard(
        job_id=job_id,
        resume_version_id=source.version.resume_version_id,
        applied_at=args.applied_at or date.today(),
        channel=args.channel,
        title=source.job.title,
        company=source.job.company,
        resume_version=source.version.version,
        resume_generated_at=source.resume_generated_at,
    ).model_dump(mode="json")


async def confirm_application(session: AsyncSession, action: AgentAction) -> Payload:
    """决定和投递在同一事务保存，恢复对话时可重放原结果。"""
    card = ApplicationCard.model_validate(action.args_json)
    try:
        row = await record_application(
            action.user_id, session, card.submission(), action_id=action.action_id
        )
    except ApplicationError as error:
        raise ToolError(str(error), error.status) from None
    undo = ApplicationUndo(
        application_id=row.application_id, applied_revision=row.revision
    )
    result = {"application_id": str(row.application_id), "job_id": str(card.job_id)}
    action.status = ActionStatus.EXECUTED
    action.result_json = result
    action.undo_json = undo.model_dump(mode="json")
    return result


async def undo_application(
    session: AsyncSession, action: AgentAction, undo: Payload
) -> Payload:
    previous = ApplicationUndo.model_validate(undo)
    try:
        await delete_application(
            action.user_id, session, previous.application_id, previous.applied_revision
        )
    except ApplicationError as error:
        if error.status == 403:
            raise ToolError(str(error), 403) from None
        raise ToolError("投递记录已变更，请到岗位详情处理", 409) from None
    return {"application_id": str(previous.application_id), "deleted": True}


# ---------- 读取、修改与删除 ----------

_MAX_ROWS = 30


class ReadApplicationsArgs(JobArgs):
    # 省略时列出本人的全部投递记录。
    pass


class UpdateApplicationArgs(ToolArgs):
    application_id: UUID = Field(description="投递记录的 ID，取自 read_applications")
    stage: ApplicationStage | SkipJsonSchema[None] = Field(
        default=None, description="新的阶段"
    )
    occurred_at: date | SkipJsonSchema[None] = Field(
        default=None, description="阶段发生的日期，不填按今天算；不能晚于今天"
    )
    channel: Channel | SkipJsonSchema[None] = None
    applied_at: date | SkipJsonSchema[None] = None


class DeleteApplicationArgs(ToolArgs):
    application_id: UUID = Field(description="投递记录的 ID，取自 read_applications")


class ApplicationUpdateCard(BaseModel):
    application_id: UUID
    job_id: UUID | None
    title: str | None
    company: str | None
    expected_revision: int
    changes: list[FieldChange]  # field 取 stage、channel、applied_at、stage_date
    # 只含模型给了的字段，存成原始字典：写成模型再读回来，没给的字段会变成显式清空。
    patch: dict[str, Any]


class ApplicationUpdateUndo(BaseModel):
    application_id: UUID
    applied_revision: int
    previous: dict[str, Any]
    # 这次修改追加的阶段记录（改了阶段才有），撤销时一并撤掉。
    appended_event_ids: list[UUID]


class ApplicationDeleteCard(BaseModel):
    """删除投递记录的卡片。删除不可撤销。"""

    application_id: UUID
    job_id: UUID | None
    title: str | None
    company: str | None
    stage: ApplicationStage
    applied_at: date
    expected_revision: int


async def read_applications(
    context: ToolContext, args: ReadApplicationsArgs
) -> Payload:
    """和投递页的列表是同一个服务函数；改、删之前先读这里。"""
    user_id = context.agent.user_id
    async with context.agent.sessions() as session:
        try:
            rows = await applications_for_job(user_id, session, args.job_id)
        except ApplicationError as error:
            raise ToolError(str(error), error.status) from None
        fields = await _job_fields(session, user_id)
    return {
        "applications": [
            _application_view(row, fields.get(row.user_job_id))
            for row in rows[:_MAX_ROWS]
        ],
        "total": len(rows),
    }


async def _job_fields(session: AsyncSession, user_id: UUID) -> dict[UUID, dict]:
    return {
        job.user_job_id: effective_parsed_job(posting, job).basic_fields.model_dump(
            mode="json"
        )
        for posting, job in await list_user_jobs(session, user_id)
    }


def _application_view(row: Application, fields: dict | None) -> Payload:
    return {
        "application_id": str(row.application_id),
        "job_id": str(row.user_job_id) if row.user_job_id else None,
        "title": fields.get("title") if fields else None,
        "company": fields.get("company") if fields else None,
        "stage": row.stage,
        "applied_at": row.applied_at.isoformat(),
        "channel": row.channel,
        "resume_version": row.resume_version,
        "revision": row.revision,
    }


async def _values(session: AsyncSession, user_id: UUID, row: Application) -> dict:
    """页面上能改的四个值；阶段日期是最近一条阶段记录的日期。"""
    events = await records.list_events(user_id, session, row.application_id)
    return {
        "stage": row.stage,
        "channel": row.channel,
        "applied_at": row.applied_at.isoformat(),
        "stage_date": events[-1].occurred_at.isoformat() if events else None,
    }


def _patch(args: UpdateApplicationArgs) -> dict[str, Any]:
    return args.model_dump(mode="json", exclude_unset=True, exclude={"application_id"})


async def prepare_application_update(
    context: ToolContext, args: UpdateApplicationArgs
) -> Payload:
    """出卡前在不提交的事务里套用一次修改，卡片显示的就是服务会写入的结果。"""
    user_id = context.agent.user_id
    async with context.agent.sessions() as session:
        try:
            row = await require_application(user_id, session, args.application_id)
            revision = row.revision
            before = await _values(session, user_id, row)
            await update_application(
                user_id,
                session,
                row.application_id,
                ApplicationChanges(expected_revision=revision, **_patch(args)),
            )
            after = await _values(session, user_id, row)
            fields = (await _job_fields(session, user_id)).get(row.user_job_id)
        except ApplicationError as error:
            raise ToolError(str(error), error.status) from None
    changes = [
        FieldChange(field=key, before=value, after=after[key])
        for key, value in before.items()
        if value != after[key]
    ]
    if not changes:
        raise ToolError("这条投递记录已经是这个状态，没有要改的地方", 422)
    return ApplicationUpdateCard(
        application_id=args.application_id,
        job_id=row.user_job_id,
        title=fields.get("title") if fields else None,
        company=fields.get("company") if fields else None,
        expected_revision=revision,
        changes=changes,
        patch=_patch(args),
    ).model_dump(mode="json")


async def apply_application_update(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload]:
    card = ApplicationUpdateCard.model_validate(action.args_json)
    user_id = action.user_id
    try:
        row = await require_application(user_id, session, card.application_id)
        previous = await _values(session, user_id, row)
        count = len(await records.list_events(user_id, session, row.application_id))
        await update_application(
            user_id,
            session,
            row.application_id,
            ApplicationChanges(expected_revision=card.expected_revision, **card.patch),
        )
        events = await records.list_events(user_id, session, row.application_id)
    except ApplicationError as error:
        raise ToolError(str(error), error.status) from None
    undo = ApplicationUpdateUndo(
        application_id=row.application_id,
        applied_revision=row.revision,
        previous=previous,
        appended_event_ids=[event.event_id for event in events[count:]],
    )
    result = {
        "application_id": str(row.application_id),
        "stage": row.stage,
        "revision": row.revision,
    }
    return result, undo.model_dump(mode="json")


async def undo_application_update(
    session: AsyncSession, action: AgentAction, undo: Payload
) -> Payload:
    """恢复修改前的阶段、渠道、投递日期，撤掉这次修改追加的阶段记录；带修订号检查。"""
    saved = ApplicationUpdateUndo.model_validate(undo)
    user_id = action.user_id
    try:
        row = await require_application(
            user_id, session, saved.application_id, revision=saved.applied_revision
        )
    except ApplicationError as error:
        if error.status == 403:
            raise ToolError(str(error), 403) from None
        raise ToolError("投递记录已变更，无法撤销", error.status) from None
    # 阶段记录是这次修改自己追加的，只记录了被撤销的那次变化，撤掉它历史才干净。
    for event_id in saved.appended_event_ids:
        if event := await session.get(ApplicationStageEvent, event_id):
            await session.delete(event)
    previous = saved.previous
    row.stage, row.channel = previous["stage"], previous["channel"]
    row.applied_at = date.fromisoformat(previous["applied_at"])
    await records.correct_initial_date(
        user_id, session, row.application_id, row.applied_at
    )
    row.revision += 1
    await session.flush()
    await session.refresh(row)
    return {"application_id": str(row.application_id), "stage": row.stage}


async def prepare_application_delete(
    context: ToolContext, args: DeleteApplicationArgs
) -> Payload:
    user_id = context.agent.user_id
    async with context.agent.sessions() as session:
        try:
            row = await require_application(user_id, session, args.application_id)
        except ApplicationError as error:
            raise ToolError(str(error), error.status) from None
        fields = (await _job_fields(session, user_id)).get(row.user_job_id)
    return ApplicationDeleteCard(
        application_id=row.application_id,
        job_id=row.user_job_id,
        title=fields.get("title") if fields else None,
        company=fields.get("company") if fields else None,
        stage=row.stage,
        applied_at=row.applied_at,
        expected_revision=row.revision,
    ).model_dump(mode="json")


async def apply_application_delete(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload | None]:
    """删除不能撤销，所以不返回撤销信息。"""
    card = ApplicationDeleteCard.model_validate(action.args_json)
    try:
        await delete_application(
            action.user_id, session, card.application_id, card.expected_revision
        )
    except ApplicationError as error:
        raise ToolError(str(error), error.status) from None
    return {"application_id": str(card.application_id), "deleted": True}, None
