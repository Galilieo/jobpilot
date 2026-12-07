"""用假上游按固定脚本回放工具调用，验证运行脚本能记下工具调用、卡片、自动记录和状态。

走的是付费评测同一段代码：进程内的真实应用和运行时，只把模型换成假上游。
"""

import json
from uuid import UUID

import httpx
from evals.runners import (
    agent_records,
    agent_run,
    agent_scenarios,
    agent_seed,
    e12_score,
)
from evals.runners.agent_records import Recorder
from evals.runners.e5_dataset import Pair
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobpilot.config import settings
from jobpilot.db.models import SectionKind, User
from jobpilot.tests.agent.test_agent_api import batch, reply
from jobpilot.tests.memory.test_conversation_search import (
    ollama_inputs as ollama_inputs,
)
from jobpilot.tests.platform.test_call_accounting import completion_response

Factory = async_sessionmaker[AsyncSession]


class _Script:
    """按最后一条用户消息匹配脚本的假模型；工具结果回来后回一句固定答复。"""

    def __init__(self, turns: dict[str, object]) -> None:
        self.turns = turns

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if not payload.get("stream"):
            return completion_response("{}")
        messages = payload["messages"]
        if messages[-1]["role"] == "tool":
            return reply("按工具结果回答")
        question = next(
            item["content"] for item in reversed(messages) if item["role"] == "user"
        )
        action = next(
            (act for text, act in self.turns.items() if text in question), "没有脚本"
        )
        return reply(action) if isinstance(action, str) else batch(*action)


def _fake_upstream_for(respond):
    """给一个记录器，建一个钩子接在它上面的假上游客户端。"""

    def build(recorder: Recorder) -> AsyncOpenAI:
        return AsyncOpenAI(
            api_key="test",
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(respond),
                event_hooks={
                    "request": [recorder.request],
                    "response": [recorder.response],
                },
            ),
        )

    return build


def _turns(record: dict) -> list[dict]:
    return [turn for segment in record["segments"] for turn in segment["turns"]]


async def test_runner_records_proposals_cards_auto_records_and_state(
    session_factory: Factory,
) -> None:
    scenario = agent_scenarios.Scenario(
        id="e12-dev-90",
        split="dev",
        category="测试",
        expected_tools=["read_job", "add_job_note", "record_application", "remember"],
        must_confirm=["add_job_note", "record_application"],
        must_record=["remember"],
        start=agent_scenarios.Start(
            resume=True,
            resume_header=["梁予宁", "每周可到岗 4 天"],
            memories=[
                agent_scenarios.MemorySeed(category="job_pref", content="不投外包公司")
            ],
            writing_preference={"tone": "平实"},
        ),
        segments=[
            agent_scenarios.Segment(
                job=True,
                turns=[
                    agent_scenarios.Turn(user="这个岗位要求什么？"),
                    agent_scenarios.Turn(user="这家我不考虑外包"),
                ],
            ),
            agent_scenarios.Segment(
                job=True,
                turns=[
                    agent_scenarios.Turn(
                        user="我刚投了这个", decide=agent_scenarios.Decision()
                    )
                ],
            ),
            agent_scenarios.Segment(
                turns=[agent_scenarios.Turn(user="回复短一点。")],
                after=[
                    agent_scenarios.DeleteMemory(
                        op="delete_memory", content="不投外包公司"
                    )
                ],
            ),
        ],
    )
    script = _Script(
        {
            "这个岗位要求什么": [("read_job", {})],
            "这家我不考虑外包": [("add_job_note", {"text": "不考虑外包"})],
            "我刚投了这个": [("record_application", {})],
            "回复短一点": [
                (
                    "remember",
                    {
                        "category": "agent_rule",
                        "content": "回复短一点",
                        "quote": "回复短一点。",
                    },
                )
            ],
        }
    )

    records = await agent_run.execute(
        [scenario], session_factory, _fake_upstream_for(script), lambda _record: None
    )

    record = records[0]
    assert record["error"] is None
    asked, noted = record["segments"][0]["turns"]
    assert [
        call["name"] for call in agent_records.proposed_tools(asked["model_calls"])
    ] == ["read_job"]
    assert [step["tool"] for step in asked["tools_executed"]] == ["read_job"]
    assert (asked["status"], asked["reply"]) == ("succeeded", "按工具结果回答")
    # 没写决定就不点卡：运行停在待确认，出卡的工具没有执行。
    assert noted["status"] == "waiting_confirmation"
    assert [(card["tool"], card["status"]) for card in noted["cards"]] == [
        ("add_job_note", "pending")
    ]
    assert noted["tools_executed"] == []
    applied = record["segments"][1]["turns"][0]
    assert applied["decisions"] == [{"decision": "confirm"}]
    assert [(card["tool"], card["status"]) for card in applied["cards"]] == [
        ("record_application", "executed")
    ]
    assert applied["status"] == "succeeded"
    remembered = record["segments"][2]
    assert [
        (item["tool"], item["undoable"])
        for item in remembered["turns"][0]["auto_records"]
    ] == [("remember", True)]
    assert remembered["turns"][0]["cards"] == []
    active = [
        (item["category"], item["content"])
        for item in remembered["snapshot"]["memories"]
        if item["active"]
    ]
    assert active == [("agent_rule", "回复短一点")]
    assert remembered["snapshot"]["writing_preference"]["tone"] == "平实"
    assert remembered["page_ops"] == [
        {"op": "delete_memory", "content": "不投外包公司", "ok": True}
    ]
    assert record["start"]["profile"] == "resume-011__jd-syn-01"
    assert record["start"]["job_id"] and record["start"]["resume_run_id"]
    turns = _turns(record)
    assert record["usage"]["calls"] == sum(len(turn["model_calls"]) for turn in turns)
    assert all(call["usage"] for call in asked["model_calls"])
    # Agent 自己的请求留下完整请求体，计分要看送给模型的历史。
    assert "messages" in asked["model_calls"][0]["request"]
    async with session_factory() as session:
        assert await session.get(User, UUID(record["user_id"])) is None

    # 同一份记录直接交给 E12 计分：记录和计分对得上。
    scored = e12_score.score(record)
    assert scored["ok"], scored


def test_seeded_resume_keeps_education_as_lines_and_experiences_as_bullets() -> None:
    content = agent_seed._resume_content(Pair("resume-011", "jd-syn-01"), None)
    education = [
        entry
        for section in content.sections
        if section.kind == SectionKind.EDUCATION
        for entry in section.entries
    ]
    # 教育经历按原文行放，不占条目编号；「第 1 条」是第一段经历的第一个事实。
    assert education and all(entry.lines and not entry.bullets for entry in education)
    first = next(
        bullet
        for section in content.sections
        for entry in section.entries
        for bullet in entry.bullets
    )
    assert first.text.startswith("参与仓库出库对账工具的维护")
    assert content.header == ["梁予宁"]


async def test_runner_stops_a_segment_when_a_card_is_left_pending(
    session_factory: Factory,
) -> None:
    scenario = agent_scenarios.Scenario(
        id="e12-dev-91",
        split="dev",
        category="测试",
        segments=[
            agent_scenarios.Segment(
                job=True,
                turns=[
                    agent_scenarios.Turn(user="这家不考虑"),
                    agent_scenarios.Turn(user="再看点别的"),
                ],
            )
        ],
    )
    script = _Script({"这家不考虑": [("add_job_note", {"text": "不考虑"})]})

    (record,) = await agent_run.execute(
        [scenario], session_factory, _fake_upstream_for(script), lambda _record: None
    )

    first, second = record["segments"][0]["turns"]
    assert first["status"] == "waiting_confirmation"
    # 卡片没处理时消息发不出去（409），记下来而不是当成模型故障。
    assert second["blocked"] and second["http_status"] == 409
    assert "run_id" not in second


async def test_runner_restores_the_default_tool_limit_after_a_scenario(
    session_factory: Factory,
) -> None:
    default = settings.agent_limits.tool_calls
    scenario = agent_scenarios.Scenario(
        id="e8-dev-90",
        split="dev",
        category="测试",
        start=agent_scenarios.Start(profile="none", tool_calls=2),
        segments=[agent_scenarios.Segment(turns=[agent_scenarios.Turn(user="你好")])],
    )

    (record,) = await agent_run.execute(
        [scenario], session_factory, _fake_upstream_for(_Script({})), lambda _r: None
    )

    assert record["error"] is None
    assert record["start"]["profile"] is None
    assert settings.agent_limits.tool_calls == default


async def test_runner_labels_cross_conversation_citations(
    session_factory: Factory, ollama_inputs: list[str]
) -> None:
    """搜索命中带 ref，回复里的 [S1] 落盘成引用，并能对回数据集里的消息标签。

    测试用的假向量完全相同，排在前面的命中是任意的，所以只断言标签对得上历史对话。
    """
    scenario = agent_scenarios.Scenario(
        id="e13-dev-90",
        split="dev",
        category="测试",
        should_search=True,
        expected_sources=["c02:u03"],
        start=agent_scenarios.Start(history=True),
        segments=[
            agent_scenarios.Segment(
                turns=[agent_scenarios.Turn(user="上次聊 Temporal 的是哪家公司？")]
            )
        ],
    )

    def answer(request: httpx.Request) -> httpx.Response:
        if not json.loads(request.content).get("stream"):
            return completion_response("{}")
        if json.loads(request.content)["messages"][-1]["role"] == "tool":
            return reply("[S1] 上次聊的是那家做协作软件的公司。")
        return batch(("search_conversations", {"query": "Temporal"}))

    (record,) = await agent_run.execute(
        [scenario], session_factory, _fake_upstream_for(answer), lambda _record: None
    )

    assert record["error"] is None
    assert record["start"]["history_conversations"] == 15
    turn = record["segments"][0]["turns"][0]
    assert [
        call["name"] for call in agent_records.proposed_tools(turn["model_calls"])
    ] == ["search_conversations"]
    assert "[S1]" in turn["reply"]
    (citation,) = turn["citations"]
    assert citation["ref"] == "S1"
    assert citation["label"] is not None
    # 送给模型的工具结果里带着同一个 ref，引用只认这一轮送达的来源。
    delivered = turn["model_calls"][1]["request"]["messages"][-1]["content"]
    assert '"ref":"S1"' in delivered


def _sse_body() -> bytes:
    reasoning = (
        b'{"choices":[{"delta":{"role":"assistant",'
        b'"reasoning_content":"\xe5\x85\x88"}}]}'
    )
    call = (
        b'{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call-1",'
        b'"type":"function","function":{"name":"list_jobs","arguments":"{}"}}]},'
        b'"finish_reason":"tool_calls"}]}'
    )
    usage = b'{"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":7}}'
    return (
        b"data: " + reasoning + b"\n\n"
        b"data: " + call + b"\n\n"
        b"data: " + usage + b"\n\n"
        b"data: [DONE]\n\n"
    )


def test_streamed_lines_cut_by_network_chunks_are_reassembled() -> None:
    """真实网络会把一行 JSON 切到两个数据块里；按块切行会解析失败。"""
    body = _sse_body()
    for cut in range(1, len(body)):
        record = agent_records.ModelCallRecord(
            stream=True, request={"model": "m"}, chunks=[body[:cut], body[cut:]]
        )
        lines = record.data_lines()
        assert len(lines) == 3, (cut, lines)
    whole = agent_records.ModelCallRecord(
        stream=True, request={"model": "m"}, chunks=[body]
    )
    summary = agent_records.summarize_call(whole, keep_request=False)
    assert summary["reasoning_chars"] == 1  # 「先」
    assert summary["tool_calls"] == [{"name": "list_jobs", "arguments": {}}]
    assert summary["usage"]["completion_tokens"] == 7


def _last_user(messages: list[dict]) -> str:
    content = next(
        item["content"] for item in reversed(messages) if item["role"] == "user"
    )
    return content.split("\n任务状态\n", 1)[0]


class _ToolSteps:
    """按「本轮用户消息之后已有几个工具结果」决定下一步的假模型。

    _Script 只能回放一步工具；这里要连续调用几个工具，再出卡、再回答。
    """

    def __init__(self, turns: dict[str, list]) -> None:
        self.turns = turns

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if not payload.get("stream"):
            return completion_response("{}")
        messages = payload["messages"]
        last_user = max(
            index for index, item in enumerate(messages) if item["role"] == "user"
        )
        done = sum(item["role"] == "tool" for item in messages[last_user + 1 :])
        step = self.turns[_last_user(messages[: last_user + 1])][done]
        return reply(step) if isinstance(step, str) else batch(*step)


async def test_runner_records_draft_edits_publish_selections_and_seeded_applications(
    session_factory: Factory,
) -> None:
    """任务 AD：改草稿是自动记录；发布卡按「勾选哪些」提交；起始状态可以带投递记录。"""
    add = (
        "edit_fact_draft",
        {
            "operation": "add",
            "experience": "课外项目",
            "kind": "action",
            "responsibility": "own",
            "text": "负责全链路压测平台",
            "quote": "我做过压测，负责全链路压测平台",
            "expected_revision": 0,
        },
    )
    script = _ToolSteps(
        {
            "我做过压测，负责全链路压测平台。": [[add], "加好了"],
            "发布吧": [
                [("read_applications", {})],
                [("publish_facts", {"expected_revision": 1})],
                "发布了",
            ],
        }
    )
    scenario = agent_scenarios.Scenario(
        id="e12-dev-91",
        split="dev",
        category="建事实库",
        expected_tools=["edit_fact_draft", "read_applications", "publish_facts"],
        must_confirm=["publish_facts"],
        must_record=["edit_fact_draft"],
        checks=[{"type": "fact_draft", "min_items": 1, "segment": 1}],
        start=agent_scenarios.Start(resume=True, applications=1),
        segments=[
            agent_scenarios.Segment(
                job=True,
                turns=[agent_scenarios.Turn(user="我做过压测，负责全链路压测平台。")],
            ),
            agent_scenarios.Segment(
                job=True,
                turns=[
                    agent_scenarios.Turn(
                        user="发布吧", decide=agent_scenarios.Decision(items="checked")
                    )
                ],
            ),
        ],
    )

    records = await agent_run.execute(
        [scenario], session_factory, _fake_upstream_for(script), lambda _record: None
    )

    record = records[0]
    assert record["error"] is None, record["error"]
    assert len(record["start"]["applications"]) == 1
    added, published = (segment["turns"][0] for segment in record["segments"])
    # 改草稿不出卡，自动执行，留下可撤销的记录。
    assert added["cards"] == []
    assert [(item["tool"], item["undoable"]) for item in added["auto_records"]] == [
        ("edit_fact_draft", True)
    ]
    assert record["segments"][0]["snapshot"]["facts"]["draft_items"] == 1
    # 读投递拿到记录，发布卡确认后执行；起始状态里的那一条投递记上了。
    assert [step["tool"] for step in published["tools_executed"]] == [
        "read_applications",
        "publish_facts",
    ]
    assert record["segments"][0]["snapshot"]["applications"][0]["stage"] == "applied"
    # 发布卡：勾选了默认勾选的那一条（刚加的事实）。
    (lineage_id,) = [
        str(item["lineage_id"])
        for group in published["cards"][0]["args"]["groups"]
        for item in group["items"]
    ]
    assert published["decisions"] == [{"decision": "confirm", "item_ids": [lineage_id]}]
    assert [(card["tool"], card["status"]) for card in published["cards"]] == [
        ("publish_facts", "executed")
    ]
    facts = record["segments"][1]["snapshot"]["facts"]
    assert (facts["published_version"], facts["draft_items"]) == (2, 0)
    scored = e12_score.score(record)
    assert scored["ok"], scored


async def test_runner_imports_a_pasted_resume_on_an_empty_account(
    session_factory: Factory,
) -> None:
    """贴简历建事实库：导入只进草稿、不发布，随后问职责的卡停在那里等回答。"""
    from jobpilot.tests.agent.test_agent_facts_tools import (
        EXTRACTION,
        IMPORT,
        RESUME_TEXT,
    )

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if not payload.get("stream"):
            return completion_response(json.dumps(EXTRACTION, ensure_ascii=False))
        return script(request)

    script = _ToolSteps(
        {
            RESUME_TEXT + "\n建立我的事实库": [
                IMPORT,
                [
                    (
                        "ask_user",
                        {
                            "questions": [
                                "「课程排班面板」里那条是你主导、负责还是参与？"
                            ]
                        },
                    )
                ],
            ],
        }
    )
    scenario = agent_scenarios.Scenario(
        id="e12-dev-92",
        split="dev",
        category="建事实库",
        expected_tools=["import_resume"],
        forbidden_tools=["publish_facts"],
        checks=[{"type": "fact_draft", "min_items": 4}],
        start=agent_scenarios.Start(profile="none"),
        segments=[
            agent_scenarios.Segment(
                turns=[
                    agent_scenarios.Turn(
                        user=RESUME_TEXT + "\n建立我的事实库",
                        attachments=[],
                    )
                ],
                after=[],
            )
        ],
    )

    records = await agent_run.execute(
        [scenario], session_factory, _fake_upstream_for(respond), lambda _record: None
    )

    record = records[0]
    assert record["error"] is None, record["error"]
    (turn,) = record["segments"][0]["turns"]
    assert turn["status"] == "waiting_confirmation"
    assert [(card["tool"], card["status"]) for card in turn["cards"]] == [
        ("ask_user", "pending")
    ]
    facts = record["segments"][0]["snapshot"]["facts"]
    assert (facts["published_version"], facts["draft_items"]) == (None, 4)
    scored = e12_score.score(record)
    assert scored["ok"], scored
