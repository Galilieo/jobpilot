"""在本人其他对话范围内取回向量、全文命中和原文出处。"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, Select, exists, func, select, tuple_
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.models import Conversation, Message, MessageChunk


@dataclass(frozen=True)
class SearchScope:
    user_id: UUID
    current_conversation_id: UUID


@dataclass(frozen=True)
class RankedChunk:
    chunk_id: UUID
    message_id: UUID
    conversation_id: UUID
    title: str
    seq: int
    role: str
    date: datetime
    content: str
    source_text: str
    span_start: int
    span_end: int
    score: float


def _candidates(scope: SearchScope) -> Select:
    return (
        select(
            MessageChunk.chunk_id,
            MessageChunk.message_id,
            MessageChunk.conversation_id,
            Message.seq,
            MessageChunk.content,
            MessageChunk.span_start,
            MessageChunk.span_end,
        )
        .join(Message, Message.message_id == MessageChunk.message_id)
        .where(
            MessageChunk.user_id == scope.user_id,
            MessageChunk.conversation_id != scope.current_conversation_id,
        )
    )


async def has_pending_embeddings(
    scope: SearchScope, session: AsyncSession, model: str
) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    MessageChunk.user_id == scope.user_id,
                    MessageChunk.conversation_id != scope.current_conversation_id,
                    MessageChunk.embedding_model.is_distinct_from(model),
                )
            )
        )
    )


async def vector_candidates(
    scope: SearchScope,
    session: AsyncSession,
    model: str,
    vector: list[float],
    limit: int,
) -> list[RankedChunk]:
    score = 1 - MessageChunk.embedding.cosine_distance(vector)
    statement = _candidates(scope).where(MessageChunk.embedding_model == model)
    return await _top_distinct(session, scope.user_id, statement, score, limit)


async def keyword_candidates(
    scope: SearchScope,
    session: AsyncSession,
    terms: list[str],
    limit: int,
    *,
    missing_model: str | None = None,
) -> list[RankedChunk]:
    if not terms:
        return []
    # 每个词作为普通文本解析，OR 只由程序组装。
    first, *rest = terms
    query = func.plainto_tsquery("simple", first)
    for term in rest:
        query = query.op("||", return_type=TSQUERY())(
            func.plainto_tsquery("simple", term)
        ).self_group()
    score = func.ts_rank_cd(MessageChunk.search_terms, query)
    statement = _candidates(scope).where(MessageChunk.search_terms.op("@@")(query))
    if missing_model is not None:
        statement = statement.where(
            MessageChunk.embedding_model.is_distinct_from(missing_model)
        )
    return await _top_distinct(session, scope.user_id, statement, score, limit)


async def _top_distinct(
    session: AsyncSession,
    user_id: UUID,
    candidates: Select,
    score: ColumnElement[float],
    limit: int,
) -> list[RankedChunk]:
    """先对块排序和去重，再只为命中的少数消息批量取回对话标题与原文。

    按钮发出的同一句话会出现在很多段对话里，短句又和短查询很接近，
    不合并就会占满结果（2026-11-28 实际使用中前 5 条是同一句）。
    """
    best_first = (score.desc(), Message.seq.desc(), MessageChunk.chunk_no)
    ranked = candidates.add_columns(
        score.label("score"),
        MessageChunk.chunk_no,
        func.row_number()
        .over(partition_by=MessageChunk.content, order_by=best_first)
        .label("copy_no"),
    ).subquery()
    statement = (
        select(
            ranked.c.chunk_id,
            ranked.c.message_id,
            ranked.c.conversation_id,
            ranked.c.seq,
            ranked.c.content,
            ranked.c.span_start,
            ranked.c.span_end,
            ranked.c.score,
        )
        .where(ranked.c.copy_no == 1)
        .order_by(ranked.c.score.desc(), ranked.c.seq.desc(), ranked.c.chunk_no)
        .limit(limit)
    )
    winners = list((await session.execute(statement)).mappings())
    if not winners:
        return []
    message_ids = list({row["message_id"] for row in winners})
    meta_rows = (
        await session.execute(
            select(
                Message.message_id,
                Conversation.title,
                Message.role,
                Message.created_at.label("date"),
                Message.content.label("source_text"),
            )
            .join(Conversation, Conversation.conversation_id == Message.conversation_id)
            .where(
                Message.user_id == user_id,
                Conversation.user_id == user_id,
                Message.message_id.in_(message_ids),
            )
        )
    ).mappings()
    meta_by_id = {row["message_id"]: row for row in meta_rows}
    return [
        RankedChunk(
            chunk_id=row["chunk_id"],
            message_id=row["message_id"],
            conversation_id=row["conversation_id"],
            title=meta["title"],
            seq=row["seq"],
            role=meta["role"],
            date=meta["date"],
            content=row["content"],
            source_text=meta["source_text"],
            span_start=row["span_start"],
            span_end=row["span_end"],
            score=row["score"],
        )
        for row in winners
        if (meta := meta_by_id.get(row["message_id"])) is not None
    ]


async def load_message_sources(
    session: AsyncSession,
    user_id: UUID,
    locators: Sequence[tuple[UUID, int]],
) -> dict[tuple[UUID, int], tuple[str, str]]:
    """按 (conversation_id, seq) 批量读取本人消息所属对话标题与原文。"""
    if not locators:
        return {}
    statement = (
        select(
            Message.conversation_id,
            Message.seq,
            Conversation.title,
            Message.content,
        )
        .join(Conversation, Conversation.conversation_id == Message.conversation_id)
        .where(
            Conversation.user_id == user_id,
            Message.user_id == user_id,
            tuple_(Message.conversation_id, Message.seq).in_(list(locators)),
        )
    )
    return {
        (row.conversation_id, row.seq): (row.title, row.content)
        for row in (await session.execute(statement)).mappings()
    }
