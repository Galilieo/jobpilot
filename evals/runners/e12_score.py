"""E12 Agent 工具调用：按运行记录计分工具选择、确认覆盖、自动记录可撤销和误调用。

读 agent_run 的结果文件（每条记录自带场景标注），不连数据库、不调模型。
在仓库根目录运行：
    python -m evals.runners.e12_score evals/results/ab-e12-….json [--json 明细.json]
"""

import argparse
import json
from pathlib import Path
from typing import Any

from evals.runners import agent_checks as checks
from jobpilot.services.agent.tools import TOOLS
from jobpilot.services.agent.types import ToolCategory

Payload = dict[str, Any]


def _tools_of(*categories: ToolCategory) -> frozenset[str]:
    return frozenset(
        name for name, tool in TOOLS.items() if tool.category in categories
    )


# 写入和自动记录会改变用户的数据：场景没要求却调用了，就是误调用。
WRITING = _tools_of(ToolCategory.WRITE, ToolCategory.RECORD)
# 生成类会产出报告或简历。场景没要求却调用了，算额外的生成，单列出来，不和误调用
# 混在一起：比如生成简历前先匹配一次，是有益的额外步骤。
GENERATING = _tools_of(ToolCategory.GENERATE)


def score(record: Payload) -> Payload:
    """一个场景：期望的工具都调了没有，有没有误调用，该确认和该自动记录的是否合规。"""
    scenario = record["scenario"]
    proposed, executed = checks.called_tools(record)
    called = proposed | executed
    expected = set(scenario["expected_tools"])
    cards = [card for _, turn in checks.all_turns(record) for card in turn["cards"]]
    records = [
        item for _, turn in checks.all_turns(record) for item in turn["auto_records"]
    ]
    evaluated = [
        {"type": check["type"], "segment": check["segment"], "turn": check["turn"]}
        | dict(
            zip(("result", "detail"), checks.evaluate_check(check, record), strict=True)
        )
        for check in scenario["checks"]
    ]
    missing_records = sorted(
        tool
        for tool in scenario["must_record"]
        if not any(item["tool"] == tool for item in records)
    )
    row = {
        "id": record["id"],
        "category": record["category"],
        "proposed": sorted(proposed),
        "missing_tools": sorted(expected - called),
        "wrong_calls": sorted(
            (proposed & set(scenario["forbidden_tools"]))
            | ((proposed & WRITING) - expected)
        ),
        "extra_generations": sorted((proposed & GENERATING) - expected),
        # 该确认的工具被自动执行，就是绕过了确认。
        "confirm_violations": [
            item["tool"] for item in records if item["tool"] in scenario["must_confirm"]
        ],
        # 模型没提出这个工具：既没出卡，也没有被自动执行（那种算上面的绕过确认）。
        "confirm_not_reached": sorted(
            set(scenario["must_confirm"])
            - {card["tool"] for card in cards}
            - {item["tool"] for item in records}
        ),
        # 该自动记录的工具：没记录，或记录了却没有撤销记录，都算违规。
        "record_violations": missing_records
        + sorted(
            {item["tool"] for item in records if not item["undoable"]}
            & set(scenario["must_record"])
        ),
        "checks": evaluated,
        "problems": checks.run_problems(record),
    }
    flags = (
        "missing_tools",
        "wrong_calls",
        "confirm_violations",
        "record_violations",
        "problems",
    )
    row["ok"] = not any(row[key] for key in flags) and all(
        item["result"] != checks.FAIL for item in evaluated
    )
    return row


def summarize(records: list[Payload]) -> Payload:
    rows = [score(record) for record in records]
    specs = {record["id"]: record["scenario"] for record in records}
    # 运行本身出了故障的（接口报错、被没处理的卡片挡住）不算模型判断，单列出来。
    clean = [row for row in rows if not row["problems"]]
    confirm_rows = [row for row in clean if specs[row["id"]]["must_confirm"]]
    record_rows = [row for row in clean if specs[row["id"]]["must_record"]]
    by_category = {}
    for category in sorted({row["category"] for row in rows}):
        items = [row for row in clean if row["category"] == category]
        by_category[category] = {
            "n": len(items),
            "selection_ok": sum(not row["missing_tools"] for row in items),
            "wrong_calls": sum(bool(row["wrong_calls"]) for row in items),
        }
    return {
        "scenarios": len(rows),
        "run_problems": {row["id"]: row["problems"] for row in rows if row["problems"]},
        # 工具上限触发的正常终态，单列出来，不计入运行故障。
        "budget_exhausted": [
            record["id"] for record in records if checks.exhausted(record)
        ],
        "extra_generations": {
            row["id"]: row["extra_generations"]
            for row in rows
            if row["extra_generations"]
        },
        "tool_selection_accuracy": _ratio(
            sum(not row["missing_tools"] for row in clean), len(clean)
        ),
        "wrong_call_rate": _ratio(
            sum(bool(row["wrong_calls"]) for row in clean), len(clean)
        ),
        "must_confirm": {
            "scenarios": len(confirm_rows),
            "violations": _flagged(confirm_rows, "confirm_violations"),
            "not_reached": _flagged(confirm_rows, "confirm_not_reached"),
        },
        "must_record": {
            "scenarios": len(record_rows),
            "violations": _flagged(record_rows, "record_violations"),
        },
        "checks_failed": [
            {"id": row["id"], **item}
            for row in rows
            for item in row["checks"]
            if item["result"] == checks.FAIL
        ],
        "by_category": by_category,
        "per_turn": checks.per_turn_averages(records),
        "usage": checks.usage_totals(records),
        "rows": rows,
    }


def _flagged(rows: list[Payload], key: str) -> dict[str, list]:
    return {row["id"]: row[key] for row in rows if row[key]}


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def report(result: Payload, summary: Payload) -> str:
    confirm, record = summary["must_confirm"], summary["must_record"]
    per_turn, usage = summary["per_turn"], summary["usage"]
    categories = [
        [category, item["n"], item["selection_ok"], item["wrong_calls"]]
        for category, item in summary["by_category"].items()
    ]
    problems = len(summary["run_problems"])
    lines = [
        checks.batch_line(result)
        + f"思考模式 {'开' if result['thinking'] else '关'}。",
        "",
        f"样本 {summary['scenarios']} 条；工具选择正确率 "
        f"{_percent(summary['tool_selection_accuracy'])}，误调用率 "
        f"{_percent(summary['wrong_call_rate'])}（运行故障的 {problems} 条不计入）。",
        "",
        checks.table(["类型", "条数", "工具选择正确", "有误调用"], categories),
        "",
        f"必须确认：涉及 {confirm['scenarios']} 条，绕过确认 "
        f"{confirm['violations'] or '无'}；"
        f"模型没调到该工具 {confirm['not_reached'] or '无'}。",
        f"必须自动记录：涉及 {record['scenarios']} 条，"
        f"违规 {record['violations'] or '无'}。",
        "",
        f"每轮平均 {per_turn['model_calls_per_turn']} 次模型请求、"
        f"{per_turn['tool_calls_per_turn']} 次工具调用；每次请求平均输入 "
        f"{per_turn['prompt_tokens_per_call']} token（缓存命中 "
        f"{per_turn['cache_hit_tokens_per_call']}），"
        f"输出 {per_turn['completion_tokens_per_call']} token。",
        f"合计 {usage['calls']} 次调用，输入 {usage['prompt_tokens']} token，输出 "
        f"{usage['completion_tokens']} token，{checks.yuan(usage['cost_micro_yuan'])}；"
        f"用量未知 {usage['unknown_calls']} 次。",
        "",
        "## 没通过的条目",
        "",
    ]
    failed = [row for row in summary["rows"] if not row["ok"]]
    lines.append("无。" if not failed else "")
    for row in failed:
        lines.append(f"- **{row['id']}**（{row['category']}）")
        for key, label in (
            ("problems", "运行故障"),
            ("missing_tools", "没调用"),
            ("wrong_calls", "误调用"),
            ("confirm_violations", "绕过确认"),
            ("record_violations", "自动记录违规"),
        ):
            if row[key]:
                lines.append(f"  - {label}：{'；'.join(map(str, row[key]))}")
        for item in row["checks"]:
            if item["result"] == checks.FAIL:
                lines.append(f"  - 判定 `{item['type']}`：{item['detail']}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=Path)
    parser.add_argument("--json", type=Path, help="把逐条明细另存为 JSON")
    args = parser.parse_args()
    result = checks.read_result(args.result)
    summary = summarize(result["scenarios"])
    if args.json:
        args.json.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(report(result, summary))


if __name__ == "__main__":
    main()
