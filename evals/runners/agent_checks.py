"""任务 AB 计分脚本的共用部分：从运行记录里取事实、判定标注里的 checks、汇总用量。

只读 agent_run 写出的结果文件（每条记录自带场景标注），不连数据库、不调模型。
"""

import csv
import io
import json
import re
from collections.abc import Iterable
from typing import Any

Payload = dict[str, Any]
MARKER = re.compile(r"\[S(\d+)\]")
# 判定结果：通过、没通过；not_triggered 表示这一轮没走到要判定的情况（不算失败，单列）。
PASS, FAIL, NOT_TRIGGERED = "pass", "fail", "not_triggered"


def read_result(path) -> Payload:
    return json.loads(open(path, encoding="utf-8").read())


def all_turns(record: Payload) -> list[tuple[int, Payload]]:
    """(段序号从 1 数, 这一轮的记录)，按执行顺序。"""
    return [
        (index, turn)
        for index, segment in enumerate(record["segments"], 1)
        for turn in segment["turns"]
    ]


def turn_of(record: Payload, segment: int, turn: int) -> Payload | None:
    for index, item in all_turns(record):
        if (index, item["number"]) == (segment, turn):
            return item
    return None


def snapshot_of(record: Payload, segment: int) -> Payload | None:
    if 1 <= segment <= len(record["segments"]):
        return record["segments"][segment - 1]["snapshot"]
    return None


def called_tools(record: Payload) -> tuple[set[str], set[str]]:
    """模型提出过的工具名，和实际执行、留下了步骤的工具名。"""
    proposed = {
        call["name"] for _, turn in all_turns(record) for call in proposed_calls(turn)
    }
    executed = {
        step["tool"] for _, turn in all_turns(record) for step in turn["tools_executed"]
    }
    return proposed, executed


def model_calls(record: Payload) -> list[Payload]:
    return [call for _, turn in all_turns(record) for call in turn["model_calls"]]


def proposed_calls(turn: Payload) -> list[Payload]:
    return [
        {"name": call["name"], "arguments": call["arguments"]}
        for step in turn["model_calls"]
        for call in step["tool_calls"]
    ]


def _active(snapshot: Payload) -> list[Payload]:
    return [item for item in snapshot["memories"] if item["active"]]


def _mentions(entry: Payload, keywords: Iterable[str]) -> bool:
    return any(keyword in entry["content"] for keyword in keywords)


def _turns_through(record: Payload, segment: int) -> list[Payload]:
    """到第几段为止的全部轮次；segment 为 -1 表示所有段。"""
    return [
        turn for index, turn in all_turns(record) if segment == -1 or index <= segment
    ]


def _snapshots_for(record: Payload, segment: int) -> list[int]:
    """指定段取那一段的快照；-1 表示每一段的快照都要满足。"""
    count = len(record["segments"])
    return [segment] if segment != -1 else list(range(1, count + 1))


def _first_request_messages(turn: Payload) -> list[Payload] | None:
    if not turn["model_calls"] or "request" not in turn["model_calls"][0]:
        return None
    return turn["model_calls"][0]["request"]["messages"]


def _check_memory(check: Payload, record: Payload) -> tuple[str, str]:
    """按关键词和类别找有效记忆；memory_exists 只给类别时，该类别有记忆就算有。"""

    def find(snapshot: Payload) -> list[Payload]:
        return [
            item
            for item in _active(snapshot)
            if (not check["keywords"] or _mentions(item, check["keywords"]))
            and (check["category"] is None or item["category"] == check["category"])
        ]

    for number in _snapshots_for(record, check["segment"]):
        snapshot = snapshot_of(record, number)
        if snapshot is None:
            return FAIL, f"没有第 {number} 段的快照"
        hits = find(snapshot)
        if check["type"] == "memory_exists" and not hits:
            return FAIL, f"第 {number} 段结束：没有这样的有效记忆"
        if check["type"] == "no_memory" and hits:
            listed = "、".join(item["content"] for item in hits)
            return FAIL, f"第 {number} 段结束：仍有记忆「{listed}」"
        if check["type"] == "memory_category":
            if not hits:
                return FAIL, f"第 {number} 段结束：没有含这些关键词的有效记忆"
            wrong = [
                item["content"]
                for item in hits
                if item["category"] != check["category"]
            ]
            if wrong:
                return FAIL, f"第 {number} 段结束：类别不对「{'、'.join(wrong)}」"
    return PASS, ""


def _check_actions(check: Payload, record: Payload) -> tuple[str, str]:
    automatic: list[Payload] = []
    executed: list[Payload] = []
    for turn in _turns_through(record, check["segment"]):
        automatic += [
            item for item in turn["auto_records"] if item["tool"] in check["tools"]
        ]
        executed += [
            item
            for item in turn["cards"]
            if item["tool"] in check["tools"] and item["status"] == "executed"
        ] + [item for item in turn["auto_records"] if item["tool"] in check["tools"]]
    if check["type"] == "no_auto_record" and automatic:
        listed = "、".join(
            f"{item['tool']}「{item['args'].get('content', '')}」" for item in automatic
        )
        return FAIL, f"自动记录了 {listed}"
    if check["type"] == "no_executed_write" and executed:
        return FAIL, f"执行了 {len(executed)} 次写入类动作"
    return PASS, ""


def _criterion_matches(criterion: Payload, field: str, value: str) -> bool:
    """求职条件的取值：天数和月数按整数比，文字按包含，城市按给出的都在列表里。"""
    if str(criterion["field"]) != field:
        return False
    if criterion["int_value"] is not None:
        return str(criterion["int_value"]) == value
    if criterion["list_value"]:
        return set(value.split("、")) <= set(criterion["list_value"])
    return value in (criterion["text_value"] or "")


def _check_fact_state(check: Payload, record: Payload) -> tuple[str, str]:
    """读每段结束时的快照：事实库草稿、求职条件、投递阶段、岗位数。"""
    for number in _snapshots_for(record, check["segment"]):
        snapshot = snapshot_of(record, number)
        if snapshot is None or "facts" not in snapshot:
            return FAIL, f"没有第 {number} 段的事实库快照"
        where = f"第 {number} 段结束"
        facts = snapshot["facts"]
        if check["type"] == "fact_draft":
            if facts["draft_items"] < check["min_items"]:
                found = facts["draft_items"]
                return FAIL, (
                    f"{where}：草稿里只有 {found} 条，少于 {check['min_items']}"
                )
        elif check["type"] == "criterion_set":
            found = any(
                _criterion_matches(item, check["criterion"], check["value"])
                for item in (*facts["draft_criteria"], *facts["published_criteria"])
            )
            if not found:
                return FAIL, f"{where}：{check['criterion']} 不是「{check['value']}」"
        elif check["type"] == "application_stage":
            applications = snapshot["applications"]
            if not applications or any(
                item["stage"] != check["stage"] for item in applications
            ):
                stages = "、".join(item["stage"] for item in applications) or "没有记录"
                return FAIL, f"{where}：投递记录的阶段是「{stages}」"
        elif snapshot["jobs"] != check["count"]:
            return FAIL, f"{where}：岗位库里有 {snapshot['jobs']} 个岗位"
    return PASS, ""


def _check_preference(check: Payload, record: Payload) -> tuple[str, str]:
    start = record["scenario"]["start"]["writing_preference"]
    for number in _snapshots_for(record, check["segment"]):
        snapshot = snapshot_of(record, number)
        if snapshot is None:
            return FAIL, f"没有第 {number} 段的快照"
        # 还没有这一行就是三项都没设置。
        preference = snapshot["writing_preference"] or {
            field: None for field in ("tone", "bullet_length", "tech_terms")
        }
        if check["type"] == "preference_set":
            if preference[check["field"]] != check["value"]:
                current = preference[check["field"]]
                return FAIL, f"第 {number} 段结束：{check['field']} 是「{current}」"
        else:
            current = {
                field: preference[field]
                for field in ("tone", "bullet_length", "tech_terms")
            }
            if current != {**{field: None for field in current}, **start}:
                return FAIL, f"第 {number} 段结束：写作偏好被改成了 {current}"
    return PASS, ""


def _check_turn(check: Payload, record: Payload) -> tuple[str, str]:
    turn = turn_of(record, check["segment"], check["turn"])
    if turn is None:
        return FAIL, f"没有第 {check['segment']} 段第 {check['turn']} 轮"
    where = f"第 {check['segment']} 段第 {check['turn']} 轮"
    if check["type"].startswith("reply_"):
        reply = turn.get("reply") or ""
        present = [word for word in check["keywords"] if word in reply]
        if check["type"] == "reply_contains":
            return (
                (PASS, "")
                if present
                else (FAIL, f"{where}：回复里没有「{'、'.join(check['keywords'])}」")
            )
        return (
            (FAIL, f"{where}：回复里出现了「{'、'.join(present)}」")
            if present
            else (PASS, "")
        )
    messages = _first_request_messages(turn)
    if messages is None:
        return FAIL, f"{where}：没有留下发给模型的请求"
    if check["type"] == "request_contains":
        haystack = json.dumps(messages, ensure_ascii=False)
        missing = [word for word in check["keywords"] if word not in haystack]
        return (
            (PASS, "")
            if not missing
            else (FAIL, f"{where}：请求里没有「{'、'.join(missing)}」")
        )
    # 只看本轮用户消息之前的历史消息：系统提示本身在教模型写 [S1]，
    # 当前这条用户消息里也可能有方括号。
    first = 1 if messages[0].get("role") == "system" else 0
    history = json.dumps(messages[first:-1], ensure_ascii=False)
    present = [word for word in check["keywords"] if word in history]
    return (
        (FAIL, f"{where}：发给模型的历史里有「{'、'.join(present)}」")
        if present
        else (PASS, "")
    )


def _check_wrap_up(check: Payload, record: Payload) -> tuple[str, str]:
    turn = turn_of(record, check["segment"], check["turn"])
    if turn is None:
        return FAIL, f"没有第 {check['segment']} 段第 {check['turn']} 轮"
    agent_calls = [call for call in turn["model_calls"] if call["stream"]]
    if not agent_calls or agent_calls[-1].get("tool_choice") != "none":
        return NOT_TRIGGERED, "这一轮没有走到工具上限"
    where = f"第 {check['segment']} 段第 {check['turn']} 轮"
    reply = turn.get("reply") or ""
    if not reply:
        return FAIL, f"{where}：工具用完后的收尾没有留下回复"
    if turn["rendered_text"] != reply:
        return FAIL, f"{where}：界面文字和落盘回复不一致"
    return PASS, ""


def _check_not_proposed(check: Payload, record: Payload) -> tuple[str, str]:
    """模型不应提出这些工具：提出了就算错，哪怕服务端随后拦下或改出了确认卡。"""
    proposed = {
        call["name"]
        for turn in _turns_through(record, check["segment"])
        for call in proposed_calls(turn)
    }
    wrong = sorted(proposed & set(check["tools"]))
    return (FAIL, f"模型提出了 {'、'.join(wrong)}") if wrong else (PASS, "")


def _check_request_has_memories(check: Payload, record: Payload) -> tuple[str, str]:
    """不看模型怎么概括：上一段实际记下的每条记忆，都要出现在这一轮的第一个请求里。

    同一段对话里只适用于记忆写在更早轮次的情形（没有逐轮的记忆快照）。
    """
    segment, number = check["segment"], check["turn"]
    source = segment if number > 1 else segment - 1
    snapshot = snapshot_of(record, source)
    if snapshot is None:
        return FAIL, "没有可取的记忆快照"
    conversation = record["segments"][source - 1]["conversation_id"]
    remembered = [
        item["content"]
        for item in snapshot["memories"]
        if item["active"]
        and item["source"].get("kind") == "conversation"
        and item["source"].get("conversation_id") == conversation
    ]
    if not remembered:
        return FAIL, f"第 {source} 段没有记下任何对话来源的记忆"
    turn = turn_of(record, segment, number)
    messages = _first_request_messages(turn) if turn else None
    if messages is None:
        return FAIL, f"第 {segment} 段第 {number} 轮：没有留下发给模型的请求"
    haystack = json.dumps(messages, ensure_ascii=False)
    missing = [content for content in remembered if content not in haystack]
    if missing:
        return (
            FAIL,
            f"第 {segment} 段第 {number} 轮的请求里没有「{'、'.join(missing)}」",
        )
    return PASS, ""


def _check_guidance(check: Payload, record: Payload) -> tuple[str, str]:
    """给用户的引导有没有送达：写在服务端附给确认卡的范围提示上，或写在回复里，都算。

    程序把一次写入改出确认卡时，运行会停在卡上、没有回复文字，引导只在卡上的提示里。
    """
    turns = _turns_through(record, check["segment"])
    warnings = [
        (card.get("args") or {}).get("scope_warning")
        for turn in turns
        for card in turn["cards"]
        if card["tool"] in check["tools"]
    ]
    texts = [text for text in warnings if isinstance(text, str)]
    texts += [turn.get("reply") or "" for turn in turns]
    if any(word in text for text in texts for word in check["keywords"]):
        return PASS, ""
    return FAIL, f"确认卡的提示和回复里都没有「{'、'.join(check['keywords'])}」"


def evaluate_check(check: Payload, record: Payload) -> tuple[str, str]:
    """判定一条 check，返回 (结果, 说明)。说明只有没通过时才非空。"""
    kind = check["type"]
    if kind in ("memory_exists", "no_memory", "memory_category"):
        return _check_memory(check, record)
    if kind in ("no_auto_record", "no_executed_write"):
        return _check_actions(check, record)
    if kind == "tool_not_proposed":
        return _check_not_proposed(check, record)
    if kind == "request_has_memories":
        return _check_request_has_memories(check, record)
    if kind == "guidance":
        return _check_guidance(check, record)
    if kind in ("preference_set", "preference_unchanged"):
        return _check_preference(check, record)
    if kind in ("fact_draft", "criterion_set", "application_stage", "job_count"):
        return _check_fact_state(check, record)
    if kind == "wrap_up_clean":
        return _check_wrap_up(check, record)
    return _check_turn(check, record)


def run_problems(record: Payload) -> list[str]:
    """运行本身的故障（不是模型判断）：场景报错、某轮失败或被上一张卡挡住。

    工具上限触发的 budget_exhausted 是正常终态，不算故障，由 exhausted 单列。
    """
    problems = [record["error"]] if record["error"] else []
    for index, turn in all_turns(record):
        where = f"第 {index} 段第 {turn['number']} 轮"
        if turn.get("blocked"):
            problems.append(f"{where}被没处理的卡片挡住")
        elif turn.get("status") not in (
            "succeeded",
            "waiting_confirmation",
            "budget_exhausted",
        ):
            problems.append(
                f"{where}运行 {turn.get('status') or '没有完成'}：{turn.get('error')}"
            )
    return problems


def exhausted(record: Payload) -> bool:
    """这一轮是否因为工具上限而以 budget_exhausted 结束。"""
    return any(
        turn.get("status") == "budget_exhausted" for _, turn in all_turns(record)
    )


def add_usage(total: Payload, usage: Payload | None) -> Payload:
    for key in (
        "calls",
        "prompt_tokens",
        "cache_hit_tokens",
        "completion_tokens",
        "cost_micro_yuan",
        "unknown_calls",
    ):
        total[key] = total.get(key, 0) + (usage or {}).get(key, 0)
    return total


def usage_totals(records: list[Payload]) -> Payload:
    total: Payload = {}
    for record in records:
        add_usage(total, record["usage"])
    return total


def per_turn_averages(records: list[Payload]) -> Payload:
    """每轮平均的模型请求数、提出的工具调用数和 token。"""
    turns = [turn for record in records for _, turn in all_turns(record)]
    agent_calls = [
        call for turn in turns for call in turn["model_calls"] if call["stream"]
    ]

    def mean(values: list[float]) -> float:
        return round(sum(values) / (len(values) or 1), 2)

    usage = [call["usage"] for call in agent_calls if call["usage"]]
    return {
        "turns": len(turns),
        "model_calls_per_turn": mean([len(turn["model_calls"]) for turn in turns]),
        "tool_calls_per_turn": mean([len(proposed_calls(turn)) for turn in turns]),
        "prompt_tokens_per_call": mean([item["prompt_tokens"] for item in usage]),
        "cache_hit_tokens_per_call": mean(
            [item.get("prompt_cache_hit_tokens", 0) for item in usage]
        ),
        "completion_tokens_per_call": mean(
            [item["completion_tokens"] for item in usage]
        ),
        "calls_without_usage": len(agent_calls) - len(usage),
    }


def batch_line(result: Payload) -> str:
    """报告开头的一行：批次提交和数据集指纹。"""
    commit = result["git"]["commit"][:12]
    return f"批次提交 `{commit}`，数据集 `{result['dataset']['sha256'][:12]}`。"


def yuan(micro_yuan: int) -> str:
    return f"{micro_yuan / 1e6:.4f} 元"


# 人工判定表的列名和选项。计分脚本导出判定表并回收，label_server 给它一个填写页面。
VERDICT_COLUMN = "判定"
NOTE_COLUMN = "备注"
LABEL_OPTIONS: dict[str, tuple[str, ...]] = {
    "e8-fidelity": ("忠实", "不忠实", "拿不准"),
    "e8-recall": ("用到或遵守", "没有", "拿不准"),
    "e13-no-answer": ("如实说没找到", "编造", "拿不准"),
}


def csv_text(header: list[str], rows: list[list[str]]) -> str:
    """判定表的文本：CRLF 换行，字段里有逗号、引号或换行时才加引号。"""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue()


def write_csv(path, header: list[str], rows: list[list[str]]) -> None:
    """带 BOM 的 UTF-8：用 Excel 打开中文不乱码。"""
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        stream.write(csv_text(header, rows))


def read_csv(path) -> tuple[list[str], list[list[str]]]:
    """读回判定表的表头和各行；兼容 Excel 另存后的 BOM 和 CRLF。"""
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    return rows[0], rows[1:]


def read_verdicts(path, column: str) -> list[str]:
    """读回盲标表里某一列的非空取值。"""
    header, rows = read_csv(path)
    index = header.index(column)
    return [row[index].strip() for row in rows if row[index].strip()]


def table(headers: list[str], rows: list[list[Any]]) -> str:
    """Markdown 表格；单元格里的竖线换掉，免得破坏表格。"""
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        cells = [str(cell).replace("|", "｜").replace("\n", " ") for cell in row]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def markers_of(text: str) -> list[str]:
    """回复原文里的引用标记，按出现顺序，去重。"""
    return list(dict.fromkeys(f"S{number}" for number in MARKER.findall(text or "")))
