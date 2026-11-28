"""确认评测费用在发请求前预留，结算使用供应商 usage。"""

import json
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
from evals.runners import e1_extract_facts, w_budget


def test_frozen_git_state_ignores_untracked_files_but_not_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    tracked = ("jobpilot/app.py", "evals/runners/run.py")
    for name in tracked:
        (tmp_path / name).parent.mkdir(parents=True)
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "init")
    monkeypatch.setattr(e1_extract_facts, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(w_budget, "REPO_ROOT", tmp_path)

    # 未跟踪的文件不属于要跑的那个提交；本机一直留着不提交的 jobpilot/Dockerfile。
    (tmp_path / "jobpilot" / "Dockerfile").write_text(
        "FROM scratch\n", encoding="utf-8"
    )
    assert w_budget.frozen_git_state()["dirty"] is False

    (tmp_path / tracked[1]).write_text("x = 2\n", encoding="utf-8")
    assert w_budget.frozen_git_state()["dirty"] is True


class _SseUsage(httpx.AsyncByteStream):
    chunks: ClassVar[tuple[bytes, ...]] = (
        b'data: {"usage":{"prompt_tokens":',
        b'12,"completion_tokens":7}}\n\n',
        b"data: [DONE]\n\n",
    )

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class _SseCacheHits(httpx.AsyncByteStream):
    chunks: ClassVar[tuple[bytes, ...]] = (
        b'data: {"usage":{"prompt_tokens":1000,"completion_tokens":7,',
        b'"prompt_cache_hit_tokens":600}}\n\n',
        b"data: [DONE]\n\n",
    )

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


class _NoUsage(httpx.AsyncByteStream):
    """流断了也没收到 usage：用量未知，预留要一直占着。"""

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'


async def _budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approved: str):
    monkeypatch.setattr(
        w_budget, "frozen_git_state", lambda: {"commit": "fixed", "dirty": False}
    )
    path = tmp_path / "billing.json"
    w_budget.init(path, Decimal(approved), Decimal(approved))
    return w_budget.BatchBudget(path)


async def test_w_cache_hits_are_settled_at_the_cache_hit_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget = await _budget(tmp_path, monkeypatch, "1")

    def send(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_SseCacheHits()
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(send),
        event_hooks={"request": [budget.request], "response": [budget.response]},
    ) as client:
        await client.post(
            "https://synthetic.invalid/v1",
            json={"model": "deepseek-flash", "stream": True, "max_tokens": 10},
        )
    # 400 个未命中输入 × 2，600 个命中输入 × 0.04，7 个输出 × 8。
    assert budget.record["known_cost"] == 400 * 2 + 600 * 4 // 100 + 7 * 8
    assert budget.record["cache_hit_tokens"] == 600
    assert budget.record["reserved_cost"] == 0


async def test_w_unknown_usage_keeps_its_reservation_against_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget = await _budget(tmp_path, monkeypatch, "0.02")
    calls = []

    def send(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=_NoUsage()
            )
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_SseUsage()
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(send),
        event_hooks={"request": [budget.request], "response": [budget.response]},
    ) as client:
        payload = {"model": "deepseek-flash", "stream": True, "max_tokens": 2000}
        await client.post("https://synthetic.invalid/v1", json=payload)
        # 第一笔的用量未知，预留仍占着上限；这一笔本来放得下已知费用，但放不下在途预留。
        with pytest.raises(w_budget.BatchLimitReached):
            await client.post(
                "https://synthetic.invalid/v1", json={**payload, "max_tokens": 10}
            )
    assert len(calls) == 1
    assert budget.record["reserved_cost"] > 0
    assert json.loads(budget.path.read_text())["stopped"] == "next_request_exceeds_cap"


async def test_w_cap_stops_before_sending_and_uses_stream_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        w_budget, "frozen_git_state", lambda: {"commit": "fixed", "dirty": False}
    )
    path = tmp_path / "billing.json"
    w_budget.init(path, Decimal("0.02"), Decimal("0.01"))
    budget = w_budget.BatchBudget(path)
    calls = []

    def send(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, stream=_SseUsage()
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(send),
        event_hooks={"request": [budget.request], "response": [budget.response]},
    ) as client:
        payload = {"model": "deepseek-flash", "stream": True, "max_tokens": 10}
        result = await client.post("https://synthetic.invalid/v1", json=payload)
        assert result.content == b"".join(_SseUsage.chunks)
        assert budget.record["known_cost"] == 12 * 2 + 7 * 8
        assert budget.record["reserved_cost"] == 0
        with pytest.raises(w_budget.BatchLimitReached):
            await client.post(
                "https://synthetic.invalid/v1", json={**payload, "max_tokens": 2000}
            )
    assert len(calls) == 1
    assert json.loads(path.read_text())["stopped"] == "next_request_exceeds_cap"
