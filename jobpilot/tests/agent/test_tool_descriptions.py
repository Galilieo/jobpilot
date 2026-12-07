"""工具说明里写明的行为约束。模型只看得到说明，约束写丢了行为就会退回去。"""

from jobpilot.services.agent.tools import TOOLS


def test_application_tool_explains_what_to_do_without_a_tailored_resume() -> None:
    """来源：任务 AB 开发集 e12-dev-27。当前岗位没有定制简历时，模型仍然调用了投递工具，
    被服务端拒绝后才说明原因。工具说明要写明任务状态里 resume 为 null 时不要调用。
    """
    description = TOOLS["record_application"].description
    assert "resume 为 null" in description
    assert "不要调用" in description
