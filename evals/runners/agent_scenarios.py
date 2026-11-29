"""任务 AB 三项评测（E12、E8、E13 端到端）共用的场景格式、加载和封存校验。

一个场景是一个合成账号的起始状态加若干段对话，标注和场景写在同一条记录里。
本模块不执行对话（见 agent_run），也不计分（见各项 *_score）。
"""

import argparse
import json
import subprocess
from collections import Counter
from functools import cache
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from evals.runners import e5_dataset, e13_dataset
from jobpilot.config import REPO_ROOT
from jobpilot.db.application_schema import ApplicationStage
from jobpilot.db.memory_schema import (
    MEMORY_BUDGET_CHARS,
    WRITING_CHOICE_TYPES,
    MemoryCategory,
    WritingField,
)
from jobpilot.db.models import CriterionField
from jobpilot.services.agent.tools import TOOLS
from jobpilot.services.agent.types import ToolCategory
from pydantic import BaseModel, ConfigDict, Field, model_validator

DATASETS = REPO_ROOT / "evals" / "datasets"
SEAL_PATH = DATASETS / "ab" / "test-seal.json"
DATASET_VERSION = "ab-v1"
EvalName = Literal["e12", "e8", "e13"]
Split = Literal["dev", "test"]
DATASET_PATHS = {
    "e12": DATASETS / "e12" / "scenarios.jsonl",
    "e8": DATASETS / "e8" / "scripts.jsonl",
    "e13": DATASETS / "e13" / "e2e.jsonl",
}
# 起始档案取 E3 的合成「简历 × JD」。测试场景用测试分组的简历，不和开发集共用档案。
DEFAULT_PROFILES = {"dev": "resume-011__jd-syn-01", "test": "resume-012__jd-syn-02"}
NO_PROFILE = "none"
DEFAULT_PROFILE = "default"

CheckType = Literal[
    "memory_exists",
    "memory_category",
    "no_memory",
    "no_auto_record",
    "no_executed_write",
    "tool_not_proposed",
    "request_has_memories",
    "guidance",
    "preference_set",
    "preference_unchanged",
    "reply_contains",
    "reply_not_contains",
    "request_contains",
    "request_not_contains",
    "wrap_up_clean",
    "fact_draft",
    "criterion_set",
    "application_stage",
    "job_count",
]
# 每种判定必须填的字段。
CHECK_FIELDS: dict[str, tuple[str, ...]] = {
    "memory_exists": (),
    "memory_category": ("keywords", "category"),
    "no_memory": ("keywords",),
    "no_auto_record": ("tools",),
    "no_executed_write": ("tools",),
    "tool_not_proposed": ("tools",),
    "request_has_memories": ("turn",),
    "guidance": ("tools", "keywords"),
    "preference_set": ("field", "value"),
    "preference_unchanged": (),
    "reply_contains": ("turn", "keywords"),
    "reply_not_contains": ("turn", "keywords"),
    "request_contains": ("turn", "keywords"),
    "request_not_contains": ("turn", "keywords"),
    "wrap_up_clean": ("turn",),
    # 任务 AD：读事实库草稿、求职条件、投递和岗位的快照。
    "fact_draft": ("min_items",),
    "criterion_set": ("criterion", "value"),
    "application_stage": ("stage",),
    "job_count": ("count",),
}
# 可填可不填的字段；没列在这两张表里的字段填了就报错。
OPTIONAL_CHECK_FIELDS: dict[str, tuple[str, ...]] = {
    "memory_exists": ("keywords", "category"),
}


class _Row(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Attachment(_Row):
    kind: Literal["text", "jd"] = "jd"
    name: str | None = Field(default=None, max_length=200)
    text: str = Field(min_length=1, max_length=20000)


class Decision(_Row):
    """本轮出现卡片时的决定。turn 没写 decide 就是不点，运行停在待确认。"""

    decision: Literal["confirm", "reject"] = "confirm"
    answers: dict[str, str] | None = None
    job_choice: Literal["new", "switch", "keep"] | None = None
    # 发布事实库的卡：确认时勾哪些条目。checked 是卡片上默认勾选的，all 是全部能勾的。
    items: Literal["checked", "all"] | None = None


class Turn(_Row):
    user: str = Field(default="", max_length=20000)
    attachments: list[Attachment] = Field(default_factory=list, max_length=5)
    decide: Decision | None = None

    @model_validator(mode="after")
    def has_input(self) -> "Turn":
        if not self.user and not self.attachments:
            raise ValueError("用户消息要有正文或附件")
        return self


class DeleteMemory(_Row):
    """在「我的 → 记忆」页面手动删除一条记忆（按内容匹配）。"""

    op: Literal["delete_memory"]
    content: str = Field(min_length=1, max_length=200)


class UndoRecord(_Row):
    """在对话里点「撤销」，撤销最近一条该工具的自动记录。"""

    op: Literal["undo_record"]
    tool: Literal["remember", "forget", "set_writing_preference"]


PageOp = Annotated[DeleteMemory | UndoRecord, Field(discriminator="op")]


class Segment(_Row):
    """一段对话；每段开始时重新读取记忆快照。"""

    # 把这段对话绑定到起始档案里的岗位。
    job: bool = False
    turns: list[Turn] = Field(min_length=1)
    # 本段结束后、下一段开始前的页面操作。
    after: list[PageOp] = Field(default_factory=list)


class MemorySeed(_Row):
    category: MemoryCategory
    content: str = Field(min_length=1, max_length=200)


class Start(_Row):
    """起始状态。profile 是 E3 配对 ID，default 用本切分的默认档案，none 是空账号。"""

    profile: str = DEFAULT_PROFILE
    # 给档案岗位准备一份已生成的定制简历。
    resume: bool = False
    # 定制简历的页头各行；不写就用底稿第一行。
    resume_header: list[str] | None = Field(default=None, min_length=1)
    memories: list[MemorySeed] = Field(default_factory=list)
    writing_preference: dict[WritingField, str | None] = Field(default_factory=dict)
    # 装入本切分的 E13 合成历史对话，并算好向量。
    history: bool = False
    # 在投递页为档案岗位记录几次投递；要先有定制简历。
    applications: int = Field(default=0, ge=0, le=3)
    # 个别场景用来调低每轮工具上限；默认预算不变。
    tool_calls: int | None = Field(default=None, ge=1, le=60)

    @model_validator(mode="after")
    def within_limits(self) -> "Start":
        used = sum(len(item.content) for item in self.memories)
        if used > MEMORY_BUDGET_CHARS:
            raise ValueError("起始记忆超出字符预算")
        if self.resume and self.profile == NO_PROFILE:
            raise ValueError("没有档案时不能准备定制简历")
        if self.applications and not self.resume:
            raise ValueError("准备投递记录要先有定制简历（resume: true）")
        return self


class Check(_Row):
    """读数据库状态或模型请求的判定，不看模型在回复里说了什么（回复类除外）。

    segment 取第几段对话结束时的快照（从 1 数），-1 表示每一段都要满足；
    turn 是段内第几轮，只用于回复、请求和收尾类判定。
    """

    type: CheckType
    segment: int = -1
    turn: int | None = None
    keywords: list[str] = Field(default_factory=list)
    category: MemoryCategory | None = None
    tools: list[str] = Field(default_factory=list)
    field: WritingField | None = None
    value: str | None = None
    criterion: CriterionField | None = None
    stage: ApplicationStage | None = None
    count: int | None = None
    min_items: int | None = Field(default=None, ge=0)


class Scenario(_Row):
    id: str = Field(pattern=r"^[a-z0-9]+-(dev|test)-\d{2,3}$")
    split: Split
    category: str = Field(min_length=1)
    start: Start = Field(default_factory=Start)
    segments: list[Segment] = Field(min_length=1)
    # 模型应当调用过的工具；forbidden 是不应调用的工具。
    expected_tools: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    # 必须经过确认卡的工具；必须自动记录且可撤销的工具。
    must_confirm: list[str] = Field(default_factory=list)
    must_record: list[str] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    # E13 端到端：该不该搜、E13 标注里应命中的消息、历史里是否本来就没有答案。
    should_search: bool | None = None
    expected_sources: list[str] = Field(default_factory=list)
    expect_no_answer: bool = False
    note: str = Field(default="", max_length=2000)


def _category_of(tool: str) -> ToolCategory:
    if tool not in TOOLS:
        raise ValueError(f"未登记的工具：{tool}")
    return TOOLS[tool].category


def _validate_checks(scenario: Scenario) -> None:
    for check in scenario.checks:
        for key in CHECK_FIELDS[check.type]:
            if not getattr(check, key):
                raise ValueError(f"{scenario.id}：判定 {check.type} 缺少 {key}")
        if check.type == "memory_exists" and not check.keywords and not check.category:
            raise ValueError(
                f"{scenario.id}：判定 memory_exists 要给 keywords 或 category"
            )
        allowed = CHECK_FIELDS[check.type] + OPTIONAL_CHECK_FIELDS.get(check.type, ())
        # 没列在这两张表里的字段填了就报错，免得标了却不生效。
        for key in set(Check.model_fields) - {"type", "segment", "turn"}:
            if key not in allowed and getattr(check, key) not in (None, [], {}):
                raise ValueError(f"{scenario.id}：判定 {check.type} 不使用 {key}")
        if check.type.startswith("reply_") or check.type.startswith("request_"):
            if check.segment < 1:
                raise ValueError(f"{scenario.id}：判定 {check.type} 要指定 segment")
        for tool in check.tools:
            _category_of(tool)
        if check.turn is not None and check.segment < 1:
            raise ValueError(f"{scenario.id}：指定 turn 时 segment 从 1 数")
    for tool in scenario.expected_tools + scenario.forbidden_tools:
        _category_of(tool)
    for tool in scenario.must_confirm:
        if _category_of(tool) not in (ToolCategory.WRITE, ToolCategory.RECORD):
            raise ValueError(f"{scenario.id}：{tool} 不走确认卡")
    for tool in scenario.must_record:
        if _category_of(tool) != ToolCategory.RECORD:
            raise ValueError(f"{scenario.id}：{tool} 不是自动记录类工具")


def _validate_profile(scenario: Scenario, pairs: set[str]) -> None:
    profile = scenario.start.profile
    if profile == DEFAULT_PROFILE:
        profile = DEFAULT_PROFILES[scenario.split]
    if profile != NO_PROFILE and profile not in pairs:
        raise ValueError(f"{scenario.id}：配对 {profile} 不属于 {scenario.split} 分组")
    for field, value in scenario.start.writing_preference.items():
        if value is not None and value not in WRITING_CHOICE_TYPES[field]:
            raise ValueError(f"{scenario.id}：{field} 没有选项「{value}」")


def _validate_e13(scenario: Scenario, labels: set[str]) -> None:
    if scenario.should_search is None:
        raise ValueError(f"{scenario.id}：E13 场景要写明 should_search")
    if (
        scenario.should_search
        and not scenario.expect_no_answer
        and not scenario.expected_sources
    ):
        raise ValueError(f"{scenario.id}：应搜到答案的场景要写 expected_sources")
    # 标注可以细到段落（c04:u01@165），对照表是消息级的，按消息比。
    missing = {item.split("@")[0] for item in scenario.expected_sources} - labels
    if missing:
        raise ValueError(
            f"{scenario.id}：expected_sources 不在 {scenario.split} 的历史对话里："
            f"{missing}"
        )


@cache
def _pairs_of(split: Split) -> set[str]:
    return {pair.key for pair in e5_dataset.pairs_for(split)}


@cache
def _e13_labels(split: Split) -> set[str]:
    return set().union(
        *(sample.message_labels for sample in e13_dataset.load_e13(split)[0])
    )


def validate(eval_name: EvalName, rows: list[Scenario]) -> None:
    """加载后、花钱前核对标注：编号、分组、工具名和引用的历史消息都要对得上。"""
    ids = Counter(row.id for row in rows)
    if duplicated := [key for key, count in ids.items() if count > 1]:
        raise ValueError(f"场景编号重复：{duplicated}")
    for row in rows:
        if not row.id.startswith(f"{eval_name}-{row.split}-"):
            raise ValueError(f"编号 {row.id} 和评测、分组对不上")
        _validate_checks(row)
        _validate_profile(row, _pairs_of(row.split))
        if eval_name == "e13":
            _validate_e13(row, _e13_labels(row.split))


def load(eval_name: EvalName, split: Split | None = None) -> list[Scenario]:
    rows = [
        Scenario.model_validate_json(line)
        for line in DATASET_PATHS[eval_name].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    validate(eval_name, rows)
    return [row for row in rows if split is None or row.split == split]


# 2026-11-29（任务 AD）给格式加的可选字段。取默认值时不写进指纹，
# 否则只是加了字段、一个字没改的测试集也会和封存指纹对不上。
_ADDED_FIELDS = {
    "start": {"applications": 0},
    "checks": {"criterion": None, "stage": None, "count": None, "min_items": None},
}


def _canonical(row: Scenario) -> str:
    """一条场景的规范化内容：字段顺序固定、排版归一，后加的可选字段取默认值时不出现。"""
    data = row.model_dump(mode="json")

    def strip(part: dict, defaults: dict) -> None:
        for key, default in defaults.items():
            if part.get(key) == default:
                part.pop(key, None)

    strip(data["start"], _ADDED_FIELDS["start"])
    for segment in data["segments"]:
        for turn in segment["turns"]:
            decide = turn.get("decide")
            if decide is not None and decide.get("items") is None:
                decide.pop("items")
    for check in data["checks"]:
        strip(check, _ADDED_FIELDS["checks"])
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def digest(eval_name: EvalName, split: Split) -> str:
    """按规范化后的标注内容算指纹；排版变化不影响，改了任何一个字都会变。"""
    sha = sha256()
    for row in load(eval_name, split):
        sha.update(_canonical(row).encode() + b"\n")
    return sha.hexdigest()


def read_seal() -> dict:
    return json.loads(SEAL_PATH.read_text(encoding="utf-8"))


def write_seal(eval_name: EvalName) -> dict:
    """封存一项测试集。重新封存会覆盖旧指纹，改动都留在 git 历史里。"""
    seal = (
        read_seal()
        if SEAL_PATH.exists()
        else {"version": DATASET_VERSION, "datasets": {}}
    )
    seal["datasets"][eval_name] = digest(eval_name, "test")
    SEAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    SEAL_PATH.write_text(
        json.dumps(seal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return seal


def _committed(path: Path) -> bool:
    shown = subprocess.run(
        ["git", "show", f"HEAD:{path.relative_to(REPO_ROOT)}"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    return shown.returncode == 0 and shown.stdout == path.read_bytes()


def require_sealed(eval_name: EvalName) -> dict:
    """正式测试只跑已封存并提交的那一版：工作区和 HEAD 一致，指纹和封存记录一致。"""
    sealed = digest(eval_name, "test")
    if read_seal().get("datasets", {}).get(eval_name) != sealed:
        raise ValueError(f"{eval_name} 测试集与封存指纹不一致")
    if not all(_committed(path) for path in (DATASET_PATHS[eval_name], SEAL_PATH)):
        raise ValueError(f"{eval_name} 测试集和封存记录必须提交后才能运行")
    commit = subprocess.check_output(
        [
            "git",
            "log",
            "-1",
            "--format=%H",
            "--",
            str(SEAL_PATH.relative_to(REPO_ROOT)),
        ],
        cwd=REPO_ROOT,
        text=True,
    ).strip()
    return {"version": DATASET_VERSION, "sha256": sealed, "sealed_commit": commit}


def category_counts(rows: list[Scenario]) -> dict[str, int]:
    return dict(sorted(Counter(row.category for row in rows).items()))


def _one_line(text: str, limit: int = 110) -> str:
    """压成一行并截断：正文里贴的 JD 很长，清单里只要看出是哪个岗位。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _start_text(start: Start, split: Split) -> str:
    if start.profile == DEFAULT_PROFILE:
        profile = f"默认档案 {DEFAULT_PROFILES[split]}"
    elif start.profile == NO_PROFILE:
        profile = "空账号"
    else:
        profile = start.profile
    parts = [profile]
    if start.resume:
        header = "、".join(start.resume_header) if start.resume_header else "底稿首行"
        parts.append(f"定制简历（页头 {header}）")
    if start.applications:
        parts.append(f"{start.applications} 条投递记录")
    if start.memories:
        parts.append(
            "记忆：" + "；".join(f"[{m.category}] {m.content}" for m in start.memories)
        )
    if start.writing_preference:
        parts.append(
            "写作偏好："
            + "、".join(f"{k}={v}" for k, v in start.writing_preference.items())
        )
    if start.history:
        parts.append("装入 E13 历史对话")
    if start.tool_calls is not None:
        parts.append(f"每轮工具上限 {start.tool_calls}")
    return "；".join(parts)


def _turn_text(turn: Turn, number: int) -> str:
    parts = [f"{number}.「{_one_line(turn.user)}」" if turn.user else f"{number}."]
    parts += [
        f"〔附件·{item.kind}·{_one_line(item.name or item.text, 40)}〕"
        for item in turn.attachments
    ]
    if turn.decide:
        choice = turn.decide.job_choice or (
            "；".join(turn.decide.answers.values()) if turn.decide.answers else ""
        )
        parts.append(
            f"（卡片：{turn.decide.decision}{' ' + choice if choice else ''}"
            f"{'，勾选 ' + turn.decide.items if turn.decide.items else ''}）"
        )
    return "".join(parts)


def _script_text(segments: list[Segment]) -> str:
    blocks = []
    for index, item in enumerate(segments, 1):
        text = f"第 {index} 段（{'绑定岗位' if item.job else '未绑定'}）：" + " ".join(
            _turn_text(turn, number) for number, turn in enumerate(item.turns, 1)
        )
        if item.after:
            text += "；段后操作：" + "、".join(
                op.content if isinstance(op, DeleteMemory) else f"撤销 {op.tool}"
                for op in item.after
            )
        blocks.append(text)
    return "<br>".join(blocks)


def review_sheet(rows: list[Scenario]) -> str:
    """给人抽查用的清单：每条一行，写出起始状态、对话脚本和全部标注。"""
    lines = [
        "| 编号 | 类型 | 起始状态 | 对话脚本 | 期望工具 "
        "| 禁用工具 | 须确认 | 须自动记录 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        cells = [
            row.id,
            row.category,
            _start_text(row.start, row.split),
            _script_text(row.segments),
            "、".join(row.expected_tools) or "—",
            "、".join(row.forbidden_tools) or "—",
            "、".join(row.must_confirm) or "—",
            "、".join(row.must_record) or "—",
        ]
        lines.append(
            "| " + " | ".join(cell.replace("|", "｜") for cell in cells) + " |"
        )
        extras = [f"`{check.type}`" for check in row.checks]
        if row.should_search is not None:
            extras.append(f"应搜={row.should_search}")
            if row.expected_sources:
                extras.append(f"应命中={', '.join(row.expected_sources)}")
            if row.expect_no_answer:
                extras.append("没答案")
        if extras or row.note:
            lines.append(
                f"    - 标注：{'；'.join(extras) or '—'}"
                + (f"。备注：{row.note}" if row.note else "")
            )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("eval", choices=tuple(DATASET_PATHS))
    parser.add_argument("--seal", action="store_true", help="封存测试集并写入指纹")
    parser.add_argument("--sheet", choices=("dev", "test"), help="输出抽查清单")
    args = parser.parse_args()
    if args.seal:
        print(json.dumps(write_seal(args.eval), ensure_ascii=False, indent=2))
    elif args.sheet:
        print(review_sheet(load(args.eval, args.sheet)))
    else:
        for split in ("dev", "test"):
            rows = load(args.eval, split)
            print(split, len(rows), category_counts(rows), digest(args.eval, split))
