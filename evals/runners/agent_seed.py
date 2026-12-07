"""给任务 AB 的场景建起始状态：能登录的合成账号、档案、定制简历、记忆和历史对话。

只往独立的测试库写合成数据，不调用模型：定制简历直接写成一份已完成的版本。
"""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from evals.runners import e5_dataset, e5_store, e13_dataset
from evals.runners.agent_scenarios import (
    DEFAULT_PROFILE,
    DEFAULT_PROFILES,
    NO_PROFILE,
    MemorySeed,
    Start,
)
from jobpilot.db.checkpoints import delete_checkpoint_threads
from jobpilot.db.memory_schema import WritingField
from jobpilot.db.models import (
    AiRun,
    CheckStatus,
    ResumeVersion,
    RunStatus,
    SectionKind,
    TailoredResume,
    User,
)
from jobpilot.services.memory.message_index import backfill_message_index
from jobpilot.services.tailoring.resume_content import (
    Entry,
    ResumeContent,
    ResumeSection,
    bullet_of,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

Factory = async_sessionmaker[AsyncSession]
PASSWORD = "ab-synthetic-password"
# 定制简历里每段经历最多放几条、最多放几段，够改写条目和页头的场景用就行。
MAX_BULLETS_PER_EXPERIENCE = 3
MAX_EXPERIENCES = 4
_SECTION_TITLES = {
    SectionKind.INTERNSHIP: "实习经历",
    SectionKind.PROJECT: "项目经历",
    SectionKind.EDUCATION: "教育经历",
    SectionKind.SKILL: "技能",
    SectionKind.AWARD: "获奖",
    SectionKind.OTHER: "其他经历",
}


@dataclass(frozen=True)
class Profile:
    """一份合成档案：简历底稿、已发布事实库（含求职条件和教育）和一个岗位。"""

    user_id: UUID
    doc_id: UUID
    fact_set_id: UUID
    user_job_id: UUID
    job_snapshot: dict[str, Any]


def pair_for(start: Start, split: str) -> e5_dataset.Pair | None:
    """把起始状态里的 profile 写法解析成 E3 配对；空账号返回 None。"""
    key = DEFAULT_PROFILES[split] if start.profile == DEFAULT_PROFILE else start.profile
    if key == NO_PROFILE:
        return None
    return next(pair for pair in e5_dataset.pairs_for(split) if pair.key == key)


async def register(client: httpx.AsyncClient, scenario_id: str) -> UUID:
    """走真实的注册和登录接口建合成账号，返回 user_id。"""
    email = f"ab-{scenario_id}-{uuid4().hex[:8]}@example.invalid"
    body = {"email": email, "password": PASSWORD}
    created = await client.post("/api/auth/register", json=body)
    if created.status_code != 201:
        raise RuntimeError(f"合成账号注册失败：{created.status_code} {created.text}")
    # 登录成功只回 204 并写 Cookie，账号 ID 另从 /api/me 取。
    logged_in = await client.post("/api/auth/login", json=body)
    if logged_in.status_code != 204:
        raise RuntimeError(
            f"合成账号登录失败：{logged_in.status_code} {logged_in.text}"
        )
    me = await client.get("/api/me")
    return UUID(me.json()["user_id"])


async def seed_profile(
    session: AsyncSession, user_id: UUID, pair: e5_dataset.Pair
) -> Profile:
    built = await e5_store.build_profile_run(session, user_id, pair)
    return Profile(
        user_id,
        built.base_doc_id,
        built.fact_set_id,
        built.user_job_id,
        built.job_snapshot_json,
    )


def _resume_content(pair: e5_dataset.Pair, header: list[str] | None) -> ResumeContent:
    """条目直接取档案里的事实原文，每条引用自己的事实，检查结论记为通过。

    教育经历照底稿按行放，不占条目编号；「第 N 条」从第一段经历的第一个事实数起。
    """
    by_experience: OrderedDict[str, list] = OrderedDict()
    for fact in pair.facts.values():
        if fact.section == SectionKind.EDUCATION:
            continue
        if (
            fact.experience not in by_experience
            and len(by_experience) == MAX_EXPERIENCES
        ):
            continue
        facts = by_experience.setdefault(fact.experience, [])
        if len(facts) < MAX_BULLETS_PER_EXPERIENCE:
            facts.append(fact)
    entries: OrderedDict[SectionKind, list[Entry]] = OrderedDict()
    education = [
        fact for fact in pair.facts.values() if fact.section == SectionKind.EDUCATION
    ]
    if education:
        name = education[0].experience
        entries[SectionKind.EDUCATION] = [
            Entry(
                entry_id="education",
                experience=name,
                heading=name,
                title=name,
                lines=[fact.text for fact in education],
            )
        ]
    for experience, facts in by_experience.items():
        kind = facts[0].section or SectionKind.PROJECT
        entries.setdefault(kind, []).append(
            Entry(
                entry_id=f"{kind.value}-{len(entries[kind]) + 1}",
                experience=experience,
                heading=experience,
                title=experience,
                bullets=[
                    bullet_of(
                        uuid4(), fact.text, [fact.fact_id], CheckStatus.PASSED, []
                    )
                    for fact in facts
                ],
            )
        )
    return ResumeContent(
        header=header
        or [next(line for line in pair.resume_text.splitlines() if line.strip())],
        sections=[
            ResumeSection(title=_SECTION_TITLES[kind], kind=kind, entries=items)
            for kind, items in entries.items()
        ],
    )


async def seed_tailored_resume(
    session: AsyncSession,
    profile: Profile,
    pair: e5_dataset.Pair,
    header: list[str] | None,
) -> UUID:
    """给档案岗位写一份已完成的定制简历（第 1 版），返回它的改写运行 ID。"""
    finished_at = datetime.now(UTC)
    run = AiRun(
        user_id=profile.user_id,
        kind="tailor",
        status=RunStatus.SUCCEEDED,
        user_job_id=profile.user_job_id,
        fact_set_id=profile.fact_set_id,
        base_doc_id=profile.doc_id,
        job_snapshot_json=profile.job_snapshot,
        finished_at=finished_at,
    )
    session.add(run)
    await session.flush()
    resume_id, version_id = uuid4(), uuid4()
    session.add(
        TailoredResume(
            resume_id=resume_id,
            run_id=run.run_id,
            user_id=profile.user_id,
            current_version_id=version_id,
        )
    )
    session.add(
        ResumeVersion(
            resume_version_id=version_id,
            resume_id=resume_id,
            user_id=profile.user_id,
            version=1,
            content_json=_resume_content(pair, header).model_dump(mode="json"),
            created_at=finished_at,
        )
    )
    await session.flush()
    return run.run_id


async def seed_applications(
    client: httpx.AsyncClient, job_id: UUID, resume_run_id: UUID, count: int
) -> list[str]:
    """在投递页为档案岗位记录几次投递（走真实接口，冻结这份定制简历）。"""
    resume = (
        await client.get(f"/api/tailor-runs/{resume_run_id}/resume")
    ).json()
    ids: list[str] = []
    for index in range(count):
        # 固定的过去日期：投递日期不能晚于今天。
        applied_on = date(2026, 11, 3) + timedelta(days=4 * index)
        response = await client.post(
            "/api/applications",
            json={
                "job_id": str(job_id),
                "resume_version_id": resume["version_id"],
                "applied_at": applied_on.isoformat(),
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        if response.status_code != 201:
            raise RuntimeError(
                f"起始投递记录写入失败：{response.status_code} {response.text}"
            )
        ids.append(response.json()["application_id"])
    return ids


async def seed_memories(client: httpx.AsyncClient, memories: list[MemorySeed]) -> None:
    """在「我的 → 记忆」页面手动添加记忆（走真实接口，来源记为手动）。"""
    for memory in memories:
        added = await client.post("/api/memories", json=memory.model_dump(mode="json"))
        if added.status_code != 200:
            raise RuntimeError(f"起始记忆写入失败：{added.status_code} {added.text}")


async def seed_writing_preference(
    client: httpx.AsyncClient, values: dict[WritingField, str | None]
) -> None:
    if not values:
        return
    current = await client.get("/api/writing-preference")
    saved = await client.put(
        "/api/writing-preference",
        json={
            "expected_revision": current.json()["revision"],
            **{field: value for field, value in values.items()},
        },
    )
    if saved.status_code != 200:
        raise RuntimeError(f"起始写作偏好写入失败：{saved.status_code} {saved.text}")


async def seed_history(
    sessions: Factory, user_id: UUID, split: str
) -> tuple[int, dict[int, str]]:
    """装入本切分的 E13 合成历史对话并算好向量。

    返回对话数和「消息序号 → 数据集标签」的对应，计分时用它判断引用指到了哪条消息。
    """
    samples = e13_dataset.load_e13(split)[0]
    async with sessions.begin() as session:
        labels = await e13_dataset.seed_conversations(session, user_id, samples)
    index = await backfill_message_index(sessions)
    if index.embedding_unavailable:
        raise RuntimeError("历史对话的向量没有算完，跨对话搜索会退回关键词")
    return len(samples), labels


async def remove_account(sessions: Factory, user_id: UUID) -> None:
    """场景跑完清理合成账号；检查点线程不随账号级联，要先删。"""
    async with sessions.begin() as session:
        threads = await session.scalars(
            select(AiRun.thread_id).where(
                AiRun.user_id == user_id, AiRun.thread_id.is_not(None)
            )
        )
        await delete_checkpoint_threads(session, list(threads))
        await session.delete(await session.get_one(User, user_id))
