"""岗位的个人修改：归档、备注、解析结果的基本字段、要求和关键词。

页面的岗位编辑接口和 Agent 的岗位修改工具共用这里：能改哪些字段、怎么写进
user_job.field_overrides_json 只在这一处定义。job_posting 存的解析结果不随个人修改而变；
读回合并后的结果用 services/jobs.py 的 effective_parsed_job。
"""

from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from jobpilot.db.models import JobPosting, UserJob
from jobpilot.services.grounding.keywords import normalize_keywords
from jobpilot.services.jobs.jobs import (
    JOB_NOTE_MAX_CHARS,
    BasicFields,
    Requirement,
    RequirementType,
    effective_parsed_job,
)


class RequirementIn(BaseModel):
    """用户修改后的一条要求。带原有的 requirement_id 且文字没改时，保留原文片段。"""

    model_config = ConfigDict(extra="forbid")

    requirement_id: UUID | None = None
    type: RequirementType
    text: str = Field(min_length=1, max_length=300)


class JobChanges(BaseModel):
    """没给的字段保持不变；requirements、keywords 给了就整体替换。"""

    model_config = ConfigDict(extra="forbid")

    archived: bool | None = None
    note: str | None = Field(default=None, max_length=JOB_NOTE_MAX_CHARS)
    basic_fields: BasicFields | None = None
    requirements: list[RequirementIn] | None = Field(default=None, max_length=80)
    keywords: list[str] | None = Field(default=None, max_length=60)

    @field_validator("requirements")
    @classmethod
    def unique_requirement_ids(
        cls, requirements: list[RequirementIn] | None
    ) -> list[RequirementIn] | None:
        seen = set()
        for item in requirements or []:
            if item.requirement_id is None:
                continue
            if item.requirement_id in seen:
                raise ValueError(f"重复的岗位要求 ID：{item.requirement_id}")
            seen.add(item.requirement_id)
        return requirements


def apply_job_changes(
    posting: JobPosting, user_job: UserJob, changes: JobChanges
) -> None:
    """把修改写到已取得的 user_job 上；加锁、提交和刷新由调用方负责。"""
    if changes.archived is True and user_job.archived_at is None:
        user_job.archived_at = datetime.now(UTC)
    elif changes.archived is False:
        user_job.archived_at = None
    if changes.note is not None:
        user_job.note = changes.note

    overrides = dict(user_job.field_overrides_json)
    if changes.basic_fields is not None:
        fields = effective_parsed_job(posting, user_job).basic_fields
        overrides["basic_fields"] = fields.model_dump(mode="json") | (
            changes.basic_fields.model_dump(mode="json", exclude_unset=True)
        )
    if changes.requirements is not None:
        current = {
            r.requirement_id: r
            for r in effective_parsed_job(posting, user_job).requirements
        }
        requirements = []
        for item in changes.requirements:
            kept = current.get(item.requirement_id) if item.requirement_id else None
            if kept is not None and kept.text == item.text:
                requirement = kept.model_copy(update={"type": item.type})
            else:  # 新加的或改了文字的要求：用户自己的说法，不带原文片段
                requirement = Requirement(type=item.type, text=item.text)
            requirements.append(requirement.model_dump(mode="json"))
        overrides["requirements"] = requirements
    if changes.keywords is not None:
        overrides["keywords"] = normalize_keywords(changes.keywords)
    user_job.field_overrides_json = overrides  # 整体替换，ORM 才会发现 JSONB 变了
