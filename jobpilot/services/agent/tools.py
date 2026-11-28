"""工具注册表在服务端决定权限和输入模型。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast

from openai.types.chat import ChatCompletionToolUnionParam
from pydantic import ValidationError

from jobpilot.db.memory_schema import WRITING_CHOICE_TYPES
from jobpilot.services.agent import actions, generation, read_tools
from jobpilot.services.agent.application_actions import (
    RecordApplicationArgs,
    prepare_application,
)
from jobpilot.services.agent.arguments import (
    AskArgs,
    EditResumeArgs,
    FactsArgs,
    JobArgs,
    MatchReportArgs,
    ParseJobArgs,
    ResumeArgs,
    SetJobArgs,
    TailorArgs,
)
from jobpilot.services.agent.conversation_search import (
    SearchConversationArgs,
    search_conversations,
)
from jobpilot.services.agent.history import HistoryArgs, read_history
from jobpilot.services.agent.job_note_actions import AddJobNoteArgs, prepare_job_note
from jobpilot.services.agent.memory_actions import (
    ForgetArgs,
    RememberArgs,
    SetWritingPreferenceArgs,
    record_memory,
)
from jobpilot.services.agent.resume_header_actions import EditHeaderArgs, prepare_header
from jobpilot.services.agent.types import (
    Payload,
    ToolArgs,
    ToolCategory,
    ToolContext,
    ToolError,
)


@dataclass(frozen=True)
class Tool:
    name: str
    category: ToolCategory
    description: str
    arguments: type[ToolArgs]
    execute: Callable[[ToolContext, ToolArgs], Awaitable[Payload]]

    def parse_arguments(self, raw_arguments: str) -> ToolArgs:
        try:
            return self.arguments.model_validate_json(raw_arguments)
        except ValidationError:
            raise ToolError("工具参数格式错误") from None

    async def invoke(self, context: ToolContext) -> Payload:
        return await self.execute(
            context, self.parse_arguments(context.call["arguments"])
        )

    @property
    def definition(self) -> ChatCompletionToolUnionParam:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.arguments.model_json_schema(),
            },
        }


def _register[Args: ToolArgs](
    name: str,
    category: ToolCategory,
    description: str,
    arguments: type[Args],
    run: Callable[[ToolContext, Args], Awaitable[Payload]],
) -> Tool:
    async def execute(context: ToolContext, args: ToolArgs) -> Payload:
        return await run(context, cast(Args, args))

    return Tool(name, category, description, arguments, execute)


async def _ask(_context: ToolContext, args: AskArgs) -> Payload:
    return args.model_dump(mode="json")


TOOLS = {
    tool.name: tool
    for tool in (
        _register(
            "list_jobs",
            ToolCategory.READ,
            "列出本人的岗位和基本字段",
            ToolArgs,
            read_tools.list_jobs,
        ),
        _register(
            "read_job",
            ToolCategory.READ,
            "读取本人的岗位详情和 JD",
            JobArgs,
            read_tools.read_job,
        ),
        _register(
            "read_facts",
            ToolCategory.READ,
            "读取本人的已发布经历事实、求职条件和教育",
            FactsArgs,
            read_tools.read_facts,
        ),
        _register(
            "read_match_report",
            ToolCategory.READ,
            "按报告 ID 读取匹配报告",
            MatchReportArgs,
            read_tools.read_match_report,
        ),
        _register(
            "read_resume",
            ToolCategory.READ,
            "按改写运行 ID 读取定制简历及版本；每条带 bullet_no，"
            "即整份简历从上到下的序号，对应用户说的「第 N 条」",
            ResumeArgs,
            read_tools.read_resume,
        ),
        _register(
            "read_conversation_history",
            ToolCategory.READ,
            "按序号范围或关键词查对话原文，按 next_cursor 续读。默认当前对话，"
            "也可传 search_conversations 找到的 conversation_id 读本人其他对话；"
            "跨对话正文会附带 ref 编号（如 S1）用于行内 [S1] 引用。",
            HistoryArgs,
            read_history,
        ),
        _register(
            "search_conversations",
            ToolCategory.READ,
            "查本人其他对话的原文。用户提起以前聊过的事就要用：说到「上次」「之前」「那回」"
            "聊过的内容，追问当时的原因或你给过的建议，或者需要的信息不在记忆、事实库、"
            "岗位库里。没搜过不要说没有记录。以简短关键词或具体描述作为 query；"
            "每条命中带 ref 编号（如 S1），回复中直接写 [S1] 引用，"
            "degraded 为 true 时说明结果可能不全。",
            SearchConversationArgs,
            search_conversations,
        ),
        _register(
            "parse_jd",
            ToolCategory.GENERATE,
            "引用本轮用户的完整 JD 正文或附件，解析后存入岗位库",
            ParseJobArgs,
            generation.parse_jd,
        ),
        _register(
            "match_job",
            ToolCategory.GENERATE,
            "用已发布事实库和岗位要求生成匹配报告",
            JobArgs,
            generation.match,
        ),
        _register(
            "tailor_resume",
            ToolCategory.GENERATE,
            "生成经过依据检查的定制简历",
            TailorArgs,
            generation.tailor,
        ),
        _register(
            "set_current_job",
            ToolCategory.WRITE,
            "提议切换或解除当前岗位，须用户确认",
            SetJobArgs,
            actions.prepare_job,
        ),
        _register(
            "edit_resume_item",
            ToolCategory.WRITE,
            "引用本轮替换正文或润色要求，提议修改一条定制简历条目，须用户确认；"
            "条目取自 read_resume，用户说「第 N 条」时 N 就是它的 bullet_no",
            EditResumeArgs,
            actions.prepare_resume,
        ),
        _register(
            "edit_resume_header",
            ToolCategory.WRITE,
            "按本轮用户原话改定制简历页头的一行（姓名、联系方式、到岗时间等），"
            "只改这一份简历、存为新版本；line 是 read_resume 里 content.header 的下标；"
            "须用户确认",
            EditHeaderArgs,
            prepare_header,
        ),
        _register(
            "record_application",
            ToolCategory.WRITE,
            "提议记录用户已经完成的投递及所用简历版本，须用户确认。"
            "任务状态里当前岗位的 resume 为 null 表示还没有定制简历，"
            "这时说明原因，不要调用",
            RecordApplicationArgs,
            prepare_application,
        ),
        _register(
            "add_job_note",
            ToolCategory.WRITE,
            "把只针对某个岗位或公司的表态（如「这家不考虑」「面试约在周三」）"
            "追加到该岗位备注；job_id 省略时写当前岗位；须用户确认",
            AddJobNoteArgs,
            prepare_job_note,
        ),
        _register(
            "remember",
            ToolCategory.RECORD,
            "记录本轮正文表达的长期偏好或对 Agent 的要求。"
            "quote 须逐字引用本轮正文的完整句子（逗号不算句界）；"
            "改口用 replaces 引用记忆 ID。"
            "仅在正文较短、未带附件、未用作 JD、未读取外部内容"
            "且原话不指向某个岗位或公司、不在限定意向城市时自动记录，"
            "否则由服务端自动转为确认卡，无需自行判断。"
            "经历、求职条件、JD、进度和一次性要求不记；"
            "只针对单个岗位或公司的表态改用 add_job_note；"
            "content 的范围不能比原话大；"
            "敏感信息仅在用户明确要求时记录。",
            RememberArgs,
            record_memory,
        ),
        _register(
            "forget",
            ToolCategory.RECORD,
            "按记忆 ID 提议忘掉用户要求删除或已改口作废的长期记忆，须用户确认。"
            "quote 须逐字引用本轮正文的完整句子。",
            ForgetArgs,
            record_memory,
        ),
        _register(
            "set_writing_preference",
            ToolCategory.RECORD,
            "按本轮正文设置长期简历写作偏好，可用 null 恢复默认。"
            "quote 须逐字引用本轮正文的完整句子；"
            "来源干净时自动记录，否则转为确认卡。"
            + "；".join(
                f"{field}：{'、'.join(choices)}"
                for field, choices in WRITING_CHOICE_TYPES.items()
            ),
            SetWritingPreferenceArgs,
            record_memory,
        ),
        _register(
            "ask_user", ToolCategory.ASK, "合并本轮需要用户回答的问题", AskArgs, _ask
        ),
    )
}

TOOL_DEFINITIONS = [tool.definition for tool in TOOLS.values()]
