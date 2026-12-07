"""验证记忆范围的两条数据驱动兜底：单岗位表态和限定意向城市的说法。"""

import pytest

from jobpilot.services.memory.memory_scope import (
    targets_job_criteria,
    targets_single_job,
)


@pytest.mark.parametrize(
    "quote",
    ["我只看上海的岗位。", "只考虑杭州和南京。", "想去北京实习。", "意向城市是成都。"],
)
def test_city_limiting_statements_target_job_criteria(quote: str) -> None:
    # 限定某个城市是在说意向城市，属于求职条件，不自动记成长期偏好。
    assert targets_job_criteria(quote)


@pytest.mark.parametrize(
    "quote",
    [
        "我不投外包公司。",  # 长期偏好，应该记住
        "城市不限了，远程的也可以。",  # 改口后放宽，不是限定
        "不去北京的岗位。",  # 排除某个城市，求职条件表达不了
        "优先考虑远程办公的岗位。",
        "这家公司我不考虑外包。",  # 单岗位表态走另一条规则
    ],
)
def test_other_statements_do_not_target_job_criteria(quote: str) -> None:
    assert not targets_job_criteria(quote)


def test_single_job_rule_is_unchanged() -> None:
    assert targets_single_job("这家我不考虑外包。")
    assert not targets_job_criteria("这家我不考虑外包。")
