"""工具注册表在服务端决定权限和输入模型。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

from openai.types.chat import ChatCompletionToolUnionParam
from pydantic import ValidationError

from jobpilot.db.memory_schema import WRITING_CHOICE_TYPES
from jobpilot.services.agent.actions import actions, generation, read_tools
from jobpilot.services.agent.actions.application_actions import (
    DeleteApplicationArgs,
    ReadApplicationsArgs,
    RecordApplicationArgs,
    UpdateApplicationArgs,
    prepare_application,
    prepare_application_delete,
    prepare_application_update,
    read_applications,
)
from jobpilot.services.agent.actions.conversation_search import (
    SearchConversationArgs,
    search_conversations,
)
from jobpilot.services.agent.actions.fact_actions import (
    EditFactDraftArgs,
    ImportResumeArgs,
    edit_fact_draft,
    import_resume,
)
from jobpilot.services.agent.actions.fact_publish_actions import (
    PublishFactsArgs,
    prepare_publish,
)
from jobpilot.services.agent.actions.history import HistoryArgs, read_history
from jobpilot.services.agent.actions.job_edit_actions import (
    DeleteJobArgs,
    UpdateJobFieldsArgs,
    prepare_job_delete,
    prepare_job_fields,
)
from jobpilot.services.agent.actions.job_note_actions import (
    AddJobNoteArgs,
    prepare_job_note,
)
from jobpilot.services.agent.actions.memory_actions import (
    ForgetArgs,
    RememberArgs,
    SetWritingPreferenceArgs,
    record_memory,
)
from jobpilot.services.agent.actions.resume_header_actions import (
    EditHeaderArgs,
    prepare_header,
)
from jobpilot.services.agent.actions.resume_version_actions import (
    ResetResumeArgs,
    UseFactsArgs,
    prepare_reset,
    prepare_use_facts,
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
from jobpilot.services.agent.types import (
    Payload,
    ToolArgs,
    ToolCategory,
    ToolContext,
    ToolError,
)


@dataclass(frozen=True)
class Tool:
    # 类别决定程序怎么放行（见 ToolCategory）；下面两项说明这次调用的后果，
    # 界面据此显示「可撤销」或「不可撤销」。思路同 MCP 的工具标注。
    name: str
    category: ToolCategory
    description: str
    arguments: type[ToolArgs]
    execute: Callable[[ToolContext, ToolArgs], Awaitable[Payload]]
    deletes: bool = False  # 会删掉用户已有的数据；这类工具必须出确认卡
    undoable: bool = False  # 执行后能不能一步撤销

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
                "parameters": _compact_schema(self.arguments.model_json_schema()),
            },
        }


def _compact_schema(node: Any) -> Any:
    """去掉模型用不着的样板字段。

    Pydantic 给每个属性都生成 title，可选字段还带一个为 null 的 default；它们不参与
    校验，只是让每次请求都多带几千字节。工具越多，这笔固定开销越值得省。
    """
    if isinstance(node, dict):
        return {
            key: _compact_schema(value)
            for key, value in node.items()
            if key != "title" and not (key == "default" and value is None)
        }
    if isinstance(node, list):
        return [_compact_schema(item) for item in node]
    return node


def _register[Args: ToolArgs](
    name: str,
    category: ToolCategory,
    description: str,
    arguments: type[Args],
    run: Callable[[ToolContext, Args], Awaitable[Payload]],
    *,
    deletes: bool = False,
    undoable: bool = False,
) -> Tool:
    # 删除是靠确认卡拦住的：标成会删东西的工具不是写入类，注册时就报错。
    if deletes and category is not ToolCategory.WRITE:
        raise ValueError(f"{name} 会删除数据，必须是写入类工具")

    async def execute(context: ToolContext, args: ToolArgs) -> Payload:
        return await run(context, cast(Args, args))

    return Tool(name, category, description, arguments, execute, deletes, undoable)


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
            "read_fact_draft",
            ToolCategory.READ,
            "读事实库草稿：每条事实、求职条件、教育的状态和核对原因，"
            "以及修订号 revision。"
            "改草稿（edit_fact_draft）和发布（publish_facts）之前先读，"
            "条目 ID 和 expected_revision 都从这里取",
            ToolArgs,
            read_tools.read_fact_draft,
        ),
        _register(
            "import_resume",
            ToolCategory.GENERATE,
            "把本轮的简历正文或附件保存并拆成事实草稿，"
            "与「我的 → 经历」里上传简历是同一个流程；"
            "只进草稿，要发布另外调用 publish_facts。"
            "source 填 message 或附件序号，会花一次模型调用。"
            "用户贴简历要建事实库、补充或更新经历时直接调用",
            ImportResumeArgs,
            import_resume,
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
            undoable=True,
        ),
        _register(
            "edit_resume_item",
            ToolCategory.WRITE,
            "引用本轮替换正文或润色要求，提议修改一条定制简历条目，须用户确认；"
            "条目取自 read_resume，用户说「第 N 条」时 N 就是它的 bullet_no",
            EditResumeArgs,
            actions.prepare_resume,
            undoable=True,
        ),
        _register(
            "edit_resume_header",
            ToolCategory.WRITE,
            "按本轮用户原话改定制简历页头的一行（姓名、联系方式、到岗时间等），"
            "只改这一份简历、存为新版本；line 是 read_resume 里 content.header 的下标；"
            "须用户确认",
            EditHeaderArgs,
            prepare_header,
            undoable=True,
        ),
        _register(
            "use_facts_for_bullet",
            ToolCategory.WRITE,
            "把定制简历的一条条目改用事实原文（放弃模型改写），存为新版本，须用户确认；"
            "卡片显示改前改后的正文。条目取自 read_resume 的 bullet_id，"
            "用户说「第 N 条」时 N 就是它的 bullet_no",
            UseFactsArgs,
            prepare_use_facts,
            undoable=True,
        ),
        _register(
            "reset_resume",
            ToolCategory.WRITE,
            "把定制简历重置回系统生成的第一版，存为新版本，须用户确认；"
            "之前的修改都留在历史版本里。用户说重置、恢复成原来的样子时用",
            ResetResumeArgs,
            prepare_reset,
            undoable=True,
        ),
        _register(
            "record_application",
            ToolCategory.WRITE,
            "提议记录用户已经完成的投递及所用简历版本，须用户确认。"
            "任务状态里当前岗位的 resume 为 null 表示还没有定制简历，"
            "这时说明原因，不要调用",
            RecordApplicationArgs,
            prepare_application,
            undoable=True,
        ),
        _register(
            "add_job_note",
            ToolCategory.WRITE,
            "把只针对某个岗位或公司的表态（如「这家不考虑」「面试约在周三」）"
            "追加到该岗位备注；job_id 省略时写当前岗位；须用户确认",
            AddJobNoteArgs,
            prepare_job_note,
            undoable=True,
        ),
        _register(
            "update_job_fields",
            ToolCategory.WRITE,
            "修改本人岗位库里的岗位字段：公司、岗位名称、地点、薪资、要求、关键词、备注、"
            "是否归档，与岗位详情页的编辑相同，须用户确认；卡片显示修改前后的对照。"
            "job_id 省略时用当前岗位，只给要改的字段。"
            "用户说岗位信息写错了、公司改名、地点不对时用；"
            "只针对这家公司的表态用 add_job_note",
            UpdateJobFieldsArgs,
            prepare_job_fields,
            undoable=True,
        ),
        _register(
            "delete_job",
            ToolCategory.WRITE,
            "从岗位库删除岗位，须用户确认，删除后不可撤销。会一起删掉它的匹配报告和定制简历，"
            "投递记录保留但不再关联岗位；卡片写明实际会删掉多少。"
            "job_id 省略时用当前岗位。只有用户明确说删除、不要这个岗位时才调用",
            DeleteJobArgs,
            prepare_job_delete,
            deletes=True,
        ),
        _register(
            "read_applications",
            ToolCategory.READ,
            "列出本人的投递记录：岗位、阶段、日期、渠道和修订号 revision。"
            "改投递（update_application、delete_application）之前先读，"
            "application_id 和 expected_revision 从这里取；job_id 省略时列全部",
            ReadApplicationsArgs,
            read_applications,
        ),
        _register(
            "update_application",
            ToolCategory.WRITE,
            "修改一条投递记录：阶段、阶段日期、渠道或投递日期，与投递页的编辑相同，须用户确认；"
            "卡片显示修改前后的对照。日期不能晚于今天。"
            "用户说进了面试、笔试没过、拿到 offer、投递日期写错了时用",
            UpdateApplicationArgs,
            prepare_application_update,
            undoable=True,
        ),
        _register(
            "delete_application",
            ToolCategory.WRITE,
            "删除一条投递记录，须用户确认，删除后不可撤销。"
            "只有用户明确说删掉这条投递记录时才用",
            DeleteApplicationArgs,
            prepare_application_delete,
            deletes=True,
        ),
        _register(
            "edit_fact_draft",
            ToolCategory.RECORD,
            "改事实库草稿，自动执行、可撤销，发布时才由用户确认。"
            "operation 取 add、edit、delete、"
            "set_responsibility、edit_criterion、delete_criterion、add_education、edit_education、"
            "delete_education，对应「我的 → 经历」里的操作；"
            "expected_revision 取 read_fact_draft 的 "
            "revision。add 和改写正文必须带 quote，逐字引用本轮用户原话，"
            "附件里的文字不算；"
            "add 无需填写 responsibility，职责不明确时直接存为待核对；"
            "set_responsibility 采用用户在本轮提问卡上的明确回答，"
            "或用 quote 逐字引用本轮正文里的职责回答。"
            "用户说起自己的经历、求职条件（到岗天数、实习时长、最早到岗、目标方向、意向城市）"
            "或教育时直接改草稿，不要让用户去页面填",
            EditFactDraftArgs,
            edit_fact_draft,
            undoable=True,
        ),
        _register(
            "publish_facts",
            ToolCategory.WRITE,
            "把事实库草稿发布成新版本，须用户确认。卡片按经历列出这次要生效的新增、修改、删除，"
            "带核对原因的条目由用户逐条勾选；"
            "expected_revision 取 read_fact_draft 的 revision。"
            "仅在用户要求发布或让改动生效时调用",
            PublishFactsArgs,
            prepare_publish,
            undoable=True,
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
            undoable=True,
        ),
        _register(
            "forget",
            ToolCategory.RECORD,
            "按记忆 ID 提议忘掉用户要求删除或已改口作废的长期记忆，须用户确认。"
            "quote 须逐字引用本轮正文的完整句子。",
            ForgetArgs,
            record_memory,
            undoable=True,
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
            undoable=True,
        ),
        _register(
            "ask_user",
            ToolCategory.ASK,
            "合并本轮需要用户回答的问题",
            AskArgs,
            _ask,
            undoable=True,
        ),
    )
}

TOOL_DEFINITIONS = [tool.definition for tool in TOOLS.values()]
