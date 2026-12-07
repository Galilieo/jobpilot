"""简历上传：先提取文字给用户核对，再保存原文并拆分事实。

分两步是因为事实的原文位置按保存的文字计算。PDF 硬换行、双栏交错、乱码这类提取错误，
必须在拆分之前由用户改掉，与 OCR 的做法一致（见 02 第 6 节 2026-11-23 的调整）。
"""

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from jobpilot.api.deps import (
    CurrentUser,
    DbSession,
    ModelClient,
    SessionFactory,
)
from jobpilot.api.idempotency import (
    RequiredKey,
    complete_reserved_product,
    idempotent_request,
    save_snapshot,
)
from jobpilot.db.idempotency import Attempt, KeyScope, Operation
from jobpilot.db.models import AiRun, ResumeDocument
from jobpilot.db.runs import RunAlreadyFinishedError
from jobpilot.services.facts.drafts import DraftCriterion, DraftEducation, DraftItem
from jobpilot.services.facts.facts import Section
from jobpilot.services.facts.resume_import import (
    EXTRACT_BUDGET,
    MAX_RESUME_CHARS,
    MODEL_ERRORS,
    import_resume,
)
from jobpilot.services.llm.llm_gateway import ModelBudget
from jobpilot.services.llm.parsing import normalize_text

router = APIRouter(prefix="/api", tags=["resumes"])


class ResumeIn(BaseModel):
    """用户核对后的简历文字；文件名只用于展示。"""

    model_config = ConfigDict(extra="forbid")

    filename: str | None = Field(default=None, max_length=255)
    raw_text: str = Field(min_length=1, max_length=MAX_RESUME_CHARS)


class ResumeOut(BaseModel):
    doc_id: UUID
    run_id: UUID
    items: list[DraftItem]  # 这次拆出的事实，都在草稿里等确认
    criteria: list[DraftCriterion]
    education: list[DraftEducation]
    revision: int


class ResumeDocumentOut(BaseModel):
    doc_id: UUID
    filename: str | None
    raw_text: str
    # 片段位置按 Python 字符计数，前端高亮时要换算成 UTF-16（表情符号占两个单位）。
    sections: list[Section]
    created_at: datetime


async def reserve_resume(
    body: ResumeIn,
    user: CurrentUser,
    db: DbSession,
    factory: SessionFactory,
    key: RequiredKey,
) -> AsyncIterator[tuple[ResumeIn, Attempt]]:
    async with idempotent_request(
        db,
        factory,
        KeyScope(user.user_id, Operation.PARSE_RESUME, key),
        body.model_dump_json(),
    ) as attempt:
        yield body, attempt


ResumeSubmission = Annotated[
    tuple[ResumeIn, Attempt], Depends(reserve_resume, scope="function")
]


@router.post("/resumes", status_code=status.HTTP_201_CREATED)
async def upload(
    submission: ResumeSubmission,
    db: DbSession,
    session_factory: SessionFactory,
    client: ModelClient,
) -> ResumeOut:
    """保存原文并拆分事实，拆出的事实放进草稿。

    原文和运行先提交，网关才能登记调用；拆分失败时运行记为失败，原文保留。
    """
    body, attempt = submission
    user_id = attempt.scope.user_id
    raw_text = normalize_text(body.raw_text)
    if not raw_text.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="简历内容为空"
        )

    doc = await _resume_for_attempt(db, attempt, body.filename, raw_text)
    run = AiRun(user_id=user_id, kind=Operation.PARSE_RESUME)
    db.add(run)
    await db.commit()

    try:
        imported = await import_resume(
            db,
            session_factory,
            user_id,
            run.run_id,
            client=client,
            budget=ModelBudget(**EXTRACT_BUDGET),
            doc_id=doc.doc_id,
            raw_text=raw_text,
        )
    except MODEL_ERRORS:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="事实拆分失败，请稍后重试"
        ) from None
    except RunAlreadyFinishedError as error:
        await db.rollback()
        raise HTTPException(status_code=409, detail={"status": error.status}) from error
    await complete_reserved_product(db, run.run_id)
    output = ResumeOut(
        doc_id=doc.doc_id,
        run_id=run.run_id,
        items=imported.items,
        criteria=imported.criteria,
        education=imported.education,
        revision=imported.revision,
    )
    await save_snapshot(db, attempt, doc.doc_id, output, status.HTTP_201_CREATED)
    await db.commit()
    return output


async def _resume_for_attempt(
    db: DbSession, attempt: Attempt, filename: str | None, raw_text: str
) -> ResumeDocument:
    if attempt.resume_doc_id is None:
        doc = ResumeDocument(
            user_id=attempt.scope.user_id, filename=filename, raw_text=raw_text
        )
        db.add(doc)
        return doc
    doc = await db.scalar(
        select(ResumeDocument).where(
            ResumeDocument.doc_id == attempt.resume_doc_id,
            ResumeDocument.user_id == attempt.scope.user_id,
        )
    )
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="简历不存在")
    return doc


@router.get("/resumes/{doc_id}")
async def get_resume(
    doc_id: UUID, user: CurrentUser, db: DbSession
) -> ResumeDocumentOut:
    """原文与分段，供依据追溯高亮。不是本人的简历一律 404。"""
    doc = await db.scalar(
        select(ResumeDocument).where(
            ResumeDocument.doc_id == doc_id, ResumeDocument.user_id == user.user_id
        )
    )
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="简历不存在")
    return ResumeDocumentOut(
        doc_id=doc.doc_id,
        filename=doc.filename,
        raw_text=doc.raw_text,
        sections=[Section.model_validate(raw) for raw in doc.sections_json],
        created_at=doc.created_at,
    )
