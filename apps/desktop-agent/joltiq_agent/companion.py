"""The companion loop: poll signed envelopes, ask the person at the computer, execute allowed commands, report back.

This module holds every safety rule and is platform-neutral, so it is fully unit-tested on any OS. A native driver
(see `joltiq_agent.mac`) supplies only screen capture, input injection and the on-screen UI through `Platform`.

Rules enforced here, matching the Windows companion:
* nothing runs without local consent to the support session AND to the exact computer-use goal and Guide/Fix mode;
* Guide mode has no input path at all; only Fix mode may click, type, press keys or scroll;
* every command passes the local policy (`policy.check`) even though it is signed;
* mutating input is bound to the latest frame generation + display-layout hash;
* an executed command is journalled (with its screenshot) before anything is uploaded, so a restart re-uploads the
  result instead of repeating the input;
* the STOP control refuses all further input and tells the server to stop every active run and session.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from . import policy
from .frames import Display, Frame, FrameError, FrameTracker
from .protocol import DeviceClient, ProtocolError, _write_private

log = logging.getLogger("joltiq.companion")

GUIDE_ALLOWED = {"screen.capture", "input.wait", "input.cursor", "guide.highlight", "guide.clear"}
MUTATING = {"input.click", "input.drag", "input.move", "input.mouse", "input.type", "input.key", "input.scroll"}
MODIFIERS = {"ctrl": "ctrl", "control": "ctrl", "shift": "shift", "alt": "alt", "option": "alt", "opt": "alt",
             "cmd": "cmd", "command": "cmd", "super": "cmd", "meta": "cmd", "win": "cmd", "fn": "fn"}


def parse_combo(combo: str) -> tuple[list[str], str]:
    """'ctrl+shift+s' -> (['ctrl', 'shift'], 's'); 'Return' -> ([], 'return'). Modifiers normalised for macOS."""
    parts = [p.strip().lower() for p in re.split(r"\+", combo.strip()) if p.strip()]
    if not parts:
        raise ValueError("empty key combination")
    *mods, key = parts
    out = []
    for m in mods:
        if m not in MODIFIERS:
            raise ValueError(f"unknown modifier {m}")
        out.append(MODIFIERS[m])
    if key in MODIFIERS and not mods:
        return [], MODIFIERS[key]
    return out, key


class Platform(Protocol):
    name: str
    stop_event: threading.Event

    def displays(self) -> list[Display]: ...
    def capture(self, max_long_edge: int, generation: int) -> Frame: ...
    def click(self, x: float, y: float, button: str, count: int, modifiers: list[str]) -> None: ...
    def drag(self, x: float, y: float, to_x: float, to_y: float) -> None: ...
    def move(self, x: float, y: float) -> None: ...
    def mouse(self, state: str) -> None: ...
    def type_text(self, text: str) -> None: ...
    def key(self, modifiers: list[str], key: str, repeat: int, hold_seconds: float) -> None: ...
    def scroll(self, x: float, y: float, direction: str, amount: int) -> None: ...
    def cursor(self) -> tuple[float, float]: ...
    def open_url(self, url: str) -> bool: ...
    def ask(self, title: str, text: str, ok: str = "Allow", cancel: str = "Decline") -> bool: ...
    def show_indicator(self, text: str) -> None: ...
    def hide_indicator(self) -> None: ...
    def show_guide(self, x: float, y: float, w: float, h: float, instruction: str) -> None: ...
    def clear_guide(self) -> None: ...


class Journal:
    """Executed-command journal (user-only file). Entries survive restarts so input is never repeated."""

    def __init__(self, directory: Path):
        self.dir = directory
        self.path = directory / "journal.json"
        self.data: dict[str, dict] = json.loads(self.path.read_text()) if self.path.exists() else {}

    def _save(self) -> None:
        _write_private(self.path, json.dumps(self.data).encode())

    def get(self, cid: str) -> dict | None:
        return self.data.get(cid)

    def record(self, cid: str, status: str, result: dict, png: bytes | None) -> None:
        entry: dict[str, Any] = {"status": status, "result": result, "uploaded": False, "at": time.time()}
        if png:
            shot = self.dir / "shots" / f"{cid}.png"
            _write_private(shot, png)
            entry["screenshot"] = str(shot)
        self.data[cid] = entry
        self._save()

    def mark_uploaded(self, cid: str) -> None:
        e = self.data.get(cid)
        if e:
            e["uploaded"] = True
            shot = e.pop("screenshot", None)
            if shot:
                try:
                    os.remove(shot)
                except OSError:
                    pass
            # keep entries for a day so a re-delivered command is recognised
            cutoff = time.time() - 86400
            self.data = {k: v for k, v in self.data.items() if not (v.get("uploaded") and v.get("at", 0) < cutoff)}
            self._save()


class Companion:
    def __init__(self, client: DeviceClient, platform: Platform, *, user_name: str = ""):
        self.client = client
        self.p = platform
        self.user_name = user_name or os.environ.get("USER", "")
        self.frames = FrameTracker()
        self.journal = Journal(client.dir)
        self.sessions: dict[str, bool] = {}  # session_id -> locally accepted
        self.runs: dict[str, dict] = {}  # run_id -> {session_id, mode, goal, accepted}
        self.answered: set[str] = set()  # approval interaction ids already shown
        self._stop_sent = False

    # ---------- loop ----------
    def run_forever(self, interval: float = 1.5) -> None:
        self.flush_journal()
        while True:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - keep the companion alive; the server times out stuck commands
                log.warning("poll failed: %s", e)
                time.sleep(5)
            time.sleep(interval)

    def tick(self) -> None:
        if self.p.stop_event.is_set():
            self._send_stop()
        r = self.client.request("GET", "/poll")
        r.raise_for_status()
        for env in r.json().get("envelopes", []):
            try:
                body = self.client.verify(env)
            except ProtocolError as e:
                log.warning("refused envelope: %s", e)
                continue
            self.handle(body)

    def handle(self, body: dict) -> None:
        kind = body.get("type")
        if kind == "session.begin":
            self._session_begin(body)
        elif kind == "session.end":
            self._session_end(str(body.get("session_id")))
        elif kind == "computer_use.begin":
            self._run_begin(body)
        elif kind == "computer_use.approval":
            self._approval(body)
        elif kind == "computer_use.end":
            self._run_end(str(body.get("computer_use_run_id")))
        elif kind == "action":
            self.execute(body)

    # ---------- consent ----------
    def _session_begin(self, b: dict) -> None:
        sid = str(b["session_id"])
        if sid in self.sessions:
            return
        accepted = self.p.ask("JoltIQ support session",
                              f"{b.get('requested_by') or 'A support technician'} wants to start a support session on this computer.\n\n"
                              "You will be asked again before anything is controlled.")
        self.sessions[sid] = accepted
        self.client.request("POST", f"/sessions/{sid}/local-consent", json_body={"accepted": accepted, "user_display_name": self.user_name})

    def _session_end(self, sid: str) -> None:
        self.sessions.pop(sid, None)
        for rid in [r for r, v in self.runs.items() if v["session_id"] == sid]:
            self._run_end(rid)

    def _run_begin(self, b: dict) -> None:
        rid, sid, mode = str(b["computer_use_run_id"]), str(b["session_id"]), str(b.get("mode"))
        known = self.runs.get(rid)
        if known and known["mode"] == mode and known["goal"] == b.get("goal"):
            return
        if not self.sessions.get(sid):
            return  # the session itself must be accepted first
        if mode == "fix":
            text = (f"JoltIQ wants to CONTROL this computer (mouse and keyboard) to:\n\n{b.get('goal')}\n\n"
                    "You can stop it at any time from the JoltIQ menu-bar icon (Stop).")
        else:
            text = f"JoltIQ wants to SEE your screen and highlight steps for you (it will not click or type) to:\n\n{b.get('goal')}"
        accepted = self.p.ask("Allow JoltIQ?", text)
        self.runs[rid] = {"session_id": sid, "mode": mode, "goal": b.get("goal"), "accepted": accepted}
        self.client.request("POST", f"/computer-use/{rid}/local-consent", json_body={"accepted": accepted})
        if accepted:
            self._stop_sent = False
            self.p.stop_event.clear()
            self.p.show_indicator("JoltIQ is controlling this computer — Stop" if mode == "fix" else "JoltIQ is viewing your screen — Stop")

    def _run_end(self, rid: str) -> None:
        self.runs.pop(rid, None)
        self.p.clear_guide()
        if not any(v["accepted"] for v in self.runs.values()):
            self.p.hide_indicator()

    def _approval(self, b: dict) -> None:
        rid, iid = str(b["computer_use_run_id"]), str(b.get("interaction_id"))
        if iid in self.answered or not (self.runs.get(rid) or {}).get("accepted"):
            return
        self.answered.add(iid)
        ok = self.p.ask("JoltIQ needs your OK", str(b.get("text"))[:1000], ok="Approve", cancel="Deny")
        self.client.request("POST", f"/computer-use/{rid}/respond", json_body={"approved": ok})

    def _send_stop(self) -> None:
        if self._stop_sent:
            return
        self._stop_sent = True
        for rid, v in list(self.runs.items()):
            try:
                self.client.request("POST", f"/computer-use/{rid}/stop")
            except Exception as e:  # noqa: BLE001 - best effort, reported in the log
                log.warning("stop run failed: %s", e)
            self.runs[rid] = {**v, "accepted": False}
        for sid in [s for s, ok in self.sessions.items() if ok]:
            try:
                self.client.request("POST", f"/sessions/{sid}/stop")
            except Exception as e:  # noqa: BLE001 - best effort, reported in the log
                log.warning("stop session failed: %s", e)
            self.sessions[sid] = False
        self.p.clear_guide()
        self.p.hide_indicator()

    # ---------- commands ----------
    def _refusal(self, b: dict) -> str | None:
        action, params = str(b.get("action")), b.get("params") or {}
        if self.p.stop_event.is_set():
            return "stopped by the person at the computer"
        sid = str(b.get("session_id"))
        if not self.sessions.get(sid):
            return "the support session was not accepted on this computer"
        rid = b.get("computer_use_run_id")
        run = self.runs.get(str(rid)) if rid else None
        if not run or not run["accepted"] or run["session_id"] != sid:
            return "this computer-use run was not accepted on this computer"
        if b.get("computer_use_mode") != run["mode"]:
            return "the command's mode does not match what the person accepted"
        if run["mode"] != "fix" and action not in GUIDE_ALLOWED:
            return "Guide mode cannot control the mouse or keyboard"
        if action.startswith("guide."):
            return None if run["mode"] == "guide" or action == "guide.clear" else "highlights are only used in Guide mode"
        return policy.check(action, params)

    def execute(self, b: dict) -> None:
        cid = str(b["command_id"])
        if self.journal.get(cid):
            self._upload(cid)  # already executed: never repeat input
            return
        refusal = self._refusal(b)
        if refusal:
            self.journal.record(cid, "rejected", {"ok": False, "error": refusal}, None)
        else:
            try:
                result, png = self._perform(str(b["action"]), b.get("params") or {})
                self.journal.record(cid, "done", result, png)
            except FrameError as e:
                self.journal.record(cid, "rejected", {"ok": False, "error": str(e)}, None)
            except Exception as e:
                log.exception("command failed")
                self.journal.record(cid, "failed", {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}, None)
        self._upload(cid)

    def _frame(self, params: dict) -> Frame:
        return self.frames.bound(params.get("frame_generation"), params.get("layout_hash"), self._current_layout())

    def _current_layout(self) -> str:
        from .frames import layout_hash
        return layout_hash(self.p.displays())

    def _capture(self, max_long_edge: int = 1280) -> Frame:
        f = self.p.capture(max_long_edge, self.frames.next_generation())
        self.frames.accept(f)
        return f

    def _perform(self, action: str, params: dict) -> tuple[dict, bytes | None]:
        data: dict[str, Any] = {"ok": True, "action": action}
        if action == "screen.capture":
            f = self._capture(int(params.get("max_long_edge") or 1280))
            return {**data, **f.result()}, f.png
        if action == "input.wait":
            secs = int(params.get("seconds") or 1)
            if not 1 <= secs <= 30:
                raise ValueError("wait must be 1-30 seconds")
            if self.p.stop_event.wait(secs):
                raise FrameError("stopped by the person at the computer")
            f = self._capture()
            return {**data, "waited_seconds": secs, **f.result()}, f.png
        if action == "input.cursor":
            x, y = self.p.cursor()
            return {**data, "virtual_x": x, "virtual_y": y}, None
        if action == "url.open":
            if not self.p.open_url(str(params["url"])):
                return {"ok": False, "error": "the default browser could not be opened"}, None
            time.sleep(1.5)
            f = self._capture()
            return {**data, "url": params["url"], **f.result()}, f.png
        if action == "guide.highlight":
            f = self._frame(params)
            gx, gy = f.to_global(int(params["x"]), int(params["y"]))
            self.p.show_guide(gx, gy, int(params.get("width", 72)) * f.scale_x, int(params.get("height", 44)) * f.scale_y,
                              str(params.get("instruction") or ""))
            return {**data, "shown": True}, None
        if action == "guide.clear":
            self.p.clear_guide()
            return data, None
        if action in MUTATING:
            f = self._frame(params)
            self._input(action, params, f)
            time.sleep(0.4)  # let the UI react before the verification screenshot
            nf = self._capture()
            return {**data, **nf.result()}, nf.png
        raise ValueError(f"unsupported action {action}")

    def _input(self, action: str, p: dict, f: Frame) -> None:
        if action == "input.click":
            x, y = f.to_global(int(p["x"]), int(p["y"]))
            mods = parse_combo(p["modifiers"] + "+x")[0] if p.get("modifiers") else []
            self.p.click(x, y, str(p.get("button") or "left"), int(p.get("count") or 1), mods)
        elif action == "input.drag":
            x, y = f.to_global(int(p["x"]), int(p["y"]))
            tx, ty = f.to_global(int(p["to_x"]), int(p["to_y"]))
            self.p.drag(x, y, tx, ty)
        elif action == "input.move":
            self.p.move(*f.to_global(int(p["x"]), int(p["y"])))
        elif action == "input.mouse":
            if p.get("state") not in ("down", "up"):
                raise ValueError("bad mouse state")
            self.p.mouse(p["state"])
        elif action == "input.type":
            self.p.type_text(str(p["text"]))
        elif action == "input.key":
            mods, key = parse_combo(str(p["combo"]))
            self.p.key(mods, key, max(1, min(50, int(p.get("repeat") or 1))), max(0, min(10, int(p.get("hold_seconds") or 0))))
        elif action == "input.scroll":
            if "x" in p and "y" in p:
                x, y = f.to_global(int(p["x"]), int(p["y"]))
            else:
                x, y = self.p.cursor()
            self.p.scroll(x, y, str(p["direction"]), max(1, min(30, int(p.get("amount") or 3))))

    # ---------- upload ----------
    def _upload(self, cid: str) -> None:
        e = self.journal.get(cid)
        if not e or e.get("uploaded"):
            return
        shot = e.get("screenshot")
        if shot and os.path.exists(shot):
            with open(shot, "rb") as fh:
                r = self.client.request("POST", f"/commands/{cid}/screenshot", raw=fh.read(), content_type="image/png")
            if r.status_code >= 400 and r.status_code != 409:
                log.warning("screenshot upload failed: %s", r.status_code)
                return
        r = self.client.request("POST", f"/commands/{cid}/result", json_body={"status": e["status"], "result": e["result"]})
        if r.status_code < 500:
            self.journal.mark_uploaded(cid)

    def flush_journal(self) -> None:
        for cid, e in list(self.journal.data.items()):
            if not e.get("uploaded"):
                try:
                    self._upload(cid)
                except Exception as ex:  # noqa: BLE001 - retried on next start
                    log.warning("journal flush failed for %s: %s", cid, ex)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
