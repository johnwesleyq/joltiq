"""Safety tests for the platform-neutral companion, using a fake platform and fake server (runs on any OS)."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from joltiq_agent.companion import Companion, parse_combo
from joltiq_agent.frames import Display, Frame, layout_hash

D = [Display(1, 0, 0, 1440, 900, 2.0, True)]


class FakePlatform:
    name = "fake"

    def __init__(self, answer=True):
        self.stop_event = threading.Event()
        self.answer = answer
        self.calls: list[tuple] = []
        self.displays_now = list(D)
        self.indicator = None
        self.asked: list[str] = []

    def displays(self):
        return self.displays_now

    def capture(self, max_long_edge, generation):
        return Frame(b"\x89PNG\r\n\x1a\nfake", 1280, 800, 0, 0, 1440, 900, tuple(self.displays_now),
                     layout_hash(self.displays_now), generation)

    def __getattr__(self, name):
        def rec(*a):
            self.calls.append((name, *a))
            return (10.0, 20.0) if name == "cursor" else True
        return rec

    def ask(self, title, text, ok="Allow", cancel="Decline"):
        self.asked.append(text)
        return self.answer

    def show_indicator(self, text):
        self.indicator = text

    def hide_indicator(self):
        self.indicator = None


class Resp:
    def __init__(self, code=200, body=None):
        self.status_code, self._b = code, body or {}

    def json(self):
        return self._b

    def raise_for_status(self):
        pass


class FakeClient:
    def __init__(self, d: Path):
        self.dir = d
        self.sent: list[tuple] = []

    def request(self, method, path, *, json_body=None, raw=None, content_type=None):
        self.sent.append((method, path, json_body, raw))
        return Resp()

    def verify(self, env):
        return env


@pytest.fixture
def setup(tmp_path):
    p, c = FakePlatform(), FakeClient(tmp_path)
    comp = Companion(c, p, user_name="tester")
    return comp, p, c


def _consent(comp, mode="fix"):
    comp.handle({"type": "session.begin", "session_id": "s1"})
    comp.handle({"type": "computer_use.begin", "session_id": "s1", "computer_use_run_id": "r1", "mode": mode, "goal": "Fix printer"})


def _cmd(cid, action, params=None, mode="fix", run="r1"):
    return {"type": "action", "command_id": cid, "session_id": "s1", "computer_use_run_id": run,
            "computer_use_mode": mode, "action": action, "params": params or {}}


def _result(c, cid):
    return next(j for m, p, j, r in c.sent if p == f"/commands/{cid}/result")


def test_consent_posts_and_shows_indicator(setup):
    comp, p, c = setup
    _consent(comp)
    paths = [x[1] for x in c.sent]
    assert "/sessions/s1/local-consent" in paths and "/computer-use/r1/local-consent" in paths
    assert "Fix printer" in p.asked[1] and "CONTROL" in p.asked[1]
    assert p.indicator and "controlling" in p.indicator


def test_no_action_without_consent(tmp_path):
    p, c = FakePlatform(answer=False), FakeClient(tmp_path)
    comp = Companion(c, p)
    _consent(comp)
    comp.execute(_cmd("c1", "screen.capture"))
    assert _result(c, "c1")["status"] == "rejected"
    assert not any(x[0] == "click" for x in p.calls)


def test_capture_then_bound_click(setup):
    comp, p, c = setup
    _consent(comp)
    comp.execute(_cmd("c1", "screen.capture"))
    r = _result(c, "c1")["result"]
    assert r["frame_generation"] == 1 and len(r["layout_hash"]) == 64
    assert any(x[1] == "/commands/c1/screenshot" for x in c.sent)  # screenshot uploaded before result
    order = [x[1] for x in c.sent]
    assert order.index("/commands/c1/screenshot") < order.index("/commands/c1/result")
    comp.execute(_cmd("c2", "input.click", {"x": 640, "y": 400, "frame_generation": 1, "layout_hash": r["layout_hash"]}))
    assert _result(c, "c2")["status"] == "done"
    click = next(x for x in p.calls if x[0] == "click")
    assert click[1] == pytest.approx((640 + 0.5) * 1440 / 1280) and click[2] == pytest.approx((400 + 0.5) * 900 / 800)


def test_stale_frame_and_layout_change_refused(setup):
    comp, p, c = setup
    _consent(comp)
    comp.execute(_cmd("c1", "screen.capture"))
    h = _result(c, "c1")["result"]["layout_hash"]
    comp.execute(_cmd("c2", "input.click", {"x": 1, "y": 1, "frame_generation": 99, "layout_hash": h}))
    assert _result(c, "c2")["status"] == "rejected"
    p.displays_now = [*D, Display(2, 1440, 0, 1920, 1080, 1.0)]
    comp.execute(_cmd("c3", "input.click", {"x": 1, "y": 1, "frame_generation": 1, "layout_hash": h}))
    assert "arrangement changed" in _result(c, "c3")["result"]["error"]
    assert not any(x[0] == "click" for x in p.calls)


def test_guide_mode_has_no_input(setup):
    comp, p, c = setup
    _consent(comp, mode="guide")
    comp.execute(_cmd("c1", "screen.capture", mode="guide"))
    h = _result(c, "c1")["result"]["layout_hash"]
    comp.execute(_cmd("c2", "input.click", {"x": 1, "y": 1, "frame_generation": 1, "layout_hash": h}, mode="guide"))
    assert "Guide mode" in _result(c, "c2")["result"]["error"]
    comp.execute(_cmd("c3", "guide.highlight", {"x": 100, "y": 100, "width": 72, "height": 44, "instruction": "Click here",
                                                 "frame_generation": 1, "layout_hash": h}, mode="guide"))
    assert _result(c, "c3")["status"] == "done"
    assert any(x[0] == "show_guide" for x in p.calls) and not any(x[0] == "click" for x in p.calls)


def test_mode_mismatch_refused(setup):
    comp, p, c = setup
    _consent(comp, mode="guide")
    comp.execute(_cmd("c1", "screen.capture", mode="fix"))
    assert _result(c, "c1")["status"] == "rejected"


def test_secret_typing_refused(setup):
    comp, p, c = setup
    _consent(comp)
    comp.execute(_cmd("c1", "screen.capture"))
    h = _result(c, "c1")["result"]["layout_hash"]
    comp.execute(_cmd("c2", "input.type", {"text": "password: hunter2", "frame_generation": 1, "layout_hash": h}))
    assert "secret" in _result(c, "c2")["result"]["error"]
    assert not any(x[0] == "type_text" for x in p.calls)


def test_stop_refuses_input_and_notifies_server(setup):
    comp, p, c = setup
    _consent(comp)
    comp.execute(_cmd("c1", "screen.capture"))
    p.stop_event.set()
    comp._send_stop()
    assert ("POST", "/computer-use/r1/stop", None, None) in c.sent and ("POST", "/sessions/s1/stop", None, None) in c.sent
    comp.execute(_cmd("c2", "input.key", {"combo": "Return", "frame_generation": 1, "layout_hash": "a" * 64}))
    assert _result(c, "c2")["status"] == "rejected"
    assert p.indicator is None


def test_redelivered_command_is_not_repeated(setup):
    comp, p, c = setup
    _consent(comp)
    comp.execute(_cmd("c1", "screen.capture"))
    h = _result(c, "c1")["result"]["layout_hash"]
    cmd = _cmd("c2", "input.key", {"combo": "cmd+s", "frame_generation": 1, "layout_hash": h})
    comp.execute(cmd)
    comp2 = Companion(c, p)  # simulated restart, same journal on disk
    comp2.sessions, comp2.runs = comp.sessions, comp.runs
    comp2.execute(cmd)
    assert sum(1 for x in p.calls if x[0] == "key") == 1


def test_parse_combo():
    assert parse_combo("ctrl+shift+s") == (["ctrl", "shift"], "s")
    assert parse_combo("Return") == ([], "return")
    assert parse_combo("super+space") == (["cmd"], "space")
    with pytest.raises(ValueError):
        parse_combo("hyper+x")
