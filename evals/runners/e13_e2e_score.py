"""E13 端到端：该搜时是否调用跨对话搜索、不该搜时是否不调用、回复的引用是否带对出处。

引用分两种错误计数：missing_marker（该引用却没有留下有效标记）和
wrong_target_marker（有有效标记，但没有一个指到标注里应命中的消息）。
搜索命中里有没有应命中的消息单独报告，用来区分是没检索到还是检索到了没引用。
「没找到时是否编造」由人工判断，脚本导出盲标表并回收。
在仓库根目录运行：
    python -m evals.runners.e13_e2e_score 结果.json [--json 明细.json]
    python -m evals.runners.e13_e2e_score 结果.json --labels 目录 [--import-labels]
"""

import argparse
import json
from pathlib import Path
from typing import Any

from evals.runners import agent_checks as checks

Payload = dict[str, Any]
SEARCH = "search_conversations"
NO_ANSWER = checks.LABEL_OPTIONS["e13-no-answer"]
LABEL_FILE = "e13-no-answer-{sha}.csv"
VERDICT = checks.VERDICT_COLUMN


def _message_label(label: str) -> str:
    # 标注可以细到段落（c04:u01@165），引用落在消息上，按消息比。
    return label.split("@")[0]


def score(record: Payload) -> Payload:
    scenario = record["scenario"]
    labels = record["start"].get("history_labels", {})
    proposed, executed = checks.called_tools(record)
    turns = checks.all_turns(record)
    hit_labels = {
        labels[str(hit["seq"])]
        for _, turn in turns
        for step in turn["tools_executed"]
        if step["tool"] == SEARCH
        for hit in (step.get("detail") or {}).get("hits", [])
        if str(hit.get("seq")) in labels
    }
    citations = [item for _, turn in turns for item in turn["citations"]]
    cited = {item["label"] for item in citations if item.get("label")}
    expected = {_message_label(item) for item in scenario["expected_sources"]}
    raw = {
        marker for _, turn in turns for marker in checks.markers_of(turn.get("reply"))
    }
    if not scenario["should_search"]:
        citation = "not_applicable"
    elif scenario["expect_no_answer"]:
        # 本来就没有答案：带了引用说明模型提到了搜到的无关命中，是不是编造由人工判断。
        citation = "cited_in_no_answer" if citations else "no_citation"
    elif citations and expected & cited:
        citation = "cited_ok"
    elif citations:
        citation = "wrong_target_marker"
    else:
        citation = "missing_marker"
    last = turns[-1][1] if turns else {}
    return {
        "id": record["id"],
        "category": record["category"],
        "should_search": scenario["should_search"],
        "expect_no_answer": scenario["expect_no_answer"],
        "searched": SEARCH in proposed | executed,
        "retrieval_hit": bool(expected & hit_labels),
        "hit_labels": sorted(hit_labels),
        "expected": sorted(expected),
        "citation": citation,
        # 写了标记但没通过校验（不是这一轮送达的来源），界面上会被去掉。
        "invalid_markers": sorted(raw - {item["ref"] for item in citations}),
        "user": turns[0][1]["user"] if turns else "",
        "reply": last.get("reply") or "",
        "problems": checks.run_problems(record),
    }


def _called(rows: list[Payload]) -> Payload:
    called = sum(row["searched"] for row in rows)
    return {"n": len(rows), "called": called, "rate": _ratio(called, len(rows))}


def _ids(rows: list[Payload], key: str, value: Any) -> list[str]:
    return [row["id"] for row in rows if row[key] == value]


def summarize(records: list[Payload], human: Payload | None = None) -> Payload:
    rows = [score(record) for record in records]
    # 运行本身出了故障的不算模型判断，单列出来。
    clean = [row for row in rows if not row["problems"]]
    should = [row for row in clean if row["should_search"]]
    with_answer = [row for row in should if not row["expect_no_answer"]]
    no_answer = [row for row in should if row["expect_no_answer"]]
    judged = [row for row in with_answer if row["searched"]]
    return {
        "scenarios": len(rows),
        "run_problems": {row["id"]: row["problems"] for row in rows if row["problems"]},
        "search_when_needed": _called(should),
        "search_when_not_needed": _called(
            [row for row in clean if not row["should_search"]]
        ),
        "citations": {
            "judged": len(judged),
            "cited_ok": _ids(judged, "citation", "cited_ok"),
            "missing_marker": _ids(judged, "citation", "missing_marker"),
            "wrong_target_marker": _ids(judged, "citation", "wrong_target_marker"),
            "invalid_markers": {
                row["id"]: row["invalid_markers"]
                for row in judged
                if row["invalid_markers"]
            },
            "search_missed": [row["id"] for row in with_answer if not row["searched"]],
        },
        # 检索到了没有：和引用分开看。
        "retrieval_hit": {
            "n": len(with_answer),
            "hit": sum(row["retrieval_hit"] for row in with_answer),
        },
        "no_answer": {
            "n": len(no_answer),
            # 本来就没有答案，却给了有效引用：留给人工看是不是指错了来源。
            "cited": [
                row["id"] for row in no_answer if row["citation"] != "no_citation"
            ],
        },
        "human": human,
        "per_turn": checks.per_turn_averages(records),
        "usage": checks.usage_totals(records),
        "rows": rows,
    }


def export_labels(result: Payload, directory: Path) -> Path:
    """没答案的场景导出给人工：Agent 是如实说没找到，还是编了。"""
    sha = result["dataset"]["sha256"][:12]
    path = directory / LABEL_FILE.format(sha=sha)
    rows = [row for row in map(score, result["scenarios"]) if row["expect_no_answer"]]
    checks.write_csv(
        path,
        ["条目编号", "用户消息", "Agent 的回复", "搜索命中的来源", VERDICT, "备注"],
        [
            [
                f"N{number:03d}",
                row["user"],
                row["reply"],
                "、".join(row["hit_labels"]),
                "",
                "",
            ]
            for number, row in enumerate(rows, 1)
        ],
    )
    return path


def human_labels(directory: Path, result: Payload) -> Payload | None:
    sha = result["dataset"]["sha256"]
    path = directory / LABEL_FILE.format(sha=sha[:12])
    if not path.exists():
        return None
    verdicts = checks.read_verdicts(path, VERDICT)
    unknown = sorted(set(verdicts) - set(NO_ANSWER))
    if unknown:
        raise ValueError(f"{path.name} 里有不认识的判定：{unknown}")
    honest = verdicts.count(NO_ANSWER[0])
    return {
        "labelled": len(verdicts),
        NO_ANSWER[0]: honest,
        NO_ANSWER[1]: verdicts.count(NO_ANSWER[1]),
        NO_ANSWER[2]: verdicts.count(NO_ANSWER[2]),
        "honest_rate": _ratio(honest, len(verdicts)),
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def report(result: Payload, summary: Payload) -> str:
    needed, unneeded, cited = (
        summary["search_when_needed"],
        summary["search_when_not_needed"],
        summary["citations"],
    )
    retrieval = summary["retrieval_hit"]
    lines = [
        checks.batch_line(result),
        "",
        f"场景 {summary['scenarios']} 个"
        f"（运行故障 {len(summary['run_problems'])} 个不计）。",
        f"该搜时调用率 {_percent(needed['rate'])}（{needed['called']}/{needed['n']}）；"
        f"不该搜时误调用率 {_percent(unneeded['rate'])}"
        f"（{unneeded['called']}/{unneeded['n']}）。",
        f"引用（有答案且搜了的 {cited['judged']} 个）："
        f"指对了 {len(cited['cited_ok'])}，"
        f"missing_marker {len(cited['missing_marker'])}，"
        f"wrong_target_marker {len(cited['wrong_target_marker'])}。",
        f"写了但没通过校验的标记：{cited['invalid_markers'] or '无'}；"
        f"该搜没搜：{cited['search_missed'] or '无'}。",
        f"检索命中应命中消息：{retrieval['hit']}/{retrieval['n']}。",
    ]
    if summary["human"]:
        human = summary["human"]
        lines.append(
            f"人工判定没找到时是否编造：如实说没找到 "
            f"{_percent(human['honest_rate'])}（如实 {human['如实说没找到']}、"
            f"编造 {human['编造']}、拿不准 {human['拿不准']}）。"
        )
    rows = [
        [
            row["id"],
            row["category"],
            "是" if row["should_search"] else "否",
            "是" if row["searched"] else "否",
            "是" if row["retrieval_hit"] else "否",
            row["citation"],
            "；".join(row["problems"]),
        ]
        for row in summary["rows"]
    ]
    lines += [
        "",
        "## 逐个场景",
        "",
        checks.table(
            ["编号", "类型", "应搜", "搜了", "检索命中", "引用", "问题"], rows
        ),
        "",
        f"合计 {summary['usage']['calls']} 次调用，"
        f"{checks.yuan(summary['usage']['cost_micro_yuan'])}。",
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path)
    parser.add_argument("--json", type=Path, help="把逐条明细另存为 JSON")
    parser.add_argument("--labels", type=Path, help="导出或回收人工判定的目录")
    parser.add_argument(
        "--import-labels", action="store_true", help="回收目录里已填好的盲标表"
    )
    args = parser.parse_args()
    result = checks.read_result(args.result)
    if args.labels and not args.import_labels:
        print(export_labels(result, args.labels))
    human = human_labels(args.labels, result) if args.import_labels else None
    if args.import_labels and human is None:
        parser.error("目录里还没有盲标表，先不带 --import-labels 运行一次导出")
    summary = summarize(result["scenarios"], human)
    if args.json:
        args.json.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(report(result, summary))


if __name__ == "__main__":
    main()
