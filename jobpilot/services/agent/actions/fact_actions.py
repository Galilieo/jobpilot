"""Agent 改事实库草稿：导入简历、增删改草稿条目。自动执行，留下可撤销的记录。

事实库是依据检查的依据，编出来的经历一旦发布就会进简历。关口放在发布这一步
（见 fact_publish_actions）：草稿只有用户自己和发布看得到，Agent 可以直接改。
这里和页面接口调用同一批草稿服务（services/drafts.py），校验不另写一份。
不负责读取草稿（read_tools）和发布。
"""

import asyncio
import re
from collections import Counter
from copy import deepcopy
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, ValidationError
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jobpilot.db.conversations import (
    add_message,
    agent_input,
    fact_edit_revisions,
    find_tool_action,
    owned_agent_run,
    propose_action,
)
from jobpilot.db.models import (
    ActionStatus,
    AgentAction,
    AiRun,
    CriterionField,
    DegreeLevel,
    EducationStatus,
    FactDraft,
    FactKind,
    MessageRole,
    Responsibility,
    ResumeDocument,
)
from jobpilot.db.runs import ACTIVE_RUN_STATUSES
from jobpilot.services.agent.actions.generation import (
    child_run_id,
    record_generation_failure,
    source_text,
)
from jobpilot.services.agent.actions.resume_header_actions import requested_this_turn
from jobpilot.services.agent.arguments import ShortText
from jobpilot.services.agent.context.context import summarize_tool_call
from jobpilot.services.agent.types import (
    AgentDeps,
    Payload,
    ToolArgs,
    ToolContext,
    ToolError,
)
from jobpilot.services.facts import drafts, resume_import
from jobpilot.services.facts.drafts import (
    CannotConfirmError,
    DraftCriterion,
    DraftEducation,
    DraftItem,
    DraftRevisionConflictError,
    EducationChanges,
    FactChanges,
    ItemNotFoundError,
    NewEducation,
    NewFact,
    NothingToPublishError,
    VersionConflictError,
)
from jobpilot.services.facts.facts import ReviewReason
from jobpilot.services.facts.resume_import import MAX_RESUME_CHARS
from jobpilot.services.grounding import grounding_rules
from jobpilot.services.llm.llm_gateway import BudgetExhaustedError, DailyModelQuotaError
from jobpilot.services.llm.parsing import normalize_text

Operation = Literal[
    "add",
    "edit",
    "delete",
    "set_responsibility",
    "edit_criterion",
    "delete_criterion",
    "add_education",
    "edit_education",
    "delete_education",
]

# ---------- 导入简历 ----------


class ImportResumeArgs(ToolArgs):
    source: Literal["message"] | Annotated[int, Field(strict=True, ge=1)] = Field(
        description="message 指本轮消息正文，整数指从 1 开始的本轮附件序号"
    )
    first_line: ShortText | SkipJsonSchema[None] = Field(
        default=None,
        description="source 为 message 时必填：逐字引用简历的第一行（一般是姓名行）",
    )
    last_line: ShortText | SkipJsonSchema[None] = Field(
        default=None, description="source 为 message 时必填：逐字引用简历的最后一行"
    )
    filename: (
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
        ]
        | SkipJsonSchema[None]
    ) = Field(default=None, description="可选，展示用的文件名")


def _resume_in_message(body: str, args: ImportResumeArgs) -> str:
    """正文里简历前后常有请求语（「下面是我的简历：」），按首尾行只取简历本身。

    请求语存进原文会被当成简历内容：开头一行会变成定制简历页头的姓名行。
    """
    if args.first_line is None or args.last_line is None:
        raise ToolError(
            "正文导入需要 first_line 和 last_line，逐字引用简历的第一行和最后一行", 422
        )
    first, last = normalize_text(args.first_line), normalize_text(args.last_line)
    start = body.find(first)
    end = body.rfind(last)
    if start < 0 or end < start:
        raise ToolError(
            "first_line 或 last_line 不在本轮正文里，请逐字引用简历原文的首尾行", 422
        )
    return body[start : end + len(last)]


async def import_resume(context: ToolContext, args: ImportResumeArgs) -> Payload:
    """保存原文并拆分，与页面上传是同一个服务函数；会花一次模型调用，不出卡。"""
    agent = context.agent
    if args.source == "message" and context.message_used_as_jd:
        raise ToolError("本轮正文已经当作 JD 解析过，不能再当简历导入", 422)
    raw_text = normalize_text(await source_text(context, args.source))
    if args.source == "message":
        raw_text = _resume_in_message(raw_text, args)
    if not raw_text.strip():
        raise ToolError("简历内容为空")
    if len(raw_text) > MAX_RESUME_CHARS:
        raise ToolError(f"简历超过 {MAX_RESUME_CHARS} 字，请删减后再导入", 422)
    user_id, run_id = agent.user_id, child_run_id(context)
    # 原文和运行先提交，网关才能登记调用；子运行 ID 由这次调用决定，重放时不会重复导入。
    async with agent.sessions.begin() as session:
        if await session.get(AiRun, run_id) is not None:
            raise ToolError("这次导入已中断，请重新发起")
        doc = ResumeDocument(user_id=user_id, filename=args.filename, raw_text=raw_text)
        session.add(doc)
        session.add(AiRun(run_id=run_id, user_id=user_id, kind="parse_resume"))
        await session.flush()
        doc_id = doc.doc_id
    try:
        async with agent.sessions() as session:
            imported = await resume_import.import_resume(
                session,
                agent.sessions,
                user_id,
                run_id,
                client=agent.client,
                budget=context.budget,
                doc_id=doc_id,
                raw_text=raw_text,
            )
            await session.commit()
    except (
        resume_import.MODEL_ERRORS,
        asyncio.CancelledError,
        BudgetExhaustedError,
        DailyModelQuotaError,
    ) as error:
        await record_generation_failure(context, run_id, error)
        raise
    return _import_summary(imported)


def _import_summary(imported: resume_import.ResumeImport) -> Payload:
    """给模型的概览：拆了几条、几条要核对（按原因计数）、哪几段经历要问职责归属。"""
    reasons: Counter[str] = Counter(
        reason.value
        for item in (*imported.items, *imported.criteria, *imported.education)
        for reason in item.review_reasons
    )
    return {
        "status": "imported",
        "doc_id": str(imported.doc_id),
        "run_id": str(imported.run_id),
        "extracted": len(imported.items),
        "criteria": len(imported.criteria),
        "education": len(imported.education),
        "needs_review": dict(sorted(reasons.items())),
        "responsibility_questions": list(
            dict.fromkeys(
                item.experience
                for item in imported.items
                if ReviewReason.RESPONSIBILITY_UNSTATED in item.review_reasons
            )
        ),
        "revision": imported.revision,
    }


# ---------- 改草稿：自动执行，可撤销 ----------


class EditFactDraftArgs(ToolArgs):
    operation: Operation
    expected_revision: int = Field(
        ge=0,
        description="草稿修订号，用 read_fact_draft 或 import_resume 返回的 revision",
    )
    lineage_id: UUID | SkipJsonSchema[None] = Field(
        default=None, description="事实条目的 ID（edit、delete 用）"
    )
    quote: ShortText | SkipJsonSchema[None] = Field(
        default=None,
        description="新增、改写事实或直接回答职责时，逐字引用本轮用户正文里的原话",
    )
    experience: str | SkipJsonSchema[None] = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="所属经历的全名；set_responsibility 用它指定要回答的经历",
    )
    kind: FactKind | SkipJsonSchema[None] = None
    responsibility: Responsibility | SkipJsonSchema[None] = Field(
        default=None,
        description=(
            "edit 修改职责时填写。add 可省略，程序从 quote 识别，"
            "不明确时暂记参与并标为待核对。"
            "set_responsibility 以提问卡回答或正文原话为准"
        ),
    )
    text: str | SkipJsonSchema[None] = Field(
        default=None, min_length=1, max_length=500, description="事实正文"
    )
    confirmed: bool | SkipJsonSchema[None] = Field(
        default=None, description="确认（true）或取消确认（false）这一条"
    )
    field: CriterionField | SkipJsonSchema[None] = Field(
        default=None, description="求职条件的字段名"
    )
    int_value: int | SkipJsonSchema[None] = None
    text_value: str | SkipJsonSchema[None] = Field(default=None, max_length=200)
    list_value: list[str] | SkipJsonSchema[None] = None
    education_id: UUID | SkipJsonSchema[None] = Field(
        default=None, description="教育经历的 ID（edit_education、delete_education 用）"
    )
    school: str | SkipJsonSchema[None] = Field(
        default=None, min_length=1, max_length=200
    )
    major: str | SkipJsonSchema[None] = Field(default=None, max_length=200)
    degree: DegreeLevel | SkipJsonSchema[None] = None
    status: EducationStatus | SkipJsonSchema[None] = None
    start_text: str | SkipJsonSchema[None] = Field(default=None, max_length=60)
    end_text: str | SkipJsonSchema[None] = Field(default=None, max_length=60)


class DraftSnapshot(BaseModel):
    """一次草稿操作或发布之前的草稿全貌，撤销时原样写回。"""

    base_fact_set_id: UUID | None
    revision: int
    items: list[dict[str, Any]] = Field(default_factory=list)
    criteria: list[dict[str, Any]] = Field(default_factory=list)
    education: list[dict[str, Any]] = Field(default_factory=list)


class DraftUndo(BaseModel):
    applied_revision: int
    snapshot: DraftSnapshot


def snapshot_of(draft: FactDraft | None) -> Payload:
    """操作前没有草稿行时记成空的，撤销时写回一份空草稿。"""
    if draft is None:
        return DraftSnapshot(base_fact_set_id=None, revision=0).model_dump(mode="json")
    return DraftSnapshot(
        base_fact_set_id=draft.base_fact_set_id,
        revision=draft.revision,
        items=deepcopy(draft.items_json),
        criteria=deepcopy(draft.criteria_json),
        education=deepcopy(draft.education_json),
    ).model_dump(mode="json")


def draft_error(error: drafts.DraftError, subject: str) -> ToolError:
    """草稿服务的拒绝原因换成回给模型的说法；状态码和页面接口一致。"""
    if isinstance(error, ItemNotFoundError):
        return ToolError(f"{subject}不存在", 404)
    if isinstance(error, DraftRevisionConflictError):
        return ToolError("草稿已在别处更新，请用 read_fact_draft 重新读取", 409)
    if isinstance(error, VersionConflictError):
        return ToolError("事实库已在别处发布了新版本，请重新读取后再发布", 409)
    if isinstance(error, CannotConfirmError):
        return ToolError("原文校验没有通过，这一条不能确认生效；请改写或删除", 422)
    if isinstance(error, NothingToPublishError):
        return ToolError("没有已确认或删除的改动", 422)
    return ToolError(str(error), 422)


def _subject(args: EditFactDraftArgs) -> str:
    if "education" in args.operation:
        return "这段教育经历"
    if "criterion" in args.operation:
        return "这项求职条件"
    return "这条事实"


def _needs_quote(args: EditFactDraftArgs) -> bool:
    return args.operation == "add" or (
        args.operation == "edit"
        and (
            args.text is not None
            or (args.responsibility is not None and args.quote is not None)
        )
    )


async def edit_fact_draft(context: ToolContext, args: EditFactDraftArgs) -> Payload:
    """自动执行并留下可撤销的记录；页面接口能做的草稿操作这里都能做。"""
    async with context.agent.sessions.begin() as session:
        try:
            return await _apply_edit(session, context, args)
        except drafts.DraftError as error:
            raise draft_error(error, _subject(args)) from None


async def _apply_edit(
    session: AsyncSession, context: ToolContext, args: EditFactDraftArgs
) -> Payload:
    agent, call = context.agent, context.call
    run = await owned_agent_run(
        agent.user_id, session, agent.conversation_id, agent.run_id, lock=True
    )
    if run is None or run.status not in ACTIVE_RUN_STATUSES:
        raise ToolError("对话运行已结束", 409)
    prior = await find_tool_action(session, agent.user_id, run.run_id, call["key"])
    if prior is not None:
        return prior.result_json or {"status": 409, "error": "这次草稿修改已失效"}
    user_id = agent.user_id
    draft = await drafts.lock_draft(session, user_id)
    revision = await _editable_revision(session, run, draft, args.expected_revision)
    snapshot = snapshot_of(draft)
    await _validate_fact_quote(session, context, args)
    result = await _operate(session, context, args, revision)
    revision = await drafts.read_revision(session, user_id)
    action = await propose_action(
        session, run, call["name"], call["key"], args.model_dump(mode="json")
    )
    action.status = ActionStatus.EXECUTED
    action.decided_at = func.now()
    action.undo_json = {
        "record_type": "fact_draft",
        "applied_revision": revision,
        "snapshot": snapshot,
    }
    action.result_json = {
        **result,
        "status": "changed",
        "revision": revision,
        "action_id": str(action.action_id),
    }
    # 和改动在同一个事务里落库，恢复对话重放这次调用时读到的是已提交的结果。
    await add_message(
        session,
        run,
        MessageRole.TOOL,
        "tool:" + call["key"],
        "",
        steps=[summarize_tool_call(call, action.result_json)],
    )
    return action.result_json


async def _editable_revision(
    session: AsyncSession, run: AiRun, draft: FactDraft, expected: int
) -> int:
    """持有草稿行锁时，核对过期修订号能否推进到当前。"""
    current = draft.revision
    if expected == current:
        return current
    if expected < current:
        revisions = await fact_edit_revisions(
            session, run.user_id, run.run_id, expected, current
        )
        # 查询已限制区间，去重后的数量相等才说明没有缺失的修订。
        if len(revisions) == current - expected:
            return current
    raise DraftRevisionConflictError(current)


async def _validate_fact_quote(
    session: AsyncSession, context: ToolContext, args: EditFactDraftArgs
) -> None:
    """核对新增、改写或修改职责时用到的正文引文。"""
    if not _needs_quote(args):
        return
    # 原话只认本轮正文：附件可能是 JD，JD 里的要求不能变成用户的经历。
    if context.message_used_as_jd:
        raise ToolError("本轮正文已经当作 JD 解析过，不能作为事实的依据", 422)
    message = await agent_input(context.agent.user_id, session, context.agent.run_id)
    if (
        message is None
        or args.quote is None
        or not requested_this_turn(message, args.quote)
    ):
        raise ToolError("新增或改写事实必须带 quote，逐字引用本轮用户正文里的原话", 422)


async def _operate(
    session: AsyncSession,
    context: ToolContext,
    args: EditFactDraftArgs,
    revision: int,
) -> Payload:
    """按操作调用对应的草稿服务，传入持锁核对过的修订号。"""
    db, user_id = session, context.agent.user_id
    match args.operation:
        case "add" | "edit":
            return await _write_fact(session, context, args, revision)
        case "delete":
            lineage_id = _required(
                args.lineage_id, "delete 需要事实条目的 ID（lineage_id）"
            )
            await drafts.delete_fact(
                db, user_id, lineage_id, expected_revision=revision
            )
            return {"operation": "delete", "lineage_id": str(lineage_id)}
        case "set_responsibility":
            return await _set_responsibility(session, context, args, revision)
        case "edit_criterion" | "delete_criterion":
            field = _required(args.field, "求职条件需要字段名（field）")
            item = await drafts.edit_criterion(
                db,
                user_id,
                field,
                int_value=args.int_value,
                text_value=args.text_value,
                list_value=args.list_value,
                confirmed=args.confirmed,
                delete=args.operation == "delete_criterion",
                expected_revision=revision,
            )
            result: Payload = {"operation": args.operation, "field": field}
            if item is not None:
                result.update(
                    int_value=item.int_value,
                    text_value=item.text_value,
                    list_value=item.list_value,
                    criterion_status=item.status,
                )
            return result
        case "add_education":
            education = _validated(
                NewEducation,
                _education_fields(args),
                "补充教育经历需要 school、degree、status",
            )
            item = await drafts.add_user_education(
                db,
                user_id,
                school=education.school,
                major=education.major,
                degree=education.degree,
                status=education.status,
                start_text=education.start_text,
                end_text=education.end_text,
                expected_revision=revision,
            )
            return _education_result("add_education", item)
        case "edit_education":
            # 没给的字段保持不变。显式传 null 会把字段清空，所以只带上给了值的。
            given = {
                key: value
                for key, value in _education_fields(args).items()
                if value is not None
            }
            item = await drafts.edit_education(
                db,
                user_id,
                _required(args.education_id, "edit_education 需要教育经历的 ID"),
                EducationChanges(**given, confirmed=args.confirmed),
                expected_revision=revision,
            )
            return {
                **_education_result("edit_education", item),
                "education_status": item.draft_status,
            }
        case "delete_education":
            education_id = _required(
                args.education_id, "delete_education 需要教育经历的 ID"
            )
            await drafts.delete_education(
                db, user_id, education_id, expected_revision=revision
            )
            return {"operation": "delete_education", "education_id": str(education_id)}


def _validated[Model: BaseModel](
    model: type[Model], data: dict[str, Any], hint: str
) -> Model:
    """用页面接口同一个输入模型校验；缺字段时回给模型说明，不当成模型输出故障。"""
    try:
        return model.model_validate(data)
    except ValidationError:
        raise ToolError(hint, 422) from None


def _required(value: Any, hint: str) -> Any:
    if value is None:
        raise ToolError(hint, 422)
    return value


async def _write_fact(
    session: AsyncSession, context: ToolContext, args: EditFactDraftArgs, revision: int
) -> Payload:
    """新增或编辑单条事实。职责只认用户的说法：本轮正文原话，编辑时也认本轮提问卡的回答。"""
    user_id = context.agent.user_id
    stated = _responsibility_in(args.quote) if args.quote else None
    if args.operation == "add":
        fact = _validated(
            NewFact,
            {
                "experience": args.experience,
                "kind": args.kind,
                "responsibility": stated or Responsibility.PARTICIPATE,
                "text": args.text,
            },
            "新增事实需要 experience、kind、text",
        )
        item = await drafts.add_user_fact(
            session,
            user_id,
            experience=fact.experience,
            kind=fact.kind,
            responsibility=fact.responsibility,
            text=fact.text,
            require_responsibility_review=stated is None,
        )
    else:
        lineage_id = _required(args.lineage_id, "edit 需要事实条目的 ID（lineage_id）")
        if args.responsibility is not None and stated is None:
            stated = await _card_answer_for_fact(session, context.agent, lineage_id)
        item = await drafts.edit_fact(
            session,
            user_id,
            lineage_id,
            FactChanges(
                text=args.text,
                kind=args.kind,
                responsibility=(stated or args.responsibility)
                if args.responsibility is not None
                else None,
                confirmed=args.confirmed,
            ),
            expected_revision=revision,
            require_responsibility_review=args.responsibility is not None
            and stated is None,
        )
    return _fact_result(args.operation, item)


async def _card_answer_for_fact(
    session: AsyncSession, agent: AgentDeps, lineage_id: UUID
) -> Responsibility | None:
    """新增时没说职责、随后在卡上问了：问题点出这条所属的经历，回答才算数。"""
    experience = await drafts.fact_experience(session, agent.user_id, lineage_id)
    if experience is None:
        return None  # 条目不存在，交给 edit_fact 报 404
    _, level = await _card_responsibility(session, agent, experience)
    return level


def _fact_result(operation: str, item: DraftItem) -> Payload:
    return {
        "operation": operation,
        "lineage_id": str(item.lineage_id),
        "experience": item.experience,
        "text": item.text,
        "fact_status": item.status,
        "review_reasons": item.review_reasons,
    }


def _education_fields(args: EditFactDraftArgs) -> dict[str, Any]:
    return {
        "school": args.school,
        "major": args.major,
        "degree": args.degree,
        "status": args.status,
        "start_text": args.start_text,
        "end_text": args.end_text,
    }


def _education_result(operation: str, item: DraftEducation) -> Payload:
    return {
        "operation": operation,
        "education_id": str(item.education_id),
        "school": item.school,
    }


# 否定只作用到它后面的角色词，「不负责，只是参与」只算参与。
_NEGATED_ROLE_PREFIX = re.compile(
    r"(?:不|没|非|别|不算|不是|没有|并非)[^，。,；;\s]{0,3}$"
)


def _responsibility_levels(answer: str) -> set[Responsibility]:
    """只取没有被否定的角色词，同一位置匹配最长的词。"""
    rules = grounding_rules.default_rules()
    levels = set()
    previous_end = 0
    for match in rules.role_pattern.finditer(answer):
        if not _NEGATED_ROLE_PREFIX.search(answer[previous_end : match.start()]):
            levels.add(rules.role_levels[match.group()])
        previous_end = match.end()
    return levels


def _responsibility_in(answer: str) -> Responsibility | None:
    """只有恰好一种职责程度时，才把回答视为明确。"""
    levels = _responsibility_levels(answer)
    return levels.pop() if len(levels) == 1 else None


async def _card_responsibility(
    session: AsyncSession, agent: AgentDeps, experience: str
) -> tuple[bool, Responsibility | None]:
    """返回本轮是否已经提问、匹配经历名的卡片答案是否明确。"""
    results = (
        await session.scalars(
            select(AgentAction.result_json).where(
                AgentAction.user_id == agent.user_id,
                AgentAction.run_id == agent.run_id,
                AgentAction.tool == "ask_user",
            )
        )
    ).all()
    levels = {
        level
        for result in results
        for answer in ((result or {}).get("answers") or {}).values()
        if experience in str(answer.get("question", ""))
        for level in _responsibility_levels(str(answer.get("answer", "")))
    }
    return bool(results), levels.pop() if len(levels) == 1 else None


async def _answered_responsibility(
    session: AsyncSession,
    context: ToolContext,
    args: EditFactDraftArgs,
    experience: str,
) -> Responsibility:
    """优先采用本轮提问卡的明确回答，其次采用逐字引用的本轮用户正文。"""
    agent = context.agent
    asked, level = await _card_responsibility(session, agent, experience)
    if level is not None:
        return level
    if args.quote is not None and not context.message_used_as_jd:
        message = await agent_input(agent.user_id, session, agent.run_id)
        if requested_this_turn(message, args.quote):
            if level := _responsibility_in(args.quote):
                return level
    if asked:
        raise ToolError(
            "用户还没有明确回答这段经历的职责程度，这一轮不能再问。"
            "请用户直接在消息里说主导、负责还是参与，下一轮用 quote 逐字引用",
            422,
        )
    if args.quote is not None:
        raise ToolError(
            "quote 必须逐字引用本轮用户正文，且只表达一种明确的职责程度", 422
        )
    raise ToolError(
        f"先用 ask_user 问用户：「{experience}」里没写明职责的工作，"
        "是他主导、负责还是参与；问题里要带上这段经历的全名",
        422,
    )


async def _set_responsibility(
    session: AsyncSession, context: ToolContext, args: EditFactDraftArgs, revision: int
) -> Payload:
    """把用户答复写入该经历尚待回答职责的条目。"""
    experience = (args.experience or "").strip()
    if not experience:
        raise ToolError("set_responsibility 需要经历的全名（experience）", 422)
    user_id = context.agent.user_id
    level = await _answered_responsibility(session, context, args, experience)
    changed = await drafts.set_responsibility(
        session,
        user_id,
        experience=experience,
        responsibility=level,
        expected_revision=revision,
    )
    if changed == 0:
        draft = await drafts.lock_draft(session, user_id)
        pending = sorted(
            {
                item.experience
                for item in drafts.items_of(draft)
                if drafts.needs_responsibility_answer(item)
            }
        )
        names = "、".join(pending) or "无"
        raise ToolError(
            f"「{experience}」没有待回答职责的条目。有待回答的经历：{names}", 422
        )
    return {
        "operation": "set_responsibility",
        "experience": experience,
        "responsibility": level,
        "changed": changed,
    }


async def undo_fact_draft(
    session: AsyncSession, action: AgentAction, undo: Payload
) -> Payload:
    """把草稿恢复到这次操作之前；之后草稿又被改过（修订号变了）就拒绝。"""
    saved = DraftUndo.model_validate(undo)
    draft = await drafts.lock_draft(session, action.user_id)
    # 草稿之后在页面上又改过或发布过，就不覆盖用户的新内容。
    if draft.revision != saved.applied_revision:
        raise ToolError("草稿已在别处修改，无法撤销", 409)
    snapshot = saved.snapshot
    drafts.save_draft(
        draft,
        items=[DraftItem.model_validate(item) for item in snapshot.items],
        criteria=[DraftCriterion.model_validate(item) for item in snapshot.criteria],
        educations=[DraftEducation.model_validate(item) for item in snapshot.education],
    )
    return {"revision": draft.revision}
