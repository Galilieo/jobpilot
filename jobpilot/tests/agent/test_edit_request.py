"""验证条目编辑请求的原话核对：整句引用怎样收窄成替换正文。"""

from uuid import uuid4

from jobpilot.db.models import Message, MessageRole
from jobpilot.services.agent.actions.edit_request import (
    authorized_edit,
    replacement_args,
)
from jobpilot.services.agent.arguments import EditResumeArgs
from jobpilot.services.tailoring.resume_content import (
    Entry,
    ResumeContent,
    ResumeSection,
    bullet_of,
)


def _message(content: str) -> Message:
    return Message(role=MessageRole.USER, content=content, attachments_json=[])


def _args(quote: str, mode: str = "replace") -> EditResumeArgs:
    return EditResumeArgs(
        run_id=uuid4(),
        bullet_id=uuid4(),
        mode=mode,
        quote=quote,  # type: ignore[arg-type]
    )


def _resume() -> ResumeContent:
    return ResumeContent(
        header=["测试同学"],
        sections=[
            ResumeSection(
                title="实习经历",
                kind="internship",
                entries=[
                    Entry(
                        entry_id="e1",
                        experience="示例实习",
                        heading="示例实习",
                        title="示例实习",
                        bullets=[
                            bullet_of(uuid4(), "完成接口开发", [uuid4()], "passed", [])
                        ],
                    )
                ],
            )
        ],
    )


def test_whole_sentence_quote_narrows_to_the_replacement_body() -> None:
    message = _message("第一条改成：负责仓库出库对账工具的导入模块。")
    resume = _resume()
    bullet = resume.sections[0].entries[0].bullets[0]
    narrowed = replacement_args(
        message, _args("第一条改成：负责仓库出库对账工具的导入模块")
    )
    assert narrowed.quote == "负责仓库出库对账工具的导入模块"
    # 整句引用带着句末的句号：收窄后去掉，条目正文不带句末标点。
    whole = replacement_args(
        message, _args("第一条改成：负责仓库出库对账工具的导入模块。")
    )
    assert whole.quote == "负责仓库出库对账工具的导入模块"
    # 收窄以后，原来的授权规则按「第一条改成：X」通过。
    assert authorized_edit(
        message, resume, narrowed.model_copy(update={"bullet_id": bullet.bullet_id})
    )


def test_body_only_quote_and_polish_are_left_alone() -> None:
    message = _message("第一条改成：负责导入模块。")
    body_only = _args("负责导入模块")
    assert replacement_args(message, body_only) is body_only
    polish = _args("第一条写得再具体一点", mode="polish")
    assert replacement_args(message, polish) is polish


def test_assignment_word_inside_the_body_is_kept() -> None:
    # 正文里也有「改成」：只认定位词之后的第一处，后面的是正文。
    message = _message("第一条改成：把日志改成结构化输出。")
    narrowed = replacement_args(message, _args("第一条改成：把日志改成结构化输出"))
    assert narrowed.quote == "把日志改成结构化输出"


def test_a_second_assignment_in_the_body_is_still_rejected() -> None:
    message = _message("第一条改成：A。第二条改成：B。")
    resume = _resume()
    bullet = resume.sections[0].entries[0].bullets[0]
    narrowed = replacement_args(message, _args("第一条改成：A。第二条改成：B。"))
    assert narrowed.quote == "A。第二条改成：B"
    assert not authorized_edit(
        message, resume, narrowed.model_copy(update={"bullet_id": bullet.bullet_id})
    )
