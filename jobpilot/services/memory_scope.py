"""判断记忆依据是否只针对单个岗位或公司。

词表在 jobpilot/data/single_job_references.yaml。本模块只做文本判断，
不决定出卡与否（由 Agent 图路由决定），也不改写记忆内容。
"""

from functools import cache
from pathlib import Path

import yaml

from jobpilot.config import REPO_ROOT

DEFAULT_REFERENCES_PATH = REPO_ROOT / "jobpilot" / "data" / "single_job_references.yaml"
SCOPE_WARNING = "原话只针对单个岗位或公司，记成长期偏好会用到以后所有岗位"


@cache
def single_job_references(path: Path = DEFAULT_REFERENCES_PATH) -> tuple[str, ...]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    references = data["references"]
    if not references or not all(isinstance(item, str) and item for item in references):
        raise ValueError(f"{path} 的 references 必须是非空字符串列表")
    return tuple(item.lower() for item in references)


def targets_single_job(quote: str) -> bool:
    text = quote.lower()
    return any(reference in text for reference in single_job_references())
