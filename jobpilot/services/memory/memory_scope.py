"""判断记忆依据的范围：只针对单个岗位或公司，还是在说求职条件里的意向城市。

两条规则都是本项目自己的启发式兜底，不是成熟方案的做法；词表在
jobpilot/data/single_job_references.yaml、job_criteria_references.yaml 和 cities.yaml。
本模块只做文本判断，不决定出卡与否（由 Agent 图路由决定），也不改写记忆内容。
"""

from collections.abc import Callable
from functools import cache
from pathlib import Path

import yaml

from jobpilot.config import REPO_ROOT
from jobpilot.services.grounding.keywords import normalize_key
from jobpilot.services.jobs.job_facets import default_city_table

DEFAULT_REFERENCES_PATH = REPO_ROOT / "jobpilot" / "data" / "single_job_references.yaml"
DEFAULT_LIMITERS_PATH = REPO_ROOT / "jobpilot" / "data" / "job_criteria_references.yaml"
SCOPE_WARNING = "原话只针对单个岗位或公司，记成长期偏好会用到以后所有岗位"
CRITERIA_WARNING = (
    "原话说的是意向城市，属于求职条件，应到「我的 → 经历 → 求职条件」设置"
)


def _words(path: Path, key: str) -> tuple[str, ...]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    words = data[key]
    if not words or not all(isinstance(item, str) and item for item in words):
        raise ValueError(f"{path} 的 {key} 必须是非空字符串列表")
    return tuple(item.lower() for item in words)


@cache
def single_job_references(path: Path = DEFAULT_REFERENCES_PATH) -> tuple[str, ...]:
    return _words(path, "references")


@cache
def city_limiters(path: Path = DEFAULT_LIMITERS_PATH) -> tuple[str, ...]:
    return _words(path, "limiters")


def targets_single_job(quote: str) -> bool:
    text = quote.lower()
    return any(reference in text for reference in single_job_references())


@cache
def _city_keys() -> frozenset[str]:
    return frozenset(
        normalize_key(city) for city in default_city_table().city_map.values()
    )


def targets_job_criteria(quote: str) -> bool:
    """原话是否在限定意向城市：限定词和 cities.yaml 里的城市同时出现才算。

    只认正向的限定；「不去北京」这类排除说法求职条件表达不了，留给记忆。
    到岗、时长等条件不在这里判断，仍靠提示词引导。
    """
    text = normalize_key(quote)
    if not any(limiter in text for limiter in city_limiters()):
        return False
    return any(city in text for city in _city_keys())


# 命中哪条规则就改出确认卡，并在卡上提示原因。图路由和出卡前的准备共用这一份。
SCOPE_RULES: tuple[tuple[Callable[[str], bool], str], ...] = (
    (targets_single_job, SCOPE_WARNING),
    (targets_job_criteria, CRITERIA_WARNING),
)
