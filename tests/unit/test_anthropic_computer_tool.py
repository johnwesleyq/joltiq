"""Database-free checks of the Anthropic computer-use adapter against the documented API shapes.

Reference: platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool
- `computer_toolset_20260801`: no beta header; rejects name/display_* fields; tool_use blocks carry toolset_name="computer".
- `computer_20251124`: beta header `computer-use-2025-11-24`; single `computer` tool with an `action` input.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "api"))

from joltiq.services.ai import computer as c  # noqa: E402


@pytest.mark.parametrize("model,legacy", [
    ("claude-opus-5-5", False), ("claude-sonnet-5-5", False), ("claude-haiku-5-5", False),
    ("claude-fable-5-2", False), ("anthropic.claude-sonnet-5-5-v1:0", False),
    ("claude-opus-5", True), ("claude-sonnet-5-20260115", True), ("claude-fable-5-1", True),
    ("claude-opus-4-8", True), ("claude-sonnet-4-6", True), ("claude-opus-4-5-20251101", True),
])
def test_tool_version_routing(model, legacy):
    assert c.uses_legacy_tool(model) is legacy


class _Resp:
    status_code = 200

    def __init__(self, body):
        self._b = body
        self.text = ""

    def json(self):
        return self._b


def _capture(monkeypatch, reply):
    seen = {}

    def fake_post(url, headers, json, timeout):
        seen.update(url=url, headers=headers, body=json)
        return _Resp(reply)

    monkeypatch.setattr(c.httpx, "post", fake_post)
    return seen


def test_toolset_request_and_parse(monkeypatch):
    seen = _capture(monkeypatch, {"content": [
        {"type": "text", "text": "Opening Settings."},
        {"type": "tool_use", "id": "tu_1", "name": "left_click", "toolset_name": "computer", "input": {"coordinate": [10, 20]}},
    ], "usage": {"input_tokens": 5, "output_tokens": 3}, "stop_reason": "tool_use"})
    t = c.AnthropicComputer("k").turn(model="claude-sonnet-5-5", system="s", messages=[{"role": "user", "content": "go"}],
                                     display={"width": 1280, "height": 800})
    tool = seen["body"]["tools"][0]
    assert tool["type"] == "computer_toolset_20260801"
    assert not {"name", "display_width_px", "display_height_px", "display_number"} & tool.keys()
    assert "anthropic-beta" not in seen["headers"]
    assert t.tool_uses[0].name == "left_click" and t.tool_uses[0].computer
    assert t.assistant_content[-1]["toolset_name"] == "computer"


def test_legacy_request_converts_transcript(monkeypatch):
    seen = _capture(monkeypatch, {"content": [
        {"type": "tool_use", "id": "tu_2", "name": "computer", "input": {"action": "type", "text": "hi"}},
    ], "usage": {}})
    history = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_1", "name": "screenshot", "toolset_name": "computer", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "toolset_name": "computer", "content": []}]},
    ]
    t = c.AnthropicComputer("k").turn(model="claude-opus-4-8", system="s", messages=history, display={"width": 1280, "height": 800})
    assert seen["headers"]["anthropic-beta"] == "computer-use-2025-11-24"
    assert seen["body"]["tools"][0]["type"] == "computer_20251124"
    sent = seen["body"]["messages"]
    assert sent[0]["content"][0] == {"type": "tool_use", "id": "tu_1", "name": "computer", "input": {"action": "screenshot"}}
    assert "toolset_name" not in sent[1]["content"][0]
    assert t.tool_uses[0].name == "type" and t.tool_uses[0].input == {"text": "hi"}
