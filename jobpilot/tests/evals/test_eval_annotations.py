"""E1 标注自检：标准答案本身要先过程序的规则，否则评测比对的是错的答案。"""

import json
from pathlib import Path
from typing import Any

import pytest

from jobpilot.config import REPO_ROOT
from jobpilot.db.models import (
    CriterionField,
    DegreeLevel,
    EducationStatus,
    FactKind,
    Responsibility,
)
from jobpilot.services.facts.facts import (
    contains_number,
    locate_quote,
    numbers_missing_from_quote,
    responsibility_supported,
    role_context,
)
from jobpilot.services.llm.parsing import normalize_text

DATASETS = REPO_ROOT / "evals" / "datasets"
RESUME_ANNOTATIONS = sorted((DATASETS / "annotations").glob("resume-*.json"))
_STATUS_KEYWORDS = ("在读", "预计", "已毕业")
_STATUS_CONTEXTS = {"higher_degree_enrolled", "full_time_work_after"}
_DEGREE_RANK = {
    DegreeLevel.ASSOCIATE.value: 1,
    DegreeLevel.BACHELOR.value: 2,
    DegreeLevel.MASTER.value: 3,
    DegreeLevel.PHD.value: 4,
}


def load(path: Path) -> tuple[str, dict[str, Any]]:
    annotation = json.loads(path.read_text(encoding="utf-8"))
    assert annotation["sample_id"] == path.stem
    resume = DATASETS / "resumes" / f"{path.stem}.txt"
    return normalize_text(resume.read_text(encoding="utf-8")), annotation


def test_dev_set_is_fully_annotated() -> None:
    """与 evals/runners/e1_extract_facts.py 的 DEV_SAMPLES 保持一致。"""
    dev_set = {
        *(f"resume-00{n}" for n in range(1, 6)),
        *(f"resume-0{n}" for n in (11, 15, 21, 22, 23)),
    }
    assert dev_set <= {path.stem for path in RESUME_ANNOTATIONS}


def test_test_set_is_fully_annotated() -> None:
    """与 evals/runners/e1_extract_facts.py 的 TEST_SAMPLES 保持一致。"""
    test_set = {
        *(f"resume-0{n:02d}" for n in range(6, 11)),
        *(f"resume-0{n}" for n in (12, 13, 14, 16, 17, 18, 20)),
    }
    assert test_set <= {path.stem for path in RESUME_ANNOTATIONS}


@pytest.mark.parametrize("path", RESUME_ANNOTATIONS, ids=lambda path: path.stem)
def test_annotated_facts_follow_extraction_rules(path: Path) -> None:
    raw_text, annotation = load(path)
    # V1 只支持中文：角色词表没有英文词，英文样本的 lead、own 一定过不了，见 06 T1.6。
    check_role_words = annotation.get("language", "zh") == "zh"
    for fact in annotation["facts"]:
        quote = fact["source_quote"]
        responsibility = Responsibility(fact["responsibility"])
        kind = FactKind(fact["kind"])

        # 唯一定位：评测按位置配对，片段出现多处时配对会有歧义。
        spans = locate_quote(raw_text, quote)
        assert len(spans) == 1, quote
        if check_role_words:
            [(start, end)] = spans
            context = role_context(raw_text, start, end, kind)
            assert responsibility_supported(responsibility, context), quote
        assert not numbers_missing_from_quote(fact["text"], quote), quote
        if contains_number(fact["text"]):
            assert fact["has_number"], fact["text"]
        if fact["needs_confirmation"]:
            assert responsibility is Responsibility.PARTICIPATE, fact["text"]
        for qualifier in fact.get("qualifiers", ()):
            q = "".join(ch for ch in qualifier if not ch.isspace())
            assert q and q in "".join(ch for ch in fact["text"] if not ch.isspace()), (
                qualifier
            )
            assert q in "".join(ch for ch in quote if not ch.isspace()), qualifier

    if "criteria" in annotation:
        criteria = annotation["criteria"]
        assert set(criteria) <= {f.value for f in CriterionField}
        for field_name, entry in criteria.items():
            if entry is None:
                continue
            spans = locate_quote(raw_text, entry["source_quote"])
            assert len(spans) == 1, f"{field_name}: {entry['source_quote']}"
            if field_name == CriterionField.EARLIEST_START.value:
                val = "".join(ch for ch in str(entry["value"]) if not ch.isspace())
                quote_ns = "".join(
                    ch for ch in entry["source_quote"] if not ch.isspace()
                )
                assert val and val in quote_ns, entry

    if "education" in annotation:
        edus = annotation["education"]
        for edu in edus:
            assert edu["school"].strip()
            DegreeLevel(edu["degree"])
            if edu["status"] is not None:
                EducationStatus(edu["status"])
                has_kw = any(kw in edu["source_quote"] for kw in _STATUS_KEYWORDS)
                ctx = edu.get("status_context")
                assert has_kw or ctx in _STATUS_CONTEXTS, edu
                if not has_kw:
                    assert edu["status"] == EducationStatus.COMPLETED.value, edu
                    if ctx == "higher_degree_enrolled":
                        assert any(
                            other["status"] == EducationStatus.ENROLLED.value
                            and _DEGREE_RANK[other["degree"]]
                            > _DEGREE_RANK[edu["degree"]]
                            for other in edus
                        ), edu
            spans = locate_quote(raw_text, edu["source_quote"])
            assert len(spans) == 1, edu["source_quote"]


def test_dev_set_has_at_least_five_qualifier_cases() -> None:
    """开发集至少包含 5 条带限定语的事实标注，且均含求职条件与教育字段。"""
    ann_dir = DATASETS / "annotations"
    dev_ids = [
        *(f"resume-{i:03d}" for i in range(1, 6)),
        "resume-011",
        "resume-015",
        "resume-021",
        "resume-022",
        "resume-023",
    ]
    qualifier_count = 0
    for sample_id in dev_ids:
        data = json.loads((ann_dir / f"{sample_id}.json").read_text(encoding="utf-8"))
        assert "criteria" in data and "education" in data, sample_id
        qualifier_count += sum(1 for f in data["facts"] if f.get("qualifiers"))
    assert qualifier_count >= 5, f"开发集限定语事实数不足: {qualifier_count}"
