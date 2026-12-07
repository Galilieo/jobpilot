"""核对条目编辑请求中的原话及指向的简历条目。"""

import re
from collections.abc import Iterator
from uuid import UUID

from jobpilot.db.models import Message
from jobpilot.services.agent.arguments import EditResumeArgs
from jobpilot.services.tailoring.resume_content import Bullet, ResumeContent

_ORDINAL = re.compile(r"第\s*([0-9]{1,3}|[一二三四五六七八九十]{1,3})\s*条")
_ASSIGNMENT = re.compile(r"(?:改成|改为|替换成|替换为)[：:]?\s*")
_REPLACE_TARGET = re.compile(r"这条|该条|整条|这一条|唯一一条")
_NEGATIVE_EDIT = re.compile(r"不要|不用|别|不想|无需|不必")
_POLISH_REQUEST = re.compile(r"润色|写得|改得|更偏|改写|突出|简化|精简|优化")
# 替换正文后面允许出现的收尾字符：空白、引号和句末标点。
_TRAILING = ' \t\r\n」』"”。！!'
_CHINESE_DIGITS = {char: digit for digit, char in enumerate("零一二三四五六七八九")}


def _ordinal(text: str) -> int:
    if text.isdecimal():
        return int(text)
    if "十" in text:
        before, _, after = text.partition("十")
        return _CHINESE_DIGITS.get(before, 1) * 10 + _CHINESE_DIGITS.get(after, 0)
    return _CHINESE_DIGITS.get(text, 0)


def _bullets(resume: ResumeContent) -> Iterator[Bullet]:
    for section in resume.sections:
        for entry in section.entries:
            yield from entry.bullets


def bullet_positions(content: ResumeContent) -> dict[UUID, int]:
    """每条条目在整份简历里的序号，从 1 数：按栏目、经历、条目的顺序。

    授权规则里的「第 N 条」和 read_resume 返回的 bullet_no 都从这里取，两处必然一致。
    """
    return {
        bullet.bullet_id: number for number, bullet in enumerate(_bullets(content), 1)
    }


def _target_is_unique(content: ResumeContent, body: str, bullet_id: UUID) -> bool:
    positions = bullet_positions(content)
    matches = list(_ORDINAL.finditer(body))
    if not matches:
        return len(positions) == 1 and bullet_id in positions
    if len(matches) != 1:
        return False
    position = _ordinal(matches[0][1])
    # 条目顺序按当前简历的栏、经历、条目顺序。带局部栏目指示的序号需用户明确。
    before = body[: matches[0].start()]
    names = [section.title for section in content.sections]
    names.extend(
        entry.heading for section in content.sections for entry in section.entries
    )
    if len(positions) > 1 and any(name and name in before for name in names):
        return False
    return 1 <= position <= len(positions) and positions.get(bullet_id) == position


def replacement_args(message: Message | None, args: EditResumeArgs) -> EditResumeArgs:
    """替换模式下，把「第一条改成：X」这样的整句引用收窄成替换正文 X。

    模型常把整句话当引用。只认定位词（第 N 条、这条）之后的第一处「改成」，它后面的都算
    替换正文，去掉句末标点；正文里再有赋值词，由 authorized_edit 按原规则拒绝。
    引用里没有这样的赋值词时原样返回。
    """
    if args.mode != "replace":
        return args
    mark = next(
        (
            mark
            for mark in _ASSIGNMENT.finditer(args.quote)
            if _ORDINAL.search(args.quote[: mark.start()])
            or _REPLACE_TARGET.search(args.quote[: mark.start()])
        ),
        None,
    )
    if mark is None:
        return args
    # 整句引用会带上句末的句号；条目正文不带句末标点。
    body = args.quote[mark.end() :].rstrip(_TRAILING)
    return args.model_copy(update={"quote": body})


def authorized_edit(
    message: Message | None, resume: ResumeContent, args: EditResumeArgs
) -> bool:
    if message is None or message.content.count(args.quote) != 1:
        return False
    if any(args.quote in item["text"] for item in message.attachments_json):
        return False
    if args.mode == "polish":
        return (
            bool(_POLISH_REQUEST.search(args.quote))
            and _target_is_unique(resume, message.content, args.bullet_id)
            and not _NEGATIVE_EDIT.search(message.content)
        )
    before, _, after = message.content.partition(args.quote)
    assignments = list(_ASSIGNMENT.finditer(before))
    return (
        len(assignments) == 1
        and bool(_ORDINAL.search(before) or _REPLACE_TARGET.search(before))
        and not _NEGATIVE_EDIT.search(before)
        and not before[assignments[0].end() :].lstrip('「『"“')
        and after.strip(_TRAILING) == ""
        and _target_is_unique(resume, before, args.bullet_id)
        and not _ASSIGNMENT.search(args.quote)
        and not _ORDINAL.search(args.quote)
    )
