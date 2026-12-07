"""管理跨对话检索与历史读取的统一引用编号、送达校验和实时解析。"""

import re
from collections.abc import Sequence
from json import loads
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.conversation_search import load_message_sources
from jobpilot.db.models import Message, MessageRole
from jobpilot.services.agent.actions.conversation_search import snippet_for_span
from jobpilot.services.agent.types import Payload

_CITATION_PATTERN = re.compile(r"\[S(\d+)\]")
_CITABLE_HISTORY_SOURCES = frozenset({"user_body", "assistant"})


def strip_citation_markers(text: str) -> str:
    """发给模型前去掉旧轮助手回复里的 [S1] 标记，避免跨轮编号串号。"""
    return _CITATION_PATTERN.sub("", text)


def _locator_fields(
    conversation_id: str,
    seq: int,
    span_start: int | None,
    span_end: int | None,
) -> Payload:
    fields: Payload = {"conversation_id": conversation_id, "seq": seq}
    if isinstance(span_start, int):
        fields["span_start"] = span_start
    if isinstance(span_end, int):
        fields["span_end"] = span_end
    return fields


def register_citable_sources(
    existing: Sequence[Payload],
    tool_name: str,
    result: Payload,
    *,
    current_conversation_id: UUID,
) -> tuple[list[Payload], Payload]:
    """为同一轮内跨对话可引用的消息分配集中式、按消息去重的 [S1] 编号。"""
    sources = [dict(item) for item in existing]
    ref_by_message = {
        str(item["message_id"]): str(item["ref"])
        for item in sources
        if item.get("message_id") and item.get("ref")
    }

    def assign(
        message_id: str,
        conversation_id: str,
        seq: int,
        span_start: int | None,
        span_end: int | None,
    ) -> str:
        if existing_ref := ref_by_message.get(message_id):
            return existing_ref
        ref = f"S{len(sources) + 1}"
        ref_by_message[message_id] = ref
        sources.append(
            {
                "ref": ref,
                "message_id": message_id,
                **_locator_fields(conversation_id, seq, span_start, span_end),
                "delivered": False,
            }
        )
        return ref

    if tool_name == "search_conversations" and isinstance(result.get("hits"), list):
        hits = []
        for hit in result["hits"]:
            if (
                isinstance(hit, dict)
                and (mid := hit.get("_message_id"))
                and (cid := hit.get("conversation_id"))
                and isinstance(seq := hit.get("seq"), int)
            ):
                ref = assign(
                    str(mid),
                    str(cid),
                    seq,
                    hit.get("_span_start"),
                    hit.get("_span_end"),
                )
                hits.append({**hit, "ref": ref})
            else:
                hits.append(hit)
        return sources, {**result, "hits": hits}

    if tool_name == "read_conversation_history" and isinstance(
        result.get("rows"), list
    ):
        target_conv = result.get("_conversation_id")
        if not target_conv or str(target_conv) == str(current_conversation_id):
            return sources, result
        rows = []
        for row in result["rows"]:
            if (
                isinstance(row, dict)
                and row.get("source") in _CITABLE_HISTORY_SOURCES
                and (mid := row.get("_message_id"))
                and isinstance(seq := row.get("seq"), int)
            ):
                ref = assign(
                    str(mid),
                    str(target_conv),
                    seq,
                    row.get("_span_start"),
                    row.get("_span_end"),
                )
                rows.append({**row, "ref": ref})
            else:
                rows.append(row)
        return sources, {**result, "rows": rows}

    return sources, result


def _delivered_refs(payload: object) -> set[str]:
    if not isinstance(payload, dict):
        return set()
    refs: set[str] = set()
    for list_key in ("hits", "rows"):
        items = payload.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and isinstance(ref := item.get("ref"), str):
                refs.add(ref)
    return refs


def mark_delivered_refs(
    sources: Sequence[Payload], delivered_json: str
) -> list[Payload]:
    """只把经过脱敏和字节裁剪后确实送达模型的编号标为可引用。"""
    try:
        payload = loads(delivered_json)
    except ValueError:
        return [dict(item) for item in sources]
    delivered = _delivered_refs(payload)
    if not delivered:
        return [dict(item) for item in sources]
    return [
        {**item, "delivered": True} if item.get("ref") in delivered else dict(item)
        for item in sources
    ]


def extract_validated_citations(
    reply: str, sources: Sequence[Payload]
) -> list[Payload]:
    """按正文出现顺序提取已送达的引用编号，只返回定位信息。"""
    delivered_by_ref = {
        str(item["ref"]): item
        for item in sources
        if item.get("delivered") and item.get("ref")
    }
    if not delivered_by_ref or not reply:
        return []
    citations: list[Payload] = []
    seen: set[str] = set()
    for match in _CITATION_PATTERN.finditer(reply):
        ref = f"S{match.group(1)}"
        if ref in seen or (source := delivered_by_ref.get(ref)) is None:
            continue
        seen.add(ref)
        citations.append(
            {
                "ref": ref,
                **_locator_fields(
                    str(source["conversation_id"]),
                    int(source["seq"]),
                    source.get("span_start"),
                    source.get("span_end"),
                ),
            }
        )
    return citations


def stored_citations_of(steps_json: Sequence[Payload]) -> list[Payload]:
    """从助手消息步骤中读取落盘的引用定位列表。"""
    citations: list[Payload] = []
    for step in steps_json:
        if isinstance(step, dict) and isinstance(items := step.get("citations"), list):
            citations.extend(item for item in items if isinstance(item, dict))
    return citations


def _locator_of(citation: Payload) -> tuple[UUID, int] | None:
    seq = citation.get("seq")
    if not isinstance(seq, int):
        return None
    try:
        return UUID(str(citation.get("conversation_id"))), seq
    except ValueError:
        return None


def _resolve_one(
    locator: Payload, sources: dict[tuple[UUID, int], tuple[str, str]]
) -> Payload:
    key = _locator_of(locator)
    source = sources.get(key) if key is not None else None
    base: Payload = {
        "ref": locator["ref"],
        "conversation_id": str(locator["conversation_id"]),
        "seq": locator["seq"],
    }
    if source is None:
        return {**base, "title": None, "snippet": None, "source_deleted": True}
    title, content = source
    snippet = snippet_for_span(
        content, locator.get("span_start"), locator.get("span_end")
    )
    return {**base, "title": title, "snippet": snippet, "source_deleted": False}


async def resolve_citation_locators(
    session: AsyncSession, user_id: UUID, locators: Sequence[Payload]
) -> list[Payload]:
    """把单条消息的引用定位实时解析为标题与摘要（随源删除清除）。"""
    keys = [key for item in locators if (key := _locator_of(item)) is not None]
    if not locators:
        return []
    sources = await load_message_sources(session, user_id, list(set(keys)))
    return [_resolve_one(item, sources) for item in locators]


async def resolve_message_citations(
    session: AsyncSession, user_id: UUID, messages: Sequence[Message]
) -> dict[UUID, list[Payload]]:
    """批量实时解析一组消息的跨对话引用，忽略任何未核验字段。"""
    per_message: dict[UUID, list[Payload]] = {}
    keys: set[tuple[UUID, int]] = set()
    for message in messages:
        if message.role != MessageRole.ASSISTANT or not message.steps_json:
            continue
        locators = stored_citations_of(message.steps_json)
        if not locators:
            continue
        per_message[message.message_id] = locators
        for locator in locators:
            if (key := _locator_of(locator)) is not None:
                keys.add(key)
    if not per_message:
        return {}
    sources = await load_message_sources(session, user_id, list(keys))
    return {
        message_id: [_resolve_one(item, sources) for item in locators]
        for message_id, locators in per_message.items()
    }
