"""Agent 修改和删除岗位库里的岗位：出卡、执行与撤销。

和岗位详情页共用同一套服务：字段修改用 services/job_fields.py（页面的 PUT /api/jobs/{id}
也是它），删除用 db/jobs.py 的 delete_user_job。页面有的校验这里绕不过。
不负责追加岗位备注（job_note_actions）和切换当前岗位（actions）。
"""

from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.jobs import (
    JobLockConflict,
    count_job_dependents,
    delete_user_job,
    get_user_job,
)
from jobpilot.db.models import AgentAction, JobPosting, UserJob
from jobpilot.services.agent.actions.read_tools import job_for_tool
from jobpilot.services.agent.arguments import JobArgs
from jobpilot.services.agent.types import Payload, ToolArgs, ToolContext, ToolError
from jobpilot.services.jobs.job_fields import JobChanges, apply_job_changes
from jobpilot.services.jobs.jobs import Requirement, effective_parsed_job

# ---------- 修改字段 ----------


class UpdateJobFieldsArgs(JobArgs, JobChanges):
    """岗位编辑：能改的字段和岗位详情页相同，没给的不变。"""

    model_config = ToolArgs.model_config


class FieldChange(BaseModel):
    """一个字段修改前后的值：basic_fields.<字段名>、requirements、keywords、note、archived。"""

    field: str
    before: str | list[str] | None
    after: str | list[str] | None


class JobFieldsCard(BaseModel):
    job_id: UUID
    title: str | None
    company: str | None
    changes: list[FieldChange]
    # 确认后写进去的修改：只含模型给了的字段。存成原始字典而不是模型，因为卡片要过一遍
    # JSON；写成模型再读回来，没给的字段会变成「显式清空」。
    patch: dict[str, Any]


async def prepare_job_fields(
    context: ToolContext, args: UpdateJobFieldsArgs
) -> Payload:
    """出卡前算出每个字段修改前后的值；没有实际改动就不出卡。"""
    async with context.agent.sessions() as session:
        posting, job = await job_for_tool(context, session, args.job_id)
        job_id = job.user_job_id
        changes = _changes(posting, job, args)
        fields = effective_parsed_job(posting, job).basic_fields
        title, company = fields.title, fields.company
    if not changes:
        raise ToolError("这些字段和岗位上现在的内容一样，没有要改的地方", 422)
    patch = args.model_dump(
        mode="json", include=set(JobChanges.model_fields), exclude_unset=True
    )
    return JobFieldsCard(
        job_id=job_id, title=title, company=company, changes=changes, patch=patch
    ).model_dump(mode="json")


def _changes(
    posting: JobPosting, job: UserJob, args: UpdateJobFieldsArgs
) -> list[FieldChange]:
    """在不提交的读事务里套用修改，比较前后；退出调用方的作用域后改动随之丢弃。"""
    before = effective_parsed_job(posting, job)
    note_before, archived_before = job.note, job.archived_at is not None
    apply_job_changes(posting, job, args)
    after = effective_parsed_job(posting, job)
    old, new = (
        fields.basic_fields.model_dump(mode="json") for fields in (before, after)
    )
    changes = [
        FieldChange(field=f"basic_fields.{name}", before=old[name], after=new[name])
        for name in old
        if old[name] != new[name]
    ]
    if before.requirements != after.requirements:
        changes.append(
            FieldChange(
                field="requirements",
                before=_requirement_lines(before.requirements),
                after=_requirement_lines(after.requirements),
            )
        )
    if before.keywords != after.keywords:
        changes.append(
            FieldChange(field="keywords", before=before.keywords, after=after.keywords)
        )
    if note_before != job.note:
        changes.append(FieldChange(field="note", before=note_before, after=job.note))
    archived_after = job.archived_at is not None
    if archived_before != archived_after:
        changes.append(
            FieldChange(
                field="archived",
                before="已归档" if archived_before else "未归档",
                after="已归档" if archived_after else "未归档",
            )
        )
    return changes


def _requirement_lines(requirements: list[Requirement]) -> list[str]:
    return [f"{_REQUIREMENT_TYPE[item.type]}：{item.text}" for item in requirements]


_REQUIREMENT_TYPE = {"hard": "硬性要求", "preferred": "加分项"}


class JobFieldsUndo(BaseModel):
    job_id: UUID
    previous_overrides: dict[str, Any]
    previous_note: str | None
    previous_archived_at: datetime | None
    applied_overrides: dict[str, Any]
    applied_note: str | None
    applied_archived_at: datetime | None


async def apply_job_fields(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload]:
    """确认后写进岗位；撤销信息记下修改前的覆盖、备注和归档状态。"""
    card = JobFieldsCard.model_validate(action.args_json)
    row = await get_user_job(session, action.user_id, card.job_id, for_update=True)
    if row is None:
        raise ToolError("岗位不存在", 404)
    posting, job = row
    undo = JobFieldsUndo(
        job_id=card.job_id,
        previous_overrides=dict(job.field_overrides_json),
        previous_note=job.note,
        previous_archived_at=job.archived_at,
        applied_overrides={},
        applied_note=None,
        applied_archived_at=None,
    )
    apply_job_changes(posting, job, JobChanges.model_validate(card.patch))
    undo.applied_overrides = dict(job.field_overrides_json)
    undo.applied_note, undo.applied_archived_at = job.note, job.archived_at
    result = {
        "job_id": str(card.job_id),
        "changed": [change.field for change in card.changes],
    }
    return result, undo.model_dump(mode="json")


async def undo_job_fields(
    session: AsyncSession, action: AgentAction, undo: Payload
) -> Payload:
    """恢复修改前的字段、备注和归档状态；之后岗位在别处改过就拒绝。"""
    saved = JobFieldsUndo.model_validate(undo)
    row = await get_user_job(session, action.user_id, saved.job_id, for_update=True)
    if row is None:
        raise ToolError("岗位已删除，无法撤销", 409)
    job = row[1]
    touched = (
        job.field_overrides_json != saved.applied_overrides
        or job.note != saved.applied_note
        or (job.archived_at is not None) != (saved.applied_archived_at is not None)
    )
    if touched:
        raise ToolError("岗位已在别处修改，无法撤销", 409)
    # 整体替换，ORM 才会发现 JSONB 变了。
    job.field_overrides_json = saved.previous_overrides
    job.note = saved.previous_note
    job.archived_at = saved.previous_archived_at
    return {"job_id": str(saved.job_id)}


# ---------- 删除岗位 ----------


class DeleteJobArgs(JobArgs):
    pass


class JobDeletionCard(BaseModel):
    """删除岗位的卡片：按实际数量写明会一起删掉什么。删除不可撤销。"""

    job_id: UUID
    title: str | None
    company: str | None
    match_reports: int
    tailor_runs: int
    tailored_resumes: int
    applications: int  # 投递记录不删，只是不再关联岗位
    bound_conversations: int


async def prepare_job_delete(context: ToolContext, args: DeleteJobArgs) -> Payload:
    user_id = context.agent.user_id
    async with context.agent.sessions() as session:
        posting, job = await job_for_tool(context, session, args.job_id)
        fields = effective_parsed_job(posting, job).basic_fields
        counts = await count_job_dependents(session, user_id, job.user_job_id)
        card = JobDeletionCard(
            job_id=job.user_job_id,
            title=fields.title,
            company=fields.company,
            **asdict(counts),
        )
    return card.model_dump(mode="json")


async def apply_job_delete(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload | None]:
    """删除不能撤销，所以不返回撤销信息；删掉的运行 ID 交给图在提交后停掉任务。"""
    card = JobDeletionCard.model_validate(action.args_json)
    try:
        deleted_runs = await delete_user_job(session, action.user_id, card.job_id)
    except JobLockConflict as error:
        raise ToolError(str(error), 409) from None
    if deleted_runs is None:
        raise ToolError("岗位不存在", 404)
    result: Payload = {
        "job_id": str(card.job_id),
        # 下划线开头的字段只给程序用，不回给模型。
        "_deleted_runs": [str(run_id) for run_id in deleted_runs],
    }
    return result, None
