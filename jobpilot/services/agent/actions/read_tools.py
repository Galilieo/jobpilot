"""Agent 读取工具从登录身份加载岗位、发布事实、草稿概况、报告和简历。"""

from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.applications import latest_job_resume
from jobpilot.db.conversations import (
    find_conversation,
    latest_agent_run,
    latest_confirmation,
)
from jobpilot.db.jobs import get_user_job, list_user_jobs
from jobpilot.db.models import (
    AiRun,
    Conversation,
    FactSet,
    JobPosting,
    MatchReport,
    UserJob,
)
from jobpilot.services.agent.actions.edit_request import bullet_positions
from jobpilot.services.agent.arguments import (
    FactsArgs,
    JobArgs,
    MatchReportArgs,
    ResumeArgs,
)
from jobpilot.services.agent.types import Payload, ToolArgs, ToolContext, ToolError
from jobpilot.services.facts import drafts
from jobpilot.services.jobs.jobs import ParsedJob, effective_parsed_job
from jobpilot.services.jobs.matching import load_match_inputs
from jobpilot.services.llm.llm_gateway import preview_text
from jobpilot.services.tailoring.resume_content import ResumeContent
from jobpilot.services.tailoring.resume_versions import ResumeNotFoundError, load_resume

_MAX_ROWS = 30
# 任务状态里的日期按北京时间算：用户在国内，判断「今天」要用同一个日历，
# 不能用服务器的 UTC 日期（凌晨两国的日期不同）。
LOCAL_ZONE = ZoneInfo("Asia/Shanghai")


def today_local(now: datetime | None = None) -> str:
    """今天的日期（ISO 格式，北京时间）。"""
    current = datetime.now(UTC) if now is None else now
    return current.astimezone(LOCAL_ZONE).date().isoformat()


async def job_for_tool(
    context: ToolContext, session: AsyncSession, job_id: UUID | None
) -> tuple[JobPosting, UserJob]:
    user_id = context.agent.user_id
    if job_id is None:
        conversation = await find_conversation(
            user_id, session, context.agent.conversation_id
        )
        job_id = conversation.current_job_id if conversation else None
    if job_id is None:
        raise ToolError("当前未绑定岗位，请指定岗位")
    row = await get_user_job(session, user_id, job_id)
    if row is None:
        raise ToolError("岗位不存在", 404)
    return row


async def list_jobs(context: ToolContext, args: ToolArgs) -> Payload:
    async with context.agent.sessions() as session:
        jobs = await list_user_jobs(session, context.agent.user_id)
    return {
        "jobs": [
            {
                "job_id": str(job.user_job_id),
                "fields": effective_parsed_job(posting, job).basic_fields.model_dump(
                    mode="json"
                ),
            }
            for posting, job in jobs[:_MAX_ROWS]
        ],
        "total": len(jobs),
    }


async def read_job(context: ToolContext, args: JobArgs) -> Payload:
    async with context.agent.sessions() as session:
        posting, job = await job_for_tool(context, session, args.job_id)
    return {
        "job_id": str(job.user_job_id),
        "parsed": effective_parsed_job(posting, job).model_dump(mode="json"),
        "raw_text": posting.raw_text,
    }


async def read_facts(context: ToolContext, args: FactsArgs) -> Payload:
    """读最新（或指定）的已发布版本。

    还没发布过不是错误：新账号的正常状态。返回 published=false 和草稿里待确认的条数，
    模型据此提议导入或发布，而不是报「读取失败」。指定了版本 ID 却找不到（包括别人的）
    仍然是 404。
    """
    user_id = context.agent.user_id
    async with context.agent.sessions() as session:
        if args.fact_set_id is None:
            fact_set = await drafts.latest_fact_set(session, user_id)
        else:
            fact_set = await session.scalar(
                select(FactSet).where(
                    FactSet.user_id == user_id, FactSet.fact_set_id == args.fact_set_id
                )
            )
            if fact_set is None:
                raise ToolError("事实库版本不存在", 404)
        inputs = (
            await load_match_inputs(session, user_id, fact_set.fact_set_id)
            if fact_set is not None
            else None
        )
        draft = await drafts.read_draft(session, user_id)
        pending = sum(
            item.status is drafts.ItemStatus.PENDING for item in drafts.items_of(draft)
        )
    return {
        "published": fact_set is not None,
        **(
            {"fact_set_id": str(fact_set.fact_set_id), "version": fact_set.version}
            if fact_set is not None
            else {}
        ),
        "facts": [fact.model_dump(mode="json") for fact in inputs.facts]
        if inputs
        else [],
        "criteria": [asdict(item) for item in inputs.criteria] if inputs else [],
        "education": [asdict(item) for item in inputs.education] if inputs else [],
        "draft": {"pending": pending, "revision": drafts.revision_of(draft)},
    }


def _draft_item_view(item: drafts.DraftItem) -> Payload:
    """给模型看的草稿条目：够用来改和发布，不带原文位置。"""
    return {
        "lineage_id": str(item.lineage_id),
        "status": item.status,
        "experience": item.experience,
        "section": item.section,
        "kind": item.kind,
        "responsibility": item.responsibility,
        "text": item.text,
        "source": item.source,
        "review_reasons": item.review_reasons,
    }


def _draft_criterion_view(item: drafts.DraftCriterion) -> Payload:
    return {
        "field": item.field,
        "status": item.status,
        "int_value": item.int_value,
        "text_value": item.text_value,
        "list_value": item.list_value,
        "source": item.source,
        "review_reasons": item.review_reasons,
    }


def _draft_education_view(item: drafts.DraftEducation) -> Payload:
    return {
        "education_id": str(item.education_id),
        "status": item.draft_status,
        "school": item.school,
        "major": item.major,
        "degree": item.degree,
        "enrollment": item.status,
        "start_text": item.start_text,
        "end_text": item.end_text,
        "source": item.source,
        "review_reasons": item.review_reasons,
    }


async def read_fact_draft(context: ToolContext, args: ToolArgs) -> Payload:
    """读事实库草稿：每条的状态、核对原因和修订号。改草稿、发布之前先读这里。"""
    async with context.agent.sessions() as session:
        draft = await drafts.read_draft(session, context.agent.user_id)
    if draft is None:
        return {
            "revision": 0,
            "base_fact_set_id": None,
            "items": [],
            "criteria": [],
            "education": [],
        }
    return {
        "revision": draft.revision,
        "base_fact_set_id": (
            str(draft.base_fact_set_id) if draft.base_fact_set_id else None
        ),
        "items": [_draft_item_view(item) for item in drafts.items_of(draft)],
        "criteria": [
            _draft_criterion_view(item) for item in drafts.draft_criteria_of(draft)
        ],
        "education": [
            _draft_education_view(item) for item in drafts.draft_educations_of(draft)
        ],
    }


async def read_match_report(context: ToolContext, args: MatchReportArgs) -> Payload:
    async with context.agent.sessions() as session:
        report = await session.scalar(
            select(MatchReport).where(
                MatchReport.user_id == context.agent.user_id,
                MatchReport.report_id == args.report_id,
            )
        )
        if report is None:
            raise ToolError("匹配报告不存在", 404)
        run = await session.get_one(AiRun, report.run_id)
        location = None
        if run.fact_set_id is not None and run.job_snapshot_json is not None:
            inputs = await load_match_inputs(
                session, context.agent.user_id, run.fact_set_id
            )
            snapshot = ParsedJob.model_validate(run.job_snapshot_json)
            location = inputs.location_check(snapshot.basic_fields.location)
    return {
        "report_id": str(report.report_id),
        "items": report.items_json,
        "main_gaps": report.main_gaps,
        "location_check": asdict(location) if location else None,
        "job_snapshot": run.job_snapshot_json,
        "fact_set_id": str(run.fact_set_id),
    }


def numbered_content(content: ResumeContent) -> Payload:
    """导出简历内容，并给每条标上整份简历里的序号。

    用户说「第 N 条」时，模型照这个序号选条目，不用自己数；序号和编辑授权用的是同一套。
    """
    data = content.model_dump(mode="json")
    positions = bullet_positions(content)
    for section in data["sections"]:
        for entry in section["entries"]:
            for bullet in entry["bullets"]:
                bullet["bullet_no"] = positions[UUID(bullet["bullet_id"])]
    return data


async def read_resume(context: ToolContext, args: ResumeArgs) -> Payload:
    async with context.agent.sessions() as session:
        try:
            loaded = await load_resume(
                session,
                context.agent.user_id,
                args.run_id,
                args.version,
                include_history=False,
            )
        except ResumeNotFoundError:
            raise ToolError("定制简历不存在", 404) from None
    return {
        "run_id": str(args.run_id),
        "version_id": str(loaded.version.resume_version_id),
        "version": loaded.version.version,
        "content": numbered_content(loaded.content),
    }


def _job_version(snapshot: dict[str, Any]) -> str:
    # 岗位个人覆盖没有独立修订列，用确定性快照标识区分报告基于哪个版本。
    serialized = dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return sha256(serialized.encode()).hexdigest()[:16]


async def _latest_report(
    session: AsyncSession, user_id: UUID, job_id: UUID
) -> tuple[MatchReport, AiRun] | None:
    result = await session.execute(
        select(MatchReport, AiRun)
        .join(AiRun, AiRun.run_id == MatchReport.run_id)
        .where(MatchReport.user_id == user_id, AiRun.user_job_id == job_id)
        .order_by(MatchReport.seq.desc())
        .limit(1)
    )
    row = result.first()
    return (row[0], row[1]) if row else None


async def _latest_resume(
    session: AsyncSession, user_id: UUID, job_id: UUID
) -> Payload | None:
    latest = await latest_job_resume(user_id, session, job_id, include_content=False)
    if latest is None:
        return None
    version, _, run = latest
    return {"run_id": str(run.run_id), "version": version.version}


async def current_job_summary(
    user_id: UUID,
    session: AsyncSession,
    conversation: Conversation,
) -> Payload:
    """只放对象标识和版本，详情由读取工具按需取得。"""
    job_id = conversation.current_job_id
    fact = await drafts.latest_fact_set(session, user_id)
    latest = await latest_agent_run(
        user_id, session, conversation.conversation_id, active_only=True
    )
    action = (
        await latest_confirmation(user_id, session, latest.run_id) if latest else None
    )
    state = {
        "today": today_local(),
        "binding_revision": conversation.job_binding_revision,
        "facts": {"id": str(fact.fact_set_id), "version": fact.version}
        if fact
        else None,
        "active_card": {"id": str(action.action_id), "status": action.status}
        if action
        else None,
    }
    row = await get_user_job(session, user_id, job_id) if job_id else None
    if row is None or job_id is None:
        return {**state, "job": None, "match": "未匹配", "resume": None}
    parsed = effective_parsed_job(*row)
    snapshot = parsed.model_dump(mode="json")
    latest_report = await _latest_report(session, user_id, job_id)
    match: Payload | str = "未匹配"
    if latest_report is not None:
        report, run = latest_report
        based_on = run.job_snapshot_json or {}
        stale = (
            based_on != snapshot or fact is None or fact.fact_set_id != run.fact_set_id
        )
        match = {
            "report_id": str(report.report_id),
            "job_version": _job_version(based_on),
            "fact_set_id": str(run.fact_set_id),
            "status": "基于旧版本" if stale else "当前版本",
        }
    return {
        **state,
        "job": {
            "id": str(job_id),
            "version": _job_version(snapshot),
            "title": preview_text(parsed.basic_fields.title or "", 80),
            "company": preview_text(parsed.basic_fields.company or "", 80),
        },
        "match": match,
        "resume": await _latest_resume(session, user_id, job_id),
    }
