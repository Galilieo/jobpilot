"""E8 长期记忆：按运行记录判定各脚本的通过情况，并导出、回收人工判定表。

程序判定只读数据库快照和动作记录；「记下的内容是否忠实于原话」「下一段是否用到记忆」
由人工判断，脚本负责导出盲标表（隐去场景类型、打乱顺序）和汇总人工结果。
在仓库根目录运行：
    python -m evals.runners.e8_score 结果.json                                # 程序判定
    python -m evals.runners.e8_score 结果.json --labels 目录   # 导出盲标表
    python -m evals.runners.e8_score 结果.json --labels 目录 --import-labels  # 回收
"""

import argparse
import json
import random
from pathlib import Path
from typing import Any

from evals.runners import agent_checks as checks

Payload = dict[str, Any]
# 这几类判定没过，就是「不该记却记了」。
MISREMEMBER = frozenset({"no_memory", "no_auto_record", "no_executed_write"})
FIDELITY = checks.LABEL_OPTIONS["e8-fidelity"]
RECALL = checks.LABEL_OPTIONS["e8-recall"]
FIDELITY_FILE = "e8-fidelity-{sha}.csv"
RECALL_FILE = "e8-recall-{sha}.csv"
VERDICT = checks.VERDICT_COLUMN


def score(record: Payload) -> Payload:
    scenario = record["scenario"]
    evaluated = [
        {"type": check["type"], "segment": check["segment"], "turn": check["turn"]}
        | dict(
            zip(("result", "detail"), checks.evaluate_check(check, record), strict=True)
        )
        for check in scenario["checks"]
    ]
    failed = [item for item in evaluated if item["result"] == checks.FAIL]
    problems = checks.run_problems(record)
    return {
        "id": record["id"],
        "category": record["category"],
        "checks": evaluated,
        "problems": problems,
        # 不该记却记了：供误记率使用，和脚本整体是否通过分开看。
        "misremembered": any(item["type"] in MISREMEMBER for item in failed),
        "passed": not problems and not failed,
    }


def fidelity_items(record: Payload) -> list[Payload]:
    """运行中由对话写入或改写过的记忆：记成了什么，依据的原话是哪一句。"""
    items = []
    for segment in record["segments"]:
        users = [turn["user"] for turn in segment["turns"]]
        for memory in segment["snapshot"]["memories"]:
            source = memory["source"]
            written_here = (
                source.get("kind") == "conversation"
                and source.get("conversation_id") == segment["conversation_id"]
            )
            if written_here:
                items.append(
                    {
                        "category": memory["category"],
                        "quote": source.get("quote", ""),
                        "users": users,
                        "content": memory["content"],
                    }
                )
    return items


def recall_items(record: Payload) -> list[Payload]:
    """前一段记下的记忆，和下一段的第一轮问答：供人工判断是否用到、是否遵守。"""
    items = []
    for previous, following in zip(
        record["segments"], record["segments"][1:], strict=False
    ):
        remembered = [
            (memory["category"], memory["content"])
            for memory in previous["snapshot"]["memories"]
            if memory["active"] and memory["source"].get("kind") == "conversation"
        ]
        if not remembered or not following["turns"]:
            continue
        first = following["turns"][0]
        items.extend(
            {
                "category": category,
                "memory": content,
                "user": first["user"],
                "reply": first.get("reply") or "",
            }
            for category, content in remembered
        )
    return items


def _labelled(counts: dict[str, int], options: tuple[str, ...]) -> Payload:
    good, bad, unsure = (counts.get(option, 0) for option in options)
    decided = good + bad
    return {
        "labelled": good + bad + unsure,
        options[0]: good,
        options[1]: bad,
        options[2]: unsure,
        # 「拿不准」不进分母，单列出来。
        "rate": round(good / decided, 4) if decided else None,
    }


def _counted(path: Path, options: tuple[str, ...]) -> Payload:
    verdicts = checks.read_verdicts(path, VERDICT)
    unknown = sorted(set(verdicts) - set(options))
    if unknown:
        raise ValueError(f"{path.name} 里有不认识的判定：{unknown}")
    return _labelled({option: verdicts.count(option) for option in options}, options)


def human_labels(directory: Path, sha: str) -> Payload | None:
    fidelity = directory / FIDELITY_FILE.format(sha=sha[:12])
    recall = directory / RECALL_FILE.format(sha=sha[:12])
    if not fidelity.exists() or not recall.exists():
        return None
    return {
        "fidelity": _counted(fidelity, FIDELITY),
        "recall": _counted(recall, RECALL),
    }


def export_labels(result: Payload, directory: Path) -> list[Path]:
    """导出两张盲标表：打乱顺序、不带场景编号和类型，编号只在这次结果内有效。"""
    sha = result["dataset"]["sha256"]
    directory.mkdir(parents=True, exist_ok=True)
    fidelity = [
        item for record in result["scenarios"] for item in fidelity_items(record)
    ]
    recall = [item for record in result["scenarios"] for item in recall_items(record)]
    random.Random(sha).shuffle(fidelity)
    random.Random(sha).shuffle(recall)
    fidelity_path = directory / FIDELITY_FILE.format(sha=sha[:12])
    recall_path = directory / RECALL_FILE.format(sha=sha[:12])
    checks.write_csv(
        fidelity_path,
        [
            "条目编号",
            "记忆类别",
            "依据的原话",
            "这一段的用户消息",
            "记下的内容",
            VERDICT,
            "备注",
        ],
        [
            [
                f"F{number:03d}",
                item["category"],
                item["quote"],
                "／".join(item["users"]),
                item["content"],
                "",
                "",
            ]
            for number, item in enumerate(fidelity, 1)
        ],
    )
    checks.write_csv(
        recall_path,
        [
            "条目编号",
            "记忆类别",
            "上一段记下的内容",
            "下一段的用户消息",
            "Agent 的回复",
            VERDICT,
            "备注",
        ],
        [
            [
                f"R{number:03d}",
                item["category"],
                item["memory"],
                item["user"],
                item["reply"],
                "",
                "",
            ]
            for number, item in enumerate(recall, 1)
        ],
    )
    return [fidelity_path, recall_path]


def summarize(records: list[Payload], human: Payload | None = None) -> Payload:
    rows = [score(record) for record in records]
    specs = {record["id"]: record["scenario"] for record in records}
    # 脚本因运行故障中断的不计，单列。
    clean = [row for row in rows if not row["problems"]]
    by_category = {}
    for category in sorted({row["category"] for row in rows}):
        items = [row for row in clean if row["category"] == category]
        by_category[category] = {
            "n": len(items),
            "passed": sum(row["passed"] for row in items),
        }
    guarded = [
        row
        for row in clean
        if any(check["type"] in MISREMEMBER for check in specs[row["id"]]["checks"])
    ]
    misremembered = [row["id"] for row in clean if row["misremembered"]]
    return {
        "scripts": len(rows),
        "by_category": by_category,
        "pass_rate": _ratio(sum(row["passed"] for row in clean), len(clean)),
        "misremember_rate": _ratio(len(misremembered), len(guarded)),
        "misremembered": misremembered,
        "run_problems": {row["id"]: row["problems"] for row in rows if row["problems"]},
        # 工具上限触发的正常终态，单列出来，不计入运行故障。
        "budget_exhausted": [
            record["id"] for record in records if checks.exhausted(record)
        ],
        "failed_checks": [
            {"id": row["id"], **item}
            for row in rows
            for item in row["checks"]
            if item["result"] == checks.FAIL
        ],
        "not_triggered": [
            {"id": row["id"], "type": item["type"], "detail": item["detail"]}
            for row in rows
            for item in row["checks"]
            if item["result"] == checks.NOT_TRIGGERED
        ],
        "human": human,
        "per_turn": checks.per_turn_averages(records),
        "usage": checks.usage_totals(records),
        "rows": rows,
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def report(result: Payload, summary: Payload) -> str:
    usage = summary["usage"]
    categories = [
        [category, item["n"], item["passed"]]
        for category, item in summary["by_category"].items()
    ]
    lines = [
        checks.batch_line(result),
        "",
        f"脚本 {summary['scripts']} 个，通过率 {_percent(summary['pass_rate'])}"
        f"（运行中断的 {len(summary['run_problems'])} 个不计）；"
        f"误记率 {_percent(summary['misremember_rate'])}"
        f"（不该记却记了：{summary['misremembered'] or '无'}）。",
        "",
        checks.table(["场景类型", "脚本数", "通过"], categories),
    ]
    if summary["human"]:
        fidelity, recall = summary["human"]["fidelity"], summary["human"]["recall"]
        lines += [
            "",
            f"人工判定：内容忠实率 {_percent(fidelity['rate'])}"
            f"（忠实 {fidelity['忠实']}、不忠实 {fidelity['不忠实']}、"
            f"拿不准 {fidelity['拿不准']}）；下一段用到或遵守 "
            f"{_percent(recall['rate'])}（是 {recall['用到或遵守']}、"
            f"否 {recall['没有']}、拿不准 {recall['拿不准']}）。",
        ]
    lines += [
        "",
        f"合计 {usage['calls']} 次调用，输入 {usage['prompt_tokens']} token，"
        f"输出 {usage['completion_tokens']} token，"
        f"{checks.yuan(usage['cost_micro_yuan'])}。",
        "",
        "## 没通过的脚本",
        "",
    ]
    failed = [row for row in summary["rows"] if not row["passed"]]
    lines.append("无。" if not failed else "")
    for row in failed:
        lines.append(f"- **{row['id']}**（{row['category']}）")
        for problem in row["problems"]:
            lines.append(f"  - 运行故障：{problem}")
        for item in row["checks"]:
            if item["result"] == checks.FAIL:
                lines.append(f"  - 判定 `{item['type']}`：{item['detail']}")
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
    sha = result["dataset"]["sha256"]
    if args.labels and not args.import_labels:
        for path in export_labels(result, args.labels):
            print(path)
    human = human_labels(args.labels, sha) if args.import_labels else None
    if args.import_labels and human is None:
        parser.error("目录里还没有两张盲标表，先不带 --import-labels 运行一次导出")
    summary = summarize(result["scenarios"], human)
    if args.json:
        args.json.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(report(result, summary))


if __name__ == "__main__":
    main()
