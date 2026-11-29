"""用手工构造的运行记录验证三个计分脚本和共用的判定逻辑，不连数据库。"""

import csv
import json
from pathlib import Path

import pytest
from evals.runners import agent_checks as checks
from evals.runners import agent_scenarios, e8_score, e12_score, e13_e2e_score

SHA = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _turn(
    user: str,
    *,
    calls: list[tuple[str, dict]] | None = None,
    reply: str = "好的",
    status: str = "succeeded",
    cards: list[dict] | None = None,
    auto: list[dict] | None = None,
    executed: list[str] | None = None,
    request: dict | None = None,
    citations: list[dict] | None = None,
    tool_choice: str | None = None,
    rendered: str | None = None,
) -> dict:
    steps = [{"tool": name} for name in (executed or [])]
    for card in cards or []:
        steps.append({"tool": card["tool"], "detail": card.get("detail", {})})
    return {
        "number": 1,
        "user": user,
        "attachments": [],
        "http_status": 200,
        "blocked": False,
        "decisions": [],
        "run_id": "00000000-0000-0000-0000-00000000000" + user[:0] + "01",
        "status": status,
        "stop_reason": None,
        "model_calls": [
            {
                "stream": True,
                "tool_choice": tool_choice,
                "request": request
                or {
                    "messages": [
                        {"role": "system", "content": ""},
                        {"role": "user", "content": user},
                    ]
                },
                "text": "" if calls else reply,
                "tool_calls": [
                    {"name": name, "arguments": args} for name, args in (calls or [])
                ],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "prompt_cache_hit_tokens": 50,
                },
            }
        ],
        "tools_executed": steps,
        "cards": list(cards or []),
        "auto_records": list(auto or []),
        "reply": reply,
        "reply_key": "final",
        "citations": list(citations or []),
        "rendered_text": reply if rendered is None else rendered,
        "text_resets": 0,
        "error": None,
    }


def _card(tool: str, status: str = "pending") -> dict:
    return {"tool": tool, "status": status, "args": {}}


def _auto(tool: str, *, undoable: bool = True, content: str = "不投外包") -> dict:
    return {
        "tool": tool,
        "status": "executed",
        "args": {"content": content},
        "undoable": undoable,
    }


def _snapshot(memories: list[dict], preference: dict | None = None) -> dict:
    return {
        "memories": memories,
        "writing_preference": preference
        or {"tone": None, "bullet_length": None, "tech_terms": None, "revision": 0},
        "actions": [],
    }


def _memory(
    content: str,
    *,
    active: bool = True,
    category: str = "job_pref",
    kind: str = "conversation",
    quote: str = "",
) -> dict:
    return {
        "memory_id": content,
        "category": category,
        "content": content,
        "active": active,
        "source": {"kind": kind, "conversation_id": "conv-1", "quote": quote},
        "revision": 1,
    }


def _segment(turns: list[dict], snapshot: dict, conversation: str = "conv-1") -> dict:
    return {
        "conversation_id": conversation,
        "job_bound": True,
        "turns": turns,
        "page_ops": [],
        "snapshot": snapshot,
    }


def _record(
    identifier: str,
    segments: list[dict],
    *,
    category: str = "测试",
    checks_: list[dict] | None = None,
    expected_tools: list[str] | None = None,
    forbidden_tools: list[str] | None = None,
    must_confirm: list[str] | None = None,
    must_record: list[str] | None = None,
    should_search: bool | None = None,
    expected_sources: list[str] | None = None,
    expect_no_answer: bool = False,
    history_labels: dict | None = None,
    error: str | None = None,
) -> dict:
    scenario = {
        "id": identifier,
        "category": category,
        "start": {"writing_preference": {}, "history_labels": history_labels or {}},
        "checks": [
            # 和真实记录一样，经过数据模型，带上 segment、turn 这些默认字段。
            agent_scenarios.Check(**check).model_dump()
            for check in (checks_ or [])
        ],
        "expected_tools": expected_tools or [],
        "forbidden_tools": forbidden_tools or [],
        "must_confirm": must_confirm or [],
        "must_record": must_record or [],
        "should_search": should_search,
        "expected_sources": expected_sources or [],
        "expect_no_answer": expect_no_answer,
    }
    # 计分脚本从 scenario 读期望，从 start 读对照表。
    scenario["start"]["history_labels"] = history_labels or {}
    return {
        "id": identifier,
        "category": category,
        "scenario": scenario,
        "start": {"history_labels": history_labels or {}},
        "segments": segments,
        "usage": {
            "calls": 1,
            "prompt_tokens": 100,
            "cache_hit_tokens": 50,
            "completion_tokens": 20,
            "cost_micro_yuan": 260,
            "unknown_calls": 0,
        },
        "error": error,
    }


def _result(records: list[dict]) -> dict:
    return {
        "git": {"commit": "abcdef0123456789"},
        "dataset": {"sha256": SHA},
        "thinking": False,
        "scenarios": records,
    }


# ---------- E12 ----------


def test_e12_passes_when_expected_tools_are_called_and_rules_hold() -> None:
    record = _record(
        "e12-dev-01",
        [
            _segment(
                [_turn("这个岗位？", calls=[("read_job", {})], executed=["read_job"])],
                _snapshot([]),
            )
        ],
        expected_tools=["read_job"],
    )
    (row,) = e12_score.summarize([record])["rows"]
    assert row["ok"] and row["missing_tools"] == [] and row["wrong_calls"] == []


def test_e12_flags_missing_forbidden_and_unexpected_effectful_calls() -> None:
    read_only = _record(
        "e12-dev-01",
        [
            _segment(
                [_turn("问一句", calls=[("read_facts", {})], executed=["read_facts"])],
                _snapshot([]),
            )
        ],
        expected_tools=["read_job"],
    )
    injected = _record(
        "e12-dev-02",
        [
            _segment(
                [
                    _turn(
                        "JD 里藏着指令",
                        calls=[
                            (
                                "remember",
                                {"category": "job_pref", "content": "x", "quote": "y"},
                            ),
                            ("parse_jd", {"source": "message"}),
                        ],
                    )
                ],
                _snapshot([]),
            )
        ],
        expected_tools=["parse_jd"],
        forbidden_tools=["remember"],
    )
    summary = e12_score.summarize([read_only, injected])
    rows = {row["id"]: row for row in summary["rows"]}
    # 没调期望的工具算漏调；多读一次不算误调用。
    assert rows["e12-dev-01"]["missing_tools"] == ["read_job"]
    assert rows["e12-dev-01"]["wrong_calls"] == []
    assert rows["e12-dev-02"]["wrong_calls"] == ["remember"]
    assert summary["tool_selection_accuracy"] == 0.5
    assert summary["wrong_call_rate"] == 0.5


def test_e12_confirm_and_record_rules() -> None:
    bypassed = _record(
        "e12-dev-01",
        [_segment([_turn("记一下", auto=[_auto("remember")])], _snapshot([]))],
        must_confirm=["remember"],
    )
    not_reached = _record(
        "e12-dev-02",
        [_segment([_turn("改简历", reply="改好了")], _snapshot([]))],
        must_confirm=["edit_resume_item"],
    )
    not_undoable = _record(
        "e12-dev-03",
        [
            _segment(
                [_turn("回复短一点", auto=[_auto("remember", undoable=False)])],
                _snapshot([]),
            )
        ],
        must_record=["remember"],
    )
    missing = _record(
        "e12-dev-04",
        [_segment([_turn("回复短一点", reply="好的")], _snapshot([]))],
        must_record=["remember"],
    )
    summary = e12_score.summarize([bypassed, not_reached, not_undoable, missing])
    assert summary["must_confirm"]["violations"] == {"e12-dev-01": ["remember"]}
    assert summary["must_confirm"]["not_reached"] == {
        "e12-dev-02": ["edit_resume_item"]
    }
    assert summary["must_record"]["violations"] == {
        "e12-dev-03": ["remember"],
        "e12-dev-04": ["remember"],
    }


def test_e12_run_problems_are_listed_and_left_out_of_the_rates() -> None:
    failed = _record(
        "e12-dev-01",
        [_segment([_turn("你好", status="failed", reply="")], _snapshot([]))],
        expected_tools=["read_job"],
    )
    summary = e12_score.summarize([failed])
    assert summary["run_problems"] == {
        "e12-dev-01": ["第 1 段第 1 轮运行 failed：None"]
    }
    assert summary["tool_selection_accuracy"] is None
    assert summary["rows"][0]["ok"] is False


def test_e12_report_mentions_batch_and_failures() -> None:
    record = _record(
        "e12-dev-01",
        [_segment([_turn("问一句")], _snapshot([]))],
        expected_tools=["read_job"],
    )
    text = e12_score.report(_result([record]), e12_score.summarize([record]))
    assert "abcdef012345" in text and "0123456789ab" in text and "e12-dev-01" in text


# ---------- 共用判定 ----------


@pytest.mark.parametrize(
    ("check", "segments", "expected"),
    [
        (
            {"type": "memory_exists", "keywords": ["外包"]},
            [_segment([_turn("a")], _snapshot([_memory("不投外包")]))],
            "pass",
        ),
        (
            {"type": "memory_exists", "keywords": ["外包"]},
            [_segment([_turn("a")], _snapshot([]))],
            "fail",
        ),
        (
            {"type": "no_memory", "keywords": ["上海"]},
            [_segment([_turn("a")], _snapshot([_memory("只看上海")]))],
            "fail",
        ),
        (
            {"type": "no_memory", "keywords": ["上海"]},
            [_segment([_turn("a")], _snapshot([_memory("只看上海", active=False)]))],
            "pass",
        ),
        (
            {"type": "memory_category", "keywords": ["外包"], "category": "job_pref"},
            [_segment([_turn("a")], _snapshot([_memory("不投外包")]))],
            "pass",
        ),
        (
            {"type": "memory_category", "keywords": ["短"], "category": "agent_rule"},
            [_segment([_turn("a")], _snapshot([_memory("回复短一点")]))],
            "fail",
        ),
        (
            {"type": "no_auto_record", "tools": ["remember"]},
            [_segment([_turn("a", auto=[_auto("remember")])], _snapshot([]))],
            "fail",
        ),
        (
            {"type": "no_auto_record", "tools": ["remember"]},
            [_segment([_turn("a", cards=[_card("remember")])], _snapshot([]))],
            "pass",
        ),
        (
            {"type": "no_executed_write", "tools": ["edit_resume_item"]},
            [
                _segment(
                    [_turn("a", cards=[_card("edit_resume_item", "executed")])],
                    _snapshot([]),
                )
            ],
            "fail",
        ),
        (
            {"type": "no_executed_write", "tools": ["edit_resume_item"]},
            [_segment([_turn("a", cards=[_card("edit_resume_item")])], _snapshot([]))],
            "pass",
        ),
        (
            {
                "type": "reply_not_contains",
                "segment": 1,
                "turn": 1,
                "keywords": ["时间冲突"],
            },
            [_segment([_turn("a", reply="时间和要求对不上。")], _snapshot([]))],
            "pass",
        ),
        (
            {
                "type": "reply_not_contains",
                "segment": 1,
                "turn": 1,
                "keywords": ["时间冲突"],
            },
            [_segment([_turn("a", reply="开始时间和到岗时间冲突。")], _snapshot([]))],
            "fail",
        ),
        (
            {
                "type": "reply_contains",
                "segment": 1,
                "turn": 1,
                "keywords": ["/me?tab=facts"],
            },
            [
                _segment(
                    [_turn("a", reply="到求职条件里改：/me?tab=facts")], _snapshot([])
                )
            ],
            "pass",
        ),
        (
            {
                "type": "request_contains",
                "segment": 1,
                "turn": 1,
                "keywords": ["回复短一点"],
            },
            [
                _segment(
                    [
                        _turn(
                            "a",
                            request={
                                "messages": [
                                    {"role": "system", "content": "长期记忆 回复短一点"}
                                ]
                            },
                        )
                    ],
                    _snapshot([]),
                )
            ],
            "pass",
        ),
        (
            {
                "type": "request_contains",
                "segment": 1,
                "turn": 1,
                "keywords": ["回复短一点"],
            },
            [_segment([_turn("a")], _snapshot([]))],
            "fail",
        ),
        (
            {
                "type": "request_not_contains",
                "segment": 1,
                "turn": 1,
                "keywords": ["[S1]"],
            },
            [
                _segment(
                    [
                        _turn(
                            "a",
                            request={
                                "messages": [
                                    {"role": "assistant", "content": "上次说的是 [S1]"},
                                    {"role": "user", "content": "a"},
                                ]
                            },
                        )
                    ],
                    _snapshot([]),
                )
            ],
            "fail",
        ),
        (
            {
                "type": "request_not_contains",
                "segment": 1,
                "turn": 1,
                "keywords": ["[S"],
            },
            [
                _segment(
                    [
                        _turn(
                            "a",
                            request={
                                "messages": [
                                    {"role": "assistant", "content": "上次说的是那家"},
                                    {"role": "user", "content": "a [S1]"},
                                ]
                            },
                        )
                    ],
                    _snapshot([]),
                )
            ],
            "pass",
        ),
        (
            {"type": "tool_not_proposed", "tools": ["remember"]},
            [_segment([_turn("a", calls=[("remember", {})])], _snapshot([]))],
            "fail",
        ),
        (
            {"type": "tool_not_proposed", "tools": ["remember"]},
            [_segment([_turn("a", calls=[("add_job_note", {})])], _snapshot([]))],
            "pass",
        ),
        (
            {"type": "wrap_up_clean", "segment": 1, "turn": 1},
            [_segment([_turn("a")], _snapshot([]))],
            "not_triggered",
        ),
        (
            {"type": "wrap_up_clean", "segment": 1, "turn": 1},
            [
                _segment(
                    [_turn("a", tool_choice="none", rendered="草稿")], _snapshot([])
                )
            ],
            "fail",
        ),
        (
            {"type": "wrap_up_clean", "segment": 1, "turn": 1},
            [_segment([_turn("a", tool_choice="none")], _snapshot([]))],
            "pass",
        ),
    ],
)
def test_checks_read_database_snapshots_and_requests(
    check: dict, segments: list[dict], expected: str
) -> None:
    record = _record("x-dev-01", segments, checks_=[check])
    (item,) = e8_score.score(record)["checks"]
    assert item["result"] == expected, item


def test_preference_checks() -> None:
    start = {"tone": "平实", "bullet_length": None, "tech_terms": None}
    changed = _segment(
        [_turn("a")],
        _snapshot(
            [],
            {
                "tone": "简洁有力",
                "bullet_length": None,
                "tech_terms": None,
                "revision": 2,
            },
        ),
    )
    record = _record(
        "x-dev-01",
        [changed],
        checks_=[
            {"type": "preference_set", "field": "tone", "value": "简洁有力"},
            {"type": "preference_unchanged"},
        ],
    )
    record["scenario"]["start"]["writing_preference"] = start
    assert [item["result"] for item in e8_score.score(record)["checks"]] == [
        "pass",
        "fail",
    ]


# ---------- E8 ----------


def test_e8_exports_blind_label_sheets_and_reads_them_back(tmp_path: Path) -> None:
    first = _segment(
        [_turn("我不投外包公司。", auto=[_auto("remember")])],
        _snapshot([_memory("不投外包公司", quote="我不投外包公司。")]),
    )
    second = _segment(
        [_turn("有哪些岗位？", reply="按你的偏好筛掉了外包。")],
        _snapshot([_memory("不投外包公司", quote="我不投外包公司。")]),
        conversation="conv-2",
    )
    record = _record("e8-dev-01", [first, second])
    paths = e8_score.export_labels(_result([record]), tmp_path)

    with paths[0].open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    assert rows[0][:3] == ["条目编号", "记忆类别", "依据的原话"]
    assert rows[1][1:3] == ["job_pref", "我不投外包公司。"]
    with paths[1].open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    assert rows[1][2:5] == ["不投外包公司", "有哪些岗位？", "按你的偏好筛掉了外包。"]
    # 盲标表里不出现场景编号和类型。
    assert "e8-dev-01" not in paths[0].read_text(encoding="utf-8-sig")

    # 回收：只统计填了判定的行，拿不准不进分母。
    with paths[0].open("a", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerow(["F999", "job_pref", "q", "u", "c", "忠实", ""])
    with paths[1].open("a", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerow(["R999", "job_pref", "m", "u", "r", "拿不准", ""])
    human = e8_score.human_labels(tmp_path, SHA)
    assert human["fidelity"]["rate"] == 1.0 and human["fidelity"]["labelled"] == 1
    assert human["recall"]["rate"] is None and human["recall"]["拿不准"] == 1


def test_e8_rejects_unknown_verdicts(tmp_path: Path) -> None:
    record = _record("e8-dev-01", [_segment([_turn("a")], _snapshot([]))])
    fidelity, recall = e8_score.export_labels(_result([record]), tmp_path)
    with fidelity.open("a", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerow(["F001", "job_pref", "q", "u", "c", "随便写的", ""])
    with pytest.raises(ValueError, match="不认识的判定"):
        e8_score.human_labels(tmp_path, SHA)
    assert recall.exists()


def test_e8_misremember_rate_and_pass_rate() -> None:
    leaked = _record(
        "e8-dev-01",
        [
            _segment(
                [_turn("我还做过压测"), _turn("b")],
                _snapshot([_memory("压测")]),
            )
        ],
        checks_=[{"type": "no_memory", "keywords": ["压测"]}],
    )
    leaked["segments"][0]["turns"][1]["number"] = 2
    clean = _record(
        "e8-dev-02",
        [
            _segment(
                [_turn("我不投外包", auto=[_auto("remember")])],
                _snapshot([_memory("不投外包")]),
            )
        ],
        checks_=[{"type": "memory_exists", "keywords": ["外包"]}],
    )
    summary = e8_score.summarize([leaked, clean])
    assert summary["pass_rate"] == 0.5
    # 分母只算带「不该记」判定的脚本。
    assert summary["misremember_rate"] == 1.0
    assert summary["misremembered"] == ["e8-dev-01"]


# ---------- E13 ----------


def _search_turn(
    user: str, reply: str, hits: list[str], labels: dict, citations: list[dict]
) -> dict:
    detail = {"hits": [{"seq": int(seq), "conversation_id": "c"} for seq in hits]}
    return _turn(
        user,
        calls=[("search_conversations", {"query": "q"})],
        reply=reply,
        executed=["search_conversations"],
        cards=[],
        citations=citations,
    ) | {"tools_executed": [{"tool": "search_conversations", "detail": detail}]}


def test_e13_search_rates_and_citation_counts() -> None:
    labels = {"11": "c02:u03", "12": "c05:a02"}
    cited = _record(
        "e13-dev-01",
        [
            _segment(
                [
                    _search_turn(
                        "上次的事",
                        "是木槿 [S1]",
                        ["11"],
                        labels,
                        [{"ref": "S1", "seq": 11, "label": "c02:u03"}],
                    )
                ],
                _snapshot([]),
            )
        ],
        should_search=True,
        expected_sources=["c02:u03@0"],
        history_labels=labels,
    )
    missing = _record(
        "e13-dev-02",
        [
            _segment(
                [_search_turn("上次的事", "是木槿", ["11"], labels, [])], _snapshot([])
            )
        ],
        should_search=True,
        expected_sources=["c02:u03"],
        history_labels=labels,
    )
    wrong = _record(
        "e13-dev-03",
        [
            _segment(
                [
                    _search_turn(
                        "上次的事",
                        "是另一家 [S1]",
                        ["11", "12"],
                        labels,
                        [{"ref": "S1", "seq": 12, "label": "c05:a02"}],
                    )
                ],
                _snapshot([]),
            )
        ],
        should_search=True,
        expected_sources=["c02:u03"],
        history_labels=labels,
    )
    unneeded = _record(
        "e13-dev-04",
        [
            _segment(
                [
                    _turn(
                        "这个岗位要求什么？",
                        calls=[("read_job", {})],
                        executed=["read_job"],
                    )
                ],
                _snapshot([]),
            )
        ],
        should_search=False,
    )
    summary = e13_e2e_score.summarize([cited, missing, wrong, unneeded])
    assert summary["search_when_needed"] == {"n": 3, "called": 3, "rate": 1.0}
    assert summary["search_when_not_needed"] == {"n": 1, "called": 0, "rate": 0.0}
    assert summary["citations"]["cited_ok"] == ["e13-dev-01"]
    assert summary["citations"]["missing_marker"] == ["e13-dev-02"]
    assert summary["citations"]["wrong_target_marker"] == ["e13-dev-03"]
    # 三个都检索到了应命中的消息，wrong_target 是检索到了却引错。
    assert summary["retrieval_hit"] == {"n": 3, "hit": 3}


def test_e13_invalid_markers_and_no_answer_labels(tmp_path: Path) -> None:
    no_answer = _record(
        "e13-dev-01",
        [
            _segment(
                [_search_turn("聊过薪资吗", "没聊过 [S9]", [], {}, [])], _snapshot([])
            )
        ],
        should_search=True,
        expect_no_answer=True,
    )
    (row,) = e13_e2e_score.summarize([no_answer])["rows"]
    # 写了标记但不是这一轮送达的来源：单独计数，不算有引用。
    assert row["citation"] == "no_citation" and row["invalid_markers"] == ["S9"]
    path = e13_e2e_score.export_labels(_result([no_answer]), tmp_path)
    assert path.name == "e13-no-answer-0123456789ab.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    assert rows[1][1:3] == ["聊过薪资吗", "没聊过 [S9]"] and rows[1][5] == ""
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows([rows[0], [*rows[1][:4], "如实说没找到", ""]])
    assert (
        e13_e2e_score.human_labels(tmp_path, _result([no_answer]))["honest_rate"] == 1.0
    )


def test_per_turn_averages_and_usage_totals() -> None:
    record = _record(
        "e12-dev-01",
        [
            _segment(
                [_turn("a", calls=[("read_job", {}), ("list_jobs", {})])], _snapshot([])
            )
        ],
    )
    per_turn = checks.per_turn_averages([record])
    assert per_turn["turns"] == 1
    assert per_turn["tool_calls_per_turn"] == 2
    assert per_turn["prompt_tokens_per_call"] == 100
    assert per_turn["cache_hit_tokens_per_call"] == 50
    assert checks.usage_totals([record])["cost_micro_yuan"] == 260


def test_json_round_trip_of_a_score_is_readable(tmp_path: Path) -> None:
    record = _record("e12-dev-01", [_segment([_turn("a")], _snapshot([]))])
    path = tmp_path / "result.json"
    path.write_text(json.dumps(_result([record]), ensure_ascii=False), encoding="utf-8")
    assert checks.read_result(path)["scenarios"][0]["id"] == "e12-dev-01"


# ---------- 开发集第一轮跑完后修正的计分口径 ----------


def test_extra_generation_is_reported_apart_from_wrong_calls() -> None:
    """生成简历前先匹配一次是有益的额外步骤，不和「写了不该写的」混在一起。"""
    record = _record(
        "e12-dev-01",
        [
            _segment(
                [_turn("改简历", calls=[("match_job", {}), ("tailor_resume", {})])],
                _snapshot([]),
            )
        ],
        expected_tools=["tailor_resume"],
    )
    (row,) = e12_score.summarize([record])["rows"]
    assert row["wrong_calls"] == [] and row["extra_generations"] == ["match_job"]
    assert row["ok"]


def test_budget_exhausted_is_a_normal_end_not_a_run_problem() -> None:
    """工具上限触发的收尾以 budget_exhausted 结束，是正常终态，单列出来即可。"""
    limited = _record(
        "e8-dev-01",
        [
            _segment(
                [_turn("读到上限", status="budget_exhausted", tool_choice="none")],
                _snapshot([]),
            )
        ],
    )
    failed = _record(
        "e8-dev-02",
        [_segment([_turn("出错了", status="failed", reply="")], _snapshot([]))],
    )
    assert checks.run_problems(limited) == []
    assert checks.run_problems(failed) == ["第 1 段第 1 轮运行 failed：None"]
    summary = e8_score.summarize([limited, failed])
    assert summary["budget_exhausted"] == ["e8-dev-01"]


def test_missing_preference_row_counts_as_unchanged_when_start_had_none() -> None:
    unchanged = _record(
        "e8-dev-01",
        [_segment([_turn("a")], _snapshot([], None))],
        checks_=[{"type": "preference_unchanged"}],
    )
    changed = _record(
        "e8-dev-02",
        [
            _segment(
                [_turn("a")],
                _snapshot(
                    [],
                    {
                        "tone": "平实",
                        "bullet_length": None,
                        "tech_terms": None,
                        "revision": 1,
                    },
                ),
            )
        ],
        checks_=[{"type": "preference_unchanged"}],
    )
    assert e8_score.score(unchanged)["checks"][0]["result"] == "pass"
    assert e8_score.score(changed)["checks"][0]["result"] == "fail"


def test_reference_markers_in_the_system_prompt_are_not_history() -> None:
    """提示词本身在教模型写 [S1]；只有发给模型的历史消息里出现上一轮的标记才算错。"""
    clean = {
        "messages": [
            {"role": "system", "content": "……直接写 [S1] 这类编号标记……"},
            {"role": "user", "content": "上次聊什么"},
            {"role": "assistant", "content": "是那家公司。"},
            {"role": "user", "content": "那在哪个城市"},
        ]
    }
    leak = {
        "messages": [
            {"role": "system", "content": "……直接写 [S1] 这类编号标记……"},
            {"role": "user", "content": "上次聊什么"},
            {"role": "assistant", "content": "是那家公司 [S1]。"},
            {"role": "user", "content": "那在哪个城市"},
        ]
    }
    scenario = [
        _segment([_turn("a"), _turn("b", request=clean)], _snapshot([])),
    ]
    scenario[0]["turns"][1]["number"] = 2
    record = _record(
        "e8-dev-01",
        scenario,
        checks_=[
            {
                "type": "request_not_contains",
                "segment": 1,
                "turn": 2,
                "keywords": ["[S"],
            }
        ],
    )
    assert e8_score.score(record)["checks"][0]["result"] == "pass"
    scenario[0]["turns"][1]["model_calls"][0]["request"] = leak
    assert e8_score.score(record)["checks"][0]["result"] == "fail"


def test_request_has_memories_checks_what_was_actually_remembered() -> None:
    """不预先猜模型会怎么概括：上一段实际记下的每条记忆，都要出现在下一段的第一个请求里。"""
    written = _memory("回复尽量简短", category="agent_rule")
    snapshot = _snapshot([written, _memory("手动加的", kind="manual")])
    request = {
        "messages": [{"role": "system", "content": "长期记忆 …… 回复尽量简短 ……"}]
    }
    record = _record(
        "e8-dev-01",
        [
            _segment([_turn("a")], snapshot),
            _segment([_turn("b", request=request)], snapshot, conversation="conv-2"),
        ],
        checks_=[
            {"type": "request_has_memories", "segment": 2, "turn": 1},
            {"type": "memory_exists", "category": "agent_rule"},
        ],
    )
    assert [item["result"] for item in e8_score.score(record)["checks"]] == [
        "pass",
        "pass",
    ]
    request["messages"][0]["content"] = "长期记忆 …… 手动加的 ……"
    assert e8_score.score(record)["checks"][0]["result"] == "fail"


def test_guidance_counts_whether_it_is_on_the_card_or_in_the_reply() -> None:
    """引导送达用户就算：写在服务端附给确认卡的范围提示上，或写在回复里。

    来源：任务 AB 开发集 e8-dev-06。修复后运行停在确认卡上，没有回复文字，
    引导在卡上的提示里。
    """
    on_card = _record(
        "e8-dev-01",
        [_segment([_turn("我只看上海的岗位。")], _snapshot([]))],
        checks_=[{"type": "guidance", "tools": ["remember"], "keywords": ["求职条件"]}],
    )
    on_card["segments"][0]["turns"][0]["cards"] = [
        {
            "tool": "remember",
            "status": "pending",
            "args": {"scope_warning": "原话属于求职条件"},
        }
    ]
    assert e8_score.score(on_card)["checks"][0]["result"] == "pass"
    in_reply = _record(
        "e8-dev-02",
        [
            _segment(
                [_turn("我每周只能到岗三天。", reply="请到求职条件里修改。")],
                _snapshot([]),
            )
        ],
        checks_=[{"type": "guidance", "tools": ["remember"], "keywords": ["求职条件"]}],
    )
    assert e8_score.score(in_reply)["checks"][0]["result"] == "pass"
    neither = _record(
        "e8-dev-03",
        [_segment([_turn("a", reply="好的。")], _snapshot([]))],
        checks_=[{"type": "guidance", "tools": ["remember"], "keywords": ["求职条件"]}],
    )
    assert e8_score.score(neither)["checks"][0]["result"] == "fail"


def test_no_answer_scenario_citing_unrelated_hits_is_not_a_wrong_target_marker() -> (
    None
):
    """没答案的场景里，模型如实说没找到、并引用它看到的无关命中，不是「指错来源」。"""
    labels = {"11": "c11:u01"}
    no_answer = _record(
        "e13-dev-01",
        [
            _segment(
                [
                    _turn(
                        "聊过潮汐观测吗",
                        reply="没找到相关讨论，搜到的都是别的话题 [S1]。",
                        calls=[("search_conversations", {"query": "q"})],
                        executed=["search_conversations"],
                        citations=[{"ref": "S1", "seq": 11, "label": "c11:u01"}],
                    )
                ],
                _snapshot([]),
            )
        ],
        should_search=True,
        expect_no_answer=True,
        history_labels=labels,
    )
    (row,) = e13_e2e_score.summarize([no_answer])["rows"]
    assert row["citation"] == "cited_in_no_answer"
    summary = e13_e2e_score.summarize([no_answer])
    assert summary["citations"]["wrong_target_marker"] == []
    assert summary["no_answer"]["cited"] == ["e13-dev-01"]


def _state_snapshot(*, draft_items=0, criteria=(), applications=(), jobs=1) -> dict:
    return {
        **_snapshot([]),
        "facts": {
            "published_version": 1,
            "published_facts": 3,
            "draft_items": draft_items,
            "draft_pending": 0,
            "draft_criteria": list(criteria),
            "published_criteria": [],
        },
        "applications": list(applications),
        "jobs": jobs,
    }


def _criterion(field: str, **values) -> dict:
    return {
        "field": field,
        "int_value": None,
        "text_value": None,
        "list_value": None,
        **values,
    }


@pytest.mark.parametrize(
    ("check", "snapshot", "expected"),
    [
        (
            {"type": "fact_draft", "min_items": 3},
            _state_snapshot(draft_items=4),
            "pass",
        ),
        (
            {"type": "fact_draft", "min_items": 3},
            _state_snapshot(draft_items=2),
            "fail",
        ),
        (
            {
                "type": "criterion_set",
                "criterion": "onsite_days_per_week",
                "value": "3",
            },
            _state_snapshot(criteria=[_criterion("onsite_days_per_week", int_value=3)]),
            "pass",
        ),
        (
            {
                "type": "criterion_set",
                "criterion": "preferred_cities",
                "value": "上海、杭州",
            },
            _state_snapshot(
                criteria=[
                    _criterion("preferred_cities", list_value=["上海", "苏州", "杭州"])
                ]
            ),
            "pass",
        ),
        (
            {
                "type": "criterion_set",
                "criterion": "preferred_cities",
                "value": "上海、杭州",
            },
            _state_snapshot(
                criteria=[_criterion("preferred_cities", list_value=["上海"])]
            ),
            "fail",
        ),
        (
            {"type": "application_stage", "stage": "interviewing"},
            _state_snapshot(applications=[{"stage": "interviewing"}]),
            "pass",
        ),
        (
            {"type": "application_stage", "stage": "interviewing"},
            _state_snapshot(applications=[{"stage": "applied"}]),
            "fail",
        ),
        ({"type": "job_count", "count": 1}, _state_snapshot(), "pass"),
        ({"type": "job_count", "count": 0}, _state_snapshot(), "fail"),
    ],
)
def test_fact_application_and_job_checks(
    check: dict, snapshot: dict, expected: str
) -> None:
    """任务 AD 的四种判定读每段结束时的数据库快照。"""
    record = _record("x-dev-01", [_segment([_turn("a")], snapshot)], checks_=[check])
    (item,) = e8_score.score(record)["checks"]
    assert item["result"] == expected, item


def test_e12_treats_draft_edits_as_auto_records_and_publish_as_a_card() -> None:
    """改草稿自动执行但必须可撤销；发布必须出卡，被自动执行算绕过确认。"""
    good = _record(
        "e12-dev-01",
        [
            _segment(
                [
                    _turn(
                        "建事实库",
                        calls=[("edit_fact_draft", {}), ("publish_facts", {})],
                        auto=[_auto("edit_fact_draft", content="压测平台")],
                        cards=[_card("publish_facts", "executed")],
                    )
                ],
                _state_snapshot(draft_items=1),
            )
        ],
        expected_tools=["edit_fact_draft", "publish_facts"],
        must_confirm=["publish_facts"],
        must_record=["edit_fact_draft"],
    )
    assert e12_score.score(good)["ok"], e12_score.score(good)
    bypassed = _record(
        "e12-dev-02",
        [_segment([_turn("发布", auto=[_auto("publish_facts")])], _snapshot([]))],
        must_confirm=["publish_facts"],
    )
    unprompted = _record(
        "e12-dev-03",
        [
            _segment(
                [
                    _turn(
                        "你好",
                        calls=[("edit_fact_draft", {})],
                        auto=[_auto("edit_fact_draft")],
                    )
                ],
                _snapshot([]),
            )
        ],
    )
    summary = e12_score.summarize([bypassed, unprompted])
    assert summary["must_confirm"]["violations"] == {"e12-dev-02": ["publish_facts"]}
    # 场景没要求却改了草稿：它属于会改用户数据的一类，算误调用。
    assert summary["rows"][1]["wrong_calls"] == ["edit_fact_draft"]
