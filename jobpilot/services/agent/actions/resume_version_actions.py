"""Agent 对定制简历的两个整份操作：某一条改用事实原文、重置回系统生成的版本。

和简历编辑器共用 services/resume_versions.py 的函数：都存成新版本，旧版本留在历史里。
版本核对和撤销与 edit_resume_item 相同（actions.RESUME_VERSION_TOOLS、_undo_resume）。
不负责改写条目和页头（actions.prepare_resume、resume_header_actions）。
"""

from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.models import AgentAction, TailoredBullet
from jobpilot.services.agent.types import Payload, ToolArgs, ToolContext, ToolError
from jobpilot.services.tailoring.resume_content import ResumeContent
from jobpilot.services.tailoring.resume_versions import (
    BulletNotFoundError,
    NoValidFactsError,
    ResumeNotFoundError,
    load_resume,
    replace_bullet_with_facts,
    reset_version,
    run_facts,
    use_bullet_facts,
)


class UseFactsArgs(ToolArgs):
    run_id: UUID
    bullet_id: UUID = Field(
        description="条目的 bullet_id，取自 read_resume 的 content；"
        "用户说「第 N 条」时 N 就是它的 bullet_no"
    )


class ResetResumeArgs(ToolArgs):
    run_id: UUID


class PreparedVersionEdit(BaseModel):
    """卡片固定了底稿版本的简历操作；确认前核对版本没被别处改过。"""

    run_id: UUID
    base_version_id: UUID
    current_version: int
    # 改用事实原文时有：这条改前、改后的正文。
    bullet_id: UUID | None = None
    before_text: str | None = None
    after_text: str | None = None
    # 重置时有：要回到第几版（系统生成的第一版）。
    reset_to_version: int | None = None


def _bullet_text(content: ResumeContent, bullet_id: UUID) -> str:
    for section in content.sections:
        for entry in section.entries:
            for bullet in entry.bullets:
                if bullet.bullet_id == bullet_id:
                    return bullet.text
    raise ToolError("简历条目不存在", 404)


async def _load(context: ToolContext, run_id: UUID):
    try:
        async with context.agent.sessions() as session:
            return await load_resume(
                session, context.agent.user_id, run_id, include_history=False
            )
    except ResumeNotFoundError:
        raise ToolError("定制简历不存在", 404) from None


async def prepare_use_facts(context: ToolContext, args: UseFactsArgs) -> Payload:
    """出卡前用同一个纯函数算出改用事实原文后的正文，卡片显示前后对照。"""
    loaded = await _load(context, args.run_id)
    async with context.agent.sessions() as session:
        try:
            facts = await run_facts(session, context.agent.user_id, args.run_id)
        except ResumeNotFoundError:
            raise ToolError("定制简历不存在", 404) from None
    current = loaded.content
    try:
        updated = replace_bullet_with_facts(current, args.bullet_id, facts)
    except NoValidFactsError as error:
        raise ToolError(str(error), 422) from None
    return PreparedVersionEdit(
        run_id=args.run_id,
        base_version_id=loaded.version.resume_version_id,
        current_version=loaded.version.version,
        bullet_id=args.bullet_id,
        before_text=_bullet_text(current, args.bullet_id),
        after_text=_bullet_text(updated, args.bullet_id),
    ).model_dump(mode="json")


async def apply_use_facts(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload]:
    args = PreparedVersionEdit.model_validate(action.args_json)
    user_id = action.user_id
    try:
        facts = await run_facts(session, user_id, args.run_id)
    except ResumeNotFoundError:
        raise ToolError("定制简历不存在", 404) from None
    bullet = await session.get(TailoredBullet, args.bullet_id)
    previous_decision = bullet.user_decision if bullet is not None else None
    try:
        saved = await use_bullet_facts(
            session,
            user_id,
            args.run_id,
            bullet_id=args.bullet_id,
            base_version_id=args.base_version_id,
            available=facts,
        )
    except BulletNotFoundError:
        raise ToolError("简历条目不存在", 404) from None
    except NoValidFactsError as error:
        raise ToolError(str(error), 422) from None
    version_id = saved.version.resume_version_id
    result = {
        "run_id": str(args.run_id),
        "version_id": str(version_id),
        "version": saved.version.version,
        "text": _bullet_text(saved.content, args.bullet_id),
    }
    undo = {
        "run_id": str(args.run_id),
        "previous_version_id": str(args.base_version_id),
        "applied_version_id": str(version_id),
        # 改用事实原文会把这条标成「放弃改写」，撤销时一并恢复。
        "bullet": {
            "bullet_id": str(args.bullet_id),
            "previous_decision": previous_decision,
        },
    }
    return result, undo


async def prepare_reset(context: ToolContext, args: ResetResumeArgs) -> Payload:
    loaded = await _load(context, args.run_id)
    if loaded.version.version == 1:
        raise ToolError("这份简历还是系统生成的版本，没有要撤销的修改", 422)
    return PreparedVersionEdit(
        run_id=args.run_id,
        base_version_id=loaded.version.resume_version_id,
        current_version=loaded.version.version,
        reset_to_version=1,
    ).model_dump(mode="json")


async def apply_reset(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload]:
    args = PreparedVersionEdit.model_validate(action.args_json)
    saved = await reset_version(
        session, action.user_id, args.run_id, base_version_id=args.base_version_id
    )
    version_id = saved.version.resume_version_id
    result = {
        "run_id": str(args.run_id),
        "version_id": str(version_id),
        "version": saved.version.version,
    }
    undo = {
        "run_id": str(args.run_id),
        "previous_version_id": str(args.base_version_id),
        "applied_version_id": str(version_id),
    }
    return result, undo
