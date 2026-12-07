"""Agent 发布事实库：出卡列出这次要生效的全部改动，确认后发布，可撤销。

发布是事实库唯一的关口。卡片按经历分组，列出相对当前已发布版本的新增、修改（前后对照）
和删除，每条带出处原文；求职条件、教育的改动也在同一张卡上。没有核对原因的条目默认勾选，
带原因的由用户逐条勾选才生效；原文校验没通过、职责还没回答的不能勾。
撤销的做法是再发布一个内容等于上一版的新版本，并把草稿恢复到发布之前，不改表结构。
不负责改草稿（fact_actions）；确认条目和发布都调用页面用的草稿服务。
"""

from collections.abc import Callable
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.models import (
    AgentAction,
    CriterionField,
    DegreeLevel,
    EducationStatus,
    FactDraft,
    FactKind,
    FactSet,
    FactSource,
    Responsibility,
    SectionKind,
)
from jobpilot.services.agent.actions.fact_actions import (
    DraftSnapshot,
    draft_error,
    snapshot_of,
)
from jobpilot.services.agent.types import (
    DecisionIn,
    Payload,
    ToolArgs,
    ToolContext,
    ToolError,
)
from jobpilot.services.facts import drafts
from jobpilot.services.facts.drafts import (
    DraftCriterion,
    DraftEducation,
    DraftItem,
    EducationChanges,
)
from jobpilot.services.facts.facts import ReviewReason

Change = Literal["add", "edit", "delete"]
_LOCKED_HINT = "勾选了不能生效的条目：原文校验没通过或职责还没回答的，要先处理"


class PublishFactsArgs(ToolArgs):
    expected_revision: int = Field(
        ge=0, description="草稿修订号，用 read_fact_draft 返回的 revision"
    )


class FactChange(BaseModel):
    """卡片上的一条事实：相对当前已发布版本是新增、修改还是删除。"""

    lineage_id: UUID
    change: Change
    kind: FactKind
    responsibility: Responsibility
    text: str
    before: str | None = None  # 修改前的正文
    source: FactSource
    source_quote: str | None = None
    review_reasons: list[ReviewReason]
    selectable: bool  # 能不能勾选生效
    default_checked: bool


class FactGroup(BaseModel):
    experience: str
    section: SectionKind | None
    items: list[FactChange]


class EntryChange(BaseModel):
    """求职条件、教育在卡片上的共同部分。"""

    change: Change
    before: dict[str, Any] | None = None
    source: FactSource
    source_quote: str | None = None
    review_reasons: list[ReviewReason]
    selectable: bool
    default_checked: bool


class CriterionChange(EntryChange):
    field: CriterionField
    int_value: int | None = None
    text_value: str | None = None
    list_value: list[str] | None = None


class EducationChange(EntryChange):
    education_id: UUID
    school: str
    major: str | None = None
    degree: DegreeLevel
    status: EducationStatus | None = None
    start_text: str | None = None
    end_text: str | None = None


class PublishCard(BaseModel):
    """发布卡片：这次要生效的全部改动；没列出的条目沿用当前版本。"""

    base_fact_set_id: UUID | None  # 出卡时的最新版本；第一次发布时为空
    base_version: int | None
    expected_revision: int
    groups: list[FactGroup]
    criteria: list[CriterionChange]
    education: list[EducationChange]
    kept: int  # 内容没变、沿用当前版本的事实条数

    def selectable_keys(self) -> set[str]:
        """能勾选生效的条目：事实和教育用 ID，求职条件用字段名。"""
        keys = {
            str(item.lineage_id)
            for group in self.groups
            for item in group.items
            if item.selectable
        }
        keys |= {item.field.value for item in self.criteria if item.selectable}
        keys |= {str(item.education_id) for item in self.education if item.selectable}
        return keys


class PublishUndo(BaseModel):
    previous_version_id: UUID | None
    applied_version_id: UUID
    applied_revision: int
    snapshot: DraftSnapshot


# ---------- 出卡 ----------


def _defaults(item: Any, change: Change) -> tuple[bool, bool]:
    """(能不能勾选, 默认勾不勾)。

    没有核对原因的条目默认勾选，和 confirm_clean 只确认无原因条目是同一条规则；
    带原因的要用户逐条勾选才生效；删除是草稿里明确标出的状态，默认勾选。
    """
    return drafts.can_take_effect(item), change == "delete" or not item.review_reasons


def _unchanged(item: Any, row: Any, status: Any, copy: Callable[..., Any]) -> bool:
    """草稿条目和已发布的那一条内容相同：只是被复制进草稿，没有改动。"""
    return copy(row, status).model_dump(exclude={"review_reasons"}) == item.model_dump(
        exclude={"review_reasons"}
    )


def _change_of(
    item: Any, status: drafts.ItemStatus, current: Any, copy: Callable[..., Any]
) -> Change | None:
    if status is drafts.ItemStatus.DELETED:
        return "delete"
    if current is None:
        return "add"
    return None if _unchanged(item, current, status, copy) else "edit"


def _entry(item: Any, change: Change, before: dict[str, Any] | None) -> dict[str, Any]:
    selectable, default = _defaults(item, change)
    return {
        "change": change,
        "before": before,
        "source": item.source,
        "source_quote": item.source_quote,
        "review_reasons": item.review_reasons,
        "selectable": selectable,
        "default_checked": default,
    }


def _criterion_values(row: Any) -> dict[str, Any]:
    return {
        "int_value": row.int_value,
        "text_value": row.text_value,
        "list_value": row.list_value,
    }


def _education_values(row: Any) -> dict[str, Any]:
    return {
        key: getattr(row, key)
        for key in ("school", "major", "degree", "status", "start_text", "end_text")
    }


async def build_publish_card(
    db: AsyncSession, user_id: UUID, draft: FactDraft, latest: FactSet | None
) -> PublishCard:
    """按当前已发布版本算出草稿里的改动：事实按经历分组，求职条件和教育各列一行。"""
    facts = {fact.lineage_id: fact for fact in await drafts.facts_of(db, latest)}
    groups: dict[str, FactGroup] = {}
    kept = 0
    for item in drafts.items_of(draft):
        current = facts.get(item.lineage_id)
        change = _change_of(item, item.status, current, drafts.DraftItem.from_published)
        if change is None:
            kept += 1  # 内容没变：沿用当前版本
            continue
        group = groups.setdefault(
            item.experience,
            FactGroup(experience=item.experience, section=item.section, items=[]),
        )
        group.items.append(
            FactChange(
                lineage_id=item.lineage_id,
                kind=item.kind,
                responsibility=item.responsibility,
                text=item.text,
                **_entry(item, change, current.text if change == "edit" else None),
            )
        )

    criteria_rows = {
        CriterionField(row.field): row for row in await drafts.criteria_of(db, latest)
    }
    criteria = []
    for item in drafts.draft_criteria_of(draft):
        current = criteria_rows.get(item.field)
        change = _change_of(
            item, item.status, current, drafts.DraftCriterion.from_published
        )
        if change is not None:
            criteria.append(
                CriterionChange(
                    field=item.field,
                    int_value=item.int_value,
                    text_value=item.text_value,
                    list_value=item.list_value,
                    **_entry(
                        item,
                        change,
                        _criterion_values(current) if change == "edit" else None,
                    ),
                )
            )

    education_rows = {
        row.education_id: row for row in await drafts.educations_of(db, latest)
    }
    education = []
    for item in drafts.draft_educations_of(draft):
        current = education_rows.get(item.education_id)
        change = _change_of(
            item, item.draft_status, current, drafts.DraftEducation.from_published
        )
        if change is not None:
            education.append(
                EducationChange(
                    education_id=item.education_id,
                    school=item.school,
                    major=item.major,
                    degree=item.degree,
                    status=item.status,
                    start_text=item.start_text,
                    end_text=item.end_text,
                    **_entry(
                        item,
                        change,
                        _education_values(current) if change == "edit" else None,
                    ),
                )
            )
    return PublishCard(
        base_fact_set_id=latest.fact_set_id if latest else None,
        base_version=latest.version if latest else None,
        expected_revision=draft.revision,
        groups=list(groups.values()),
        criteria=criteria,
        education=education,
        kept=kept,
    )


async def prepare_publish(context: ToolContext, args: PublishFactsArgs) -> Payload:
    """出卡前核对修订号，按当前已发布版本算出这次要生效的改动。"""
    user_id = context.agent.user_id
    async with context.agent.sessions() as session:
        draft = await drafts.read_draft(session, user_id)
        if draft is None or draft.revision != args.expected_revision:
            raise ToolError("草稿已在别处更新，请用 read_fact_draft 重新读取", 409)
        card = await build_publish_card(
            session, user_id, draft, await drafts.latest_fact_set(session, user_id)
        )
    if not (card.groups or card.criteria or card.education):
        raise ToolError("草稿里没有可发布的改动", 422)
    return card.model_dump(mode="json")


def validate_publish_decision(body: DecisionIn, action: AgentAction) -> None:
    """发布卡确认时要带上勾选的条目，而且只能勾卡片上能生效的。"""
    if body.item_ids is None:
        raise ToolError("请提交这张卡上勾选生效的条目")
    card = PublishCard.model_validate(action.args_json)
    if not set(body.item_ids) <= card.selectable_keys():
        raise ToolError(_LOCKED_HINT)


# ---------- 确认后执行与撤销 ----------


async def apply_publish(
    session: AsyncSession, action: AgentAction
) -> tuple[Payload, Payload]:
    """按勾选结果确认草稿条目（走页面确认用的同一批函数），再发布新版本。"""
    card = PublishCard.model_validate(action.args_json)
    selected = set((action.decision_json or {}).get("item_ids") or [])
    if not selected <= card.selectable_keys():
        raise ToolError(_LOCKED_HINT)
    user_id = action.user_id
    try:
        draft = await drafts.require_revision(session, user_id, card.expected_revision)
        snapshot = DraftSnapshot.model_validate(snapshot_of(draft))
        await _select(session, user_id, card, selected)
        new_set = await drafts.publish_draft(session, user_id, card.base_fact_set_id)
    except drafts.DraftError as error:
        raise draft_error(error, "条目") from None
    facts = await drafts.facts_in(session, user_id, new_set.fact_set_id)
    undo = PublishUndo(
        previous_version_id=card.base_fact_set_id,
        applied_version_id=new_set.fact_set_id,
        applied_revision=draft.revision,
        snapshot=snapshot,
    )
    result = {
        "fact_set_id": str(new_set.fact_set_id),
        "version": new_set.version,
        "facts": len(facts),
        "revision": draft.revision,
    }
    return result, undo.model_dump(mode="json")


async def _select(
    db: AsyncSession, user_id: UUID, card: PublishCard, selected: set[str]
) -> None:
    """勾选的确认生效；没勾的在这次发布里不生效，回到待确认。勾选的删除保持删除。"""
    for group in card.groups:
        for entry in group.items:
            checked = str(entry.lineage_id) in selected
            if entry.change == "delete" and checked:
                continue
            await drafts.edit_fact(
                db, user_id, entry.lineage_id, drafts.FactChanges(confirmed=checked)
            )
    for entry in card.criteria:
        checked = entry.field.value in selected
        if not (entry.change == "delete" and checked):
            await drafts.edit_criterion(db, user_id, entry.field, confirmed=checked)
    for entry in card.education:
        checked = str(entry.education_id) in selected
        if not (entry.change == "delete" and checked):
            await drafts.edit_education(
                db,
                user_id,
                entry.education_id,
                EducationChanges(confirmed=checked),
            )


async def undo_publish(
    session: AsyncSession, action: AgentAction, undo: Payload
) -> Payload:
    """撤销发布：再发布一个内容等于上一版的新版本，草稿恢复到发布之前。

    之后又发布过，或草稿又被改过（修订号变了），就不覆盖，拒绝撤销。
    """
    saved = PublishUndo.model_validate(undo)
    user_id = action.user_id
    draft = await drafts.lock_draft(session, user_id)
    latest = await drafts.latest_fact_set(session, user_id)
    if latest is None or latest.fact_set_id != saved.applied_version_id:
        raise ToolError("事实库之后又发布过新版本，无法撤销这次发布", 409)
    if draft.revision != saved.applied_revision:
        raise ToolError("草稿已在别处修改，无法撤销这次发布", 409)
    revert = await _revert_sets(session, user_id, saved)
    left = _pending_of(draft)
    for name, entries in revert.items():
        # 发布后留在草稿里的待确认条目原样带回；和回退内容是同一条的没法两全，拒绝。
        keys = {_key_of(item) for item in entries}
        if any(_key_of(item) in keys for item in left[name]):
            raise ToolError("草稿里有待确认的修改和这次撤销冲突，无法撤销", 409)
    drafts.save_draft(draft, **{name: [*revert[name], *left[name]] for name in revert})
    await drafts.publish_draft(session, user_id, saved.applied_version_id)
    # 版本的内容回到上一版之后，草稿也恢复到发布之前的样子（包括当时待确认的条目）。
    snapshot = saved.snapshot
    drafts.save_draft(
        draft,
        items=[DraftItem.model_validate(item) for item in snapshot.items],
        criteria=[DraftCriterion.model_validate(item) for item in snapshot.criteria],
        educations=[DraftEducation.model_validate(item) for item in snapshot.education],
    )
    latest = await drafts.latest_fact_set(session, user_id)
    return {"fact_set_id": str(latest.fact_set_id), "version": latest.version}


async def _revert_sets(
    session: AsyncSession, user_id: UUID, saved: PublishUndo
) -> dict[str, list[Any]]:
    """让下一版的内容等于上一版：上一版有的按上一版确认，这次发布多出来的标记删除。"""
    previous, applied = saved.previous_version_id, saved.applied_version_id
    parts = (
        ("items", drafts.facts_in, drafts.DraftItem.from_published, "lineage_id"),
        (
            "criteria",
            drafts.criteria_in,
            drafts.DraftCriterion.from_published,
            "field",
        ),
        (
            "educations",
            drafts.educations_in,
            drafts.DraftEducation.from_published,
            "education_id",
        ),
    )
    revert: dict[str, list[Any]] = {}
    for name, load, copy, key in parts:
        target = await load(session, user_id, previous) if previous else []
        current = await load(session, user_id, applied)
        wanted = {_key(row, key) for row in target}
        revert[name] = [copy(row, drafts.ItemStatus.CONFIRMED) for row in target] + [
            copy(row, drafts.ItemStatus.DELETED)
            for row in current
            if _key(row, key) not in wanted
        ]
    return revert


def _pending_of(draft: FactDraft) -> dict[str, list[Any]]:
    """草稿里还待确认的条目。"""
    return {
        "items": [
            item
            for item in drafts.items_of(draft)
            if item.status is drafts.ItemStatus.PENDING
        ],
        "criteria": [
            item
            for item in drafts.draft_criteria_of(draft)
            if item.status is drafts.ItemStatus.PENDING
        ],
        "educations": [
            item
            for item in drafts.draft_educations_of(draft)
            if item.draft_status is drafts.ItemStatus.PENDING
        ],
    }


def _key(row: Any, attribute: str) -> Any:
    """求职条件的字段在已发布的行上是字符串，在草稿里是枚举，统一成枚举再比较。"""
    value = getattr(row, attribute)
    return CriterionField(value) if attribute == "field" else value


def _key_of(item: Any) -> Any:
    if isinstance(item, DraftItem):
        return item.lineage_id
    return item.field if isinstance(item, DraftCriterion) else item.education_id
