"""验证场景标注的校验和测试集封存：标错的工具名、对不上的分组，在花钱前就要被拦下。"""

import json
import subprocess
from pathlib import Path

import pytest
from evals.runners import agent_scenarios as scenarios


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _dataset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> Path:
    path = tmp_path / "dataset.jsonl"
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    monkeypatch.setitem(scenarios.DATASET_PATHS, "e12", path)
    return path


def _row(**changes) -> dict:
    row = {
        "id": "e12-dev-01",
        "split": "dev",
        "category": "只问问题",
        "segments": [{"job": True, "turns": [{"user": "这个岗位要求什么？"}]}],
        "expected_tools": ["read_job"],
        "must_confirm": [],
        "must_record": [],
    }
    return {**row, **changes}


def test_valid_rows_load_and_digest_follows_the_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dataset(tmp_path, monkeypatch, [_row()])
    (loaded,) = scenarios.load("e12", "dev")
    assert loaded.expected_tools == ["read_job"]
    before = scenarios.digest("e12", "dev")
    # 只改排版不算改动；改了内容指纹就变。
    path = scenarios.DATASET_PATHS["e12"]
    # 同一行里换个键顺序、多几个空格：文字变了，内容没变。
    path.write_text(
        json.dumps(_row(), ensure_ascii=False, sort_keys=True, separators=(", ", ": "))
        + "\n",
        encoding="utf-8",
    )
    assert (
        path.read_text(encoding="utf-8")
        != json.dumps(_row(), ensure_ascii=False) + "\n"
    )
    assert scenarios.digest("e12", "dev") == before
    _dataset(tmp_path, monkeypatch, [_row(category="解析与匹配")])
    assert scenarios.digest("e12", "dev") != before


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"expected_tools": ["read_jobx"]}, "未登记的工具"),
        ({"id": "e8-dev-01"}, "和评测、分组对不上"),
        ({"id": "e12-test-01", "split": "dev"}, "编号"),
        ({"must_confirm": ["read_job"]}, "不走确认卡"),
        ({"must_record": ["edit_resume_item"]}, "不是自动记录类工具"),
        ({"start": {"profile": "resume-006__jd-syn-01"}}, "不属于 dev 分组"),
        ({"start": {"writing_preference": {"tone": "华丽"}}}, "没有选项"),
        ({"checks": [{"type": "no_memory"}]}, "缺少 keywords"),
        ({"checks": [{"type": "memory_exists"}]}, "要给 keywords 或 category"),
        (
            {"checks": [{"type": "reply_not_contains", "keywords": ["时间冲突"]}]},
            "缺少 turn",
        ),
        ({"start": {"applications": 1}}, "要先有定制简历"),
        ({"checks": [{"type": "fact_draft"}]}, "缺少 min_items"),
        (
            {
                "checks": [
                    {"type": "criterion_set", "criterion": "onsite_days_per_week"}
                ]
            },
            "缺少 value",
        ),
        (
            {"checks": [{"type": "no_memory", "keywords": ["外包"], "stage": "offer"}]},
            "不使用 stage",
        ),
    ],
)
def test_bad_annotations_are_rejected_before_any_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict, message: str
) -> None:
    _dataset(tmp_path, monkeypatch, [_row(**changes)])
    with pytest.raises(ValueError, match=message):
        scenarios.load("e12")


def test_memory_exists_takes_either_keywords_or_a_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for check in ({"keywords": ["外包"]}, {"category": "agent_rule"}):
        _dataset(
            tmp_path,
            monkeypatch,
            [_row(checks=[{"type": "memory_exists", **check}])],
        )
        assert len(scenarios.load("e12", "dev")) == 1


def test_added_optional_fields_load_and_do_not_change_fingerprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """任务 AD 加的可选字段：能用。

    取默认值时不出现在指纹里，旧测试集的封存记录才对得上。
    """
    plain = _row()
    plain["segments"][0]["turns"][0]["decide"] = {"decision": "confirm"}
    explicit = _row(start={"applications": 0})
    explicit["segments"][0]["turns"][0]["decide"] = {"items": None}
    assert scenarios.Scenario.model_validate(explicit).model_dump()
    canonical = scenarios._canonical
    assert canonical(scenarios.Scenario.model_validate(plain)) == canonical(
        scenarios.Scenario.model_validate(explicit)
    )

    seeded = _row(start={"resume": True, "applications": 1})
    seeded["segments"][0]["turns"][0]["decide"] = {"items": "checked"}
    seeded["checks"] = [
        {"type": "fact_draft", "min_items": 3},
        {"type": "criterion_set", "criterion": "onsite_days_per_week", "value": "3"},
        {"type": "application_stage", "stage": "interviewing"},
        {"type": "job_count", "count": 1},
    ]
    _dataset(tmp_path, monkeypatch, [seeded])
    (loaded,) = scenarios.load("e12", "dev")
    assert loaded.start.applications == 1
    assert loaded.segments[0].turns[0].decide.items == "checked"
    assert [check.type for check in loaded.checks] == [
        "fact_draft",
        "criterion_set",
        "application_stage",
        "job_count",
    ]


def test_duplicate_ids_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _dataset(tmp_path, monkeypatch, [_row(), _row()])
    with pytest.raises(ValueError, match="场景编号重复"):
        scenarios.load("e12")


def test_e13_rows_need_a_search_decision_and_real_source_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "e13.jsonl"
    monkeypatch.setitem(scenarios.DATASET_PATHS, "e13", path)
    row = {
        "id": "e13-dev-01",
        "split": "dev",
        "category": "明确提到以前的对话",
        "start": {"history": True},
        "segments": [{"turns": [{"user": "上次聊 Temporal 的是哪家公司？"}]}],
        "expected_tools": ["search_conversations"],
    }
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="should_search"):
        scenarios.load("e13")
    row.update(should_search=True, expected_sources=["c99:u99"])
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected_sources 不在"):
        scenarios.load("e13")
    # 应命中的消息可以细到段落，按消息部分核对。
    row.update(expected_sources=["c01:u03@0"], expect_no_answer=False)
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    assert scenarios.load("e13")[0].expected_sources == ["c01:u03@0"]
    # 没答案的场景不要求应命中的消息。
    row.update(expected_sources=[], expect_no_answer=True)
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    assert [item.should_search for item in scenarios.load("e13")] == [True]


def test_test_set_must_be_sealed_and_committed_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.invalid")
    _git(tmp_path, "config", "user.name", "test")
    test_row = {**_row(), "id": "e12-test-01", "split": "test"}
    _dataset(tmp_path, monkeypatch, [_row(), test_row])
    seal = tmp_path / "seal.json"
    monkeypatch.setattr(scenarios, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(scenarios, "SEAL_PATH", seal)

    with pytest.raises(FileNotFoundError):
        scenarios.require_sealed("e12")
    scenarios.write_seal("e12")
    # 封了但没提交：工作区和 HEAD 不一致，不能跑。
    with pytest.raises(ValueError, match="必须提交后才能运行"):
        scenarios.require_sealed("e12")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seal")
    sealed = scenarios.require_sealed("e12")
    assert sealed["sha256"] == scenarios.digest("e12", "test")

    # 改开发集的行不影响测试集的指纹；提交后照样可以跑。
    _dataset(tmp_path, monkeypatch, [_row(category="改了开发集"), test_row])
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "dev tweak")
    assert scenarios.require_sealed("e12")["sha256"] == sealed["sha256"]

    # 改了测试集的任何一字，指纹对不上，拒绝运行。
    _dataset(
        tmp_path,
        monkeypatch,
        [_row(category="改了开发集"), {**test_row, "category": "改了测试集"}],
    )
    with pytest.raises(ValueError, match="与封存指纹不一致"):
        scenarios.require_sealed("e12")


def test_review_sheet_lists_start_state_and_every_user_message() -> None:
    row = scenarios.Scenario.model_validate(
        _row(
            start={
                "resume": True,
                "memories": [{"category": "job_pref", "content": "不投外包"}],
            },
            must_confirm=["edit_resume_item"],
        )
    )
    sheet = scenarios.review_sheet([row])
    assert "| e12-dev-01 |" in sheet
    assert "定制简历（页头 底稿首行）" in sheet
    assert "[job_pref] 不投外包" in sheet
    assert "第 1 段（绑定岗位）：1.「这个岗位要求什么？」" in sheet
    assert "这个岗位要求什么？" in sheet and "edit_resume_item" in sheet


def test_real_datasets_keep_their_counts_and_sealed_test_fingerprints() -> None:
    """三份真实数据集的条数不变；测试集和封存记录一致（提交与否在运行前另查）。"""
    # 2026-11-29 任务 AD 给 E12 开发集补了 14 条（49 条），测试集没动。
    counts = {"e12": (49, 35), "e8": (15, 15), "e13": (4, 6)}
    seal = scenarios.read_seal()["datasets"]
    for name, (dev, test) in counts.items():
        assert len(scenarios.load(name, "dev")) == dev
        assert len(scenarios.load(name, "test")) == test
        assert seal[name] == scenarios.digest(name, "test")
