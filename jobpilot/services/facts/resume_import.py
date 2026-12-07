"""简历原文拆成事实并放进草稿：页面上传和 Agent 的 import_resume 共用。

只负责「已提交的原文和运行 → 草稿里多出一批待确认的条目」这一段。运行 ID 和原文怎么来
（页面的幂等键、Agent 的子运行）由调用方处理。拆分失败时把运行标为失败并原样抛出，
原文保留，与页面上传的行为相同；成功时的改动由调用方提交。
"""

from dataclasses import dataclass
from uuid import UUID

from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobpilot.db.models import ResumeDocument, RunStatus
from jobpilot.db.runs import finish_run, set_run_status
from jobpilot.services.facts import drafts
from jobpilot.services.facts.drafts import DraftCriterion, DraftEducation, DraftItem
from jobpilot.services.facts.facts import TruncatedOutputError, extract_facts
from jobpilot.services.llm.llm_gateway import (
    BudgetExhaustedError,
    EmptyModelResponseError,
    ModelQuota,
)

# 一份简历约 2～3 千字；上限控制单次拆分的成本和输出长度。
MAX_RESUME_CHARS = 20_000
# 允许一次 JSON 修复和一次上游重试；token 按网关的估算方式留足。
EXTRACT_BUDGET = {"remaining_calls": 3, "remaining_tokens": 60_000}
MODEL_ERRORS = (
    APIConnectionError,
    APIStatusError,
    BudgetExhaustedError,
    TruncatedOutputError,
    EmptyModelResponseError,
    ValidationError,
)


@dataclass(frozen=True)
class ResumeImport:
    """这次拆分的结果：新加进草稿的事实，以及草稿现在的求职条件、教育和修订号。"""

    doc_id: UUID
    run_id: UUID
    items: list[DraftItem]
    criteria: list[DraftCriterion]
    education: list[DraftEducation]
    revision: int


async def import_resume(
    db: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: UUID,
    run_id: UUID,
    *,
    client: AsyncOpenAI,
    budget: ModelQuota,
    doc_id: UUID,
    raw_text: str,
) -> ResumeImport:
    """对已提交的原文和运行做拆分，结果放进草稿。

    调用前原文和 ai_run 必须已经提交，网关才能登记调用。拆分失败时运行记为失败并
    提交后原样抛出；成功时运行记为成功，草稿的改动由调用方提交。
    """
    try:
        result = await extract_facts(
            session_factory,
            user_id,
            run_id,
            client=client,
            budget=budget,
            doc_id=doc_id,
            raw_text=raw_text,
        )
    except MODEL_ERRORS:
        await set_run_status(db, user_id, run_id, RunStatus.FAILED)
        await db.commit()
        raise
    doc = await db.get_one(ResumeDocument, doc_id)
    doc.sections_json = [section.model_dump(mode="json") for section in result.sections]
    items = await drafts.add_extracted(
        db, user_id, result.facts, result.criteria, result.education
    )
    await finish_run(db, user_id, run_id, RunStatus.SUCCEEDED)
    draft = await drafts.read_draft(db, user_id)
    return ResumeImport(
        doc_id=doc_id,
        run_id=run_id,
        items=items,
        criteria=drafts.draft_criteria_of(draft),
        education=drafts.draft_educations_of(draft),
        revision=drafts.revision_of(draft),
    )
