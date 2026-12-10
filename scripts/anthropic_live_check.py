#!/usr/bin/env python3
"""One-minute live check that your Anthropic key works with JoltIQ's computer-use adapter.

Usage (from the repo root):
    ANTHROPIC_API_KEY=sk-ant-... python3 scripts/anthropic_live_check.py [model]

It sends one real request with a blank 1280x800 screenshot and prints the first action Claude chooses.
Nothing on your computer is clicked. Cost: a fraction of a cent.
"""
from __future__ import annotations

import base64
import os
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))

from joltiq.services.ai.computer import AnthropicComputer, uses_legacy_tool  # noqa: E402


def blank_png(w: int, h: int) -> bytes:
    raw = b"".join(b"\x00" + b"\xff\xff\xff" * w for _ in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def main() -> int:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        print("Set ANTHROPIC_API_KEY first.")
        return 2
    model = sys.argv[1] if len(sys.argv) > 1 else "claude-sonnet-5-5"
    img = base64.b64encode(blank_png(1280, 800)).decode()
    msgs = [{"role": "user", "content": [
        {"type": "text", "text": "GOAL: Open the Start menu. Here is the screen now (1280x800 pixels)."},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img}},
    ]}]
    tool = "computer_20251124 (legacy)" if uses_legacy_tool(model) else "computer_toolset_20260801"
    print(f"Model: {model}  Tool: {tool}")
    turn = AnthropicComputer(key).turn(model=model, system="You are a careful IT support agent.", messages=msgs,
                                       display={"width": 1280, "height": 800}, max_tokens=512)
    print("Claude said:", (turn.text or "(no text)")[:300])
    for u in turn.tool_uses:
        print(f"Chosen action: {u.name} {u.input}  (computer tool: {u.computer})")
    print(f"Tokens in/out: {turn.input_tokens}/{turn.output_tokens}  Latency: {turn.latency_ms} ms")
    print("PASS: the live API accepted JoltIQ's computer-use request." if turn.tool_uses or turn.text else "No output returned.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
