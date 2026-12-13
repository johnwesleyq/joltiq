"""Native macOS driver: screen capture, mouse/keyboard input, consent dialogs, menu-bar indicator with STOP, Guide overlay.

Requires (macOS only):  pip install "joltiq-desktop-agent[mac]"
Permissions the person grants once in System Settings > Privacy & Security:
  * Screen Recording  (to see the screen)
  * Accessibility     (to click/type in Fix mode, and for the global STOP hotkey)

Coordinates: Quartz global display space, in points, origin at the top-left of the main display.
"""
from __future__ import annotations

import io
import os
import subprocess
import tempfile
import threading
import time

import Quartz  # type: ignore[import-not-found]
from AppKit import (  # type: ignore[import-not-found]
    NSApplication,
    NSBackingStoreBuffered,
    NSColor,
    NSEvent,
    NSFont,
    NSMakeRect,
    NSScreen,
    NSTextField,
    NSView,
    NSWindow,
)
from PIL import Image
from PyObjCTools import AppHelper  # type: ignore[import-not-found]

from .frames import Display, Frame, layout_hash, scaled_size, virtual_bounds

STOP_HOTKEY = "ctrl+option+cmd+S"

# US-layout virtual key codes (Carbon kVK_*). Typing text uses Unicode events instead, so layout only matters for combos.
KEYCODES = {
    **{c: k for c, k in zip("asdfhgzxcv", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9])},
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
    "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37,
    "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50,
    "return": 36, "enter": 36, "kp_enter": 76, "tab": 48, "space": 49, "backspace": 51, "delete": 51, "forwarddelete": 117,
    "escape": 53, "esc": 53, "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119,
    "pageup": 116, "page_up": 116, "pagedown": 121, "page_down": 121, "capslock": 57,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109,
    "f11": 103, "f12": 111,
    "cmd": 55, "shift": 56, "alt": 58, "ctrl": 59, "fn": 63,
}
ALIASES = {"arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down", "del": "forwarddelete",
           "plus": "=", "minus": "-", "minus_sign": "-", "space_bar": "space", "back_space": "backspace"}
FLAGS = {"cmd": Quartz.kCGEventFlagMaskCommand, "shift": Quartz.kCGEventFlagMaskShift,
         "alt": Quartz.kCGEventFlagMaskAlternate, "ctrl": Quartz.kCGEventFlagMaskControl,
         "fn": Quartz.kCGEventFlagMaskSecondaryFn}
BUTTONS = {
    "left": (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft),
    "right": (Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight),
    "middle": (Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGMouseButtonCenter),
}


def _keycode(key: str) -> int:
    k = ALIASES.get(key, key)
    if k not in KEYCODES:
        raise ValueError(f"unsupported key {key}")
    return KEYCODES[k]


def _post(ev) -> None:
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def permissions() -> dict[str, bool]:
    from ApplicationServices import AXIsProcessTrusted  # type: ignore[import-not-found]
    return {"screen_recording": bool(Quartz.CGPreflightScreenCaptureAccess()), "accessibility": bool(AXIsProcessTrusted())}


def request_permissions() -> dict[str, bool]:
    from ApplicationServices import (  # type: ignore
        AXIsProcessTrustedWithOptions,
        kAXTrustedCheckOptionPrompt,
    )
    Quartz.CGRequestScreenCaptureAccess()
    AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})
    return permissions()


def _osa_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


class MacPlatform:
    name = "macos"

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._indicator_text: str | None = None
        self._status_item = None
        self._guide_win = None
        self._button_down = False

    # ---------- displays + capture ----------
    def displays(self) -> list[Display]:
        err, ids, n = Quartz.CGGetActiveDisplayList(16, None, None)
        if err:
            raise RuntimeError(f"CGGetActiveDisplayList failed: {err}")
        main = Quartz.CGMainDisplayID()
        out = []
        for did in ids[:n]:
            b = Quartz.CGDisplayBounds(did)
            mode = Quartz.CGDisplayCopyDisplayMode(did)
            px = Quartz.CGDisplayModeGetPixelWidth(mode) if mode else b.size.width
            out.append(Display(int(did), float(b.origin.x), float(b.origin.y), float(b.size.width), float(b.size.height),
                               float(px) / float(b.size.width or 1), did == main))
        return sorted(out, key=lambda d: (not d.primary, d.left, d.top))

    def capture(self, max_long_edge: int, generation: int) -> Frame:
        if not Quartz.CGPreflightScreenCaptureAccess():
            raise PermissionError("Screen Recording permission is off for JoltIQ (System Settings > Privacy & Security)")
        displays = self.displays()
        vl, vt, vw, vh = virtual_bounds(displays)
        w, h = scaled_size(vw, vh, max_long_edge)
        s = w / vw
        canvas = Image.new("RGB", (w, h), (0, 0, 0))
        with tempfile.TemporaryDirectory(prefix="joltiq-") as tmp:
            for i, d in enumerate(displays, start=1):
                path = os.path.join(tmp, f"{i}.png")
                # -x: no sound, -D: display number (1 = main, then the rest in system order). The CLI keeps working
                # across macOS releases where CGWindowListCreateImage is deprecated.
                subprocess.run(["/usr/sbin/screencapture", "-x", "-D", str(i), "-t", "png", path], check=True, timeout=15)
                with Image.open(path) as img:
                    part = img.convert("RGB").resize((max(1, round(d.width * s)), max(1, round(d.height * s))), Image.LANCZOS)
                canvas.paste(part, (round((d.left - vl) * s), round((d.top - vt) * s)))
        buf = io.BytesIO()
        canvas.save(buf, "PNG", optimize=True)
        return Frame(buf.getvalue(), w, h, vl, vt, vw, vh, tuple(displays), layout_hash(displays), generation)

    # ---------- input ----------
    def _flags(self, mods: list[str]) -> int:
        f = 0
        for m in mods:
            f |= FLAGS[m]
        return f

    def move(self, x: float, y: float) -> None:
        etype = Quartz.kCGEventLeftMouseDragged if self._button_down else Quartz.kCGEventMouseMoved
        _post(Quartz.CGEventCreateMouseEvent(None, etype, (x, y), Quartz.kCGMouseButtonLeft))

    def click(self, x: float, y: float, button: str, count: int, modifiers: list[str]) -> None:
        down_t, up_t, btn = BUTTONS[button]
        flags = self._flags(modifiers)
        self.move(x, y)
        time.sleep(0.05)
        for n in range(1, max(1, min(3, count)) + 1):
            for t in (down_t, up_t):
                ev = Quartz.CGEventCreateMouseEvent(None, t, (x, y), btn)
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, n)
                if flags:
                    Quartz.CGEventSetFlags(ev, flags)
                _post(ev)
                time.sleep(0.02)
            time.sleep(0.06)

    def mouse(self, state: str) -> None:
        loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        t = Quartz.kCGEventLeftMouseDown if state == "down" else Quartz.kCGEventLeftMouseUp
        _post(Quartz.CGEventCreateMouseEvent(None, t, loc, Quartz.kCGMouseButtonLeft))
        self._button_down = state == "down"

    def drag(self, x: float, y: float, to_x: float, to_y: float) -> None:
        self.move(x, y)
        self.mouse("down")
        steps = 20
        for i in range(1, steps + 1):
            self.move(x + (to_x - x) * i / steps, y + (to_y - y) * i / steps)
            time.sleep(0.015)
        self.mouse("up")

    def type_text(self, text: str) -> None:
        for i in range(0, len(text), 16):  # Unicode events carry at most ~20 UTF-16 units
            chunk = text[i:i + 16]
            for down in (True, False):
                ev = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
                Quartz.CGEventKeyboardSetUnicodeString(ev, len(chunk.encode("utf-16-le")) // 2, chunk)
                _post(ev)
            time.sleep(0.02)

    def key(self, modifiers: list[str], key: str, repeat: int, hold_seconds: float) -> None:
        code, flags = _keycode(key), self._flags(modifiers)
        for _ in range(repeat):
            down = Quartz.CGEventCreateKeyboardEvent(None, code, True)
            up = Quartz.CGEventCreateKeyboardEvent(None, code, False)
            if flags:
                Quartz.CGEventSetFlags(down, flags)
                Quartz.CGEventSetFlags(up, flags)
            _post(down)
            if hold_seconds:
                self.stop_event.wait(hold_seconds)
            _post(up)
            time.sleep(0.03)

    def scroll(self, x: float, y: float, direction: str, amount: int) -> None:
        self.move(x, y)
        dy = {"up": amount, "down": -amount}.get(direction, 0)
        dx = {"left": amount, "right": -amount}.get(direction, 0)
        _post(Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 2, dy, dx))

    def cursor(self) -> tuple[float, float]:
        loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
        return float(loc.x), float(loc.y)

    def open_url(self, url: str) -> bool:
        return subprocess.run(["/usr/bin/open", url], timeout=15, check=False).returncode == 0

    # ---------- UI ----------
    def ask(self, title: str, text: str, ok: str = "Allow", cancel: str = "Decline") -> bool:
        """Native modal dialog via osascript: safe from any thread, always in front, defaults to the safe answer."""
        script = (f"display dialog {_osa_quote(text)} with title {_osa_quote(title)} "
                  f"buttons {{{_osa_quote(cancel)}, {_osa_quote(ok)}}} default button {_osa_quote(cancel)} "
                  f"cancel button {_osa_quote(cancel)} with icon caution giving up after 120")
        r = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, check=False)
        return r.returncode == 0 and f"button returned:{ok}" in r.stdout and "gave up:true" not in r.stdout

    def show_indicator(self, text: str) -> None:
        self._indicator_text = text
        if self._status_item is not None:
            AppHelper.callAfter(self._status_item.set_controlling, text)

    def hide_indicator(self) -> None:
        self._indicator_text = None
        if self._status_item is not None:
            AppHelper.callAfter(self._status_item.set_idle)

    def show_guide(self, x: float, y: float, w: float, h: float, instruction: str) -> None:
        AppHelper.callAfter(self._show_guide_main, x, y, w, h, instruction)

    def clear_guide(self) -> None:
        AppHelper.callAfter(self._clear_guide_main)

    def _show_guide_main(self, x: float, y: float, w: float, h: float, instruction: str) -> None:
        self._clear_guide_main()
        main_h = NSScreen.screens()[0].frame().size.height
        pad, label_h = 6, 44
        rect = NSMakeRect(x - w / 2 - pad, main_h - (y + h / 2 + pad) - label_h, w + 2 * pad, h + 2 * pad + label_h)
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(rect, 0, NSBackingStoreBuffered, False)
        win.setOpaque_(False)
        win.setBackgroundColor_(NSColor.clearColor())
        win.setIgnoresMouseEvents_(True)  # click-through: Guide has no input authority
        win.setLevel_(Quartz.kCGStatusWindowLevel)
        win.setCollectionBehavior_(1 << 0 | 1 << 4)  # all spaces, stationary
        content = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, rect.size.width, rect.size.height))
        content.setWantsLayer_(True)
        box = NSView.alloc().initWithFrame_(NSMakeRect(0, label_h, rect.size.width, h + 2 * pad))
        box.setWantsLayer_(True)
        box.layer().setBorderWidth_(4)
        box.layer().setCornerRadius_(8)
        box.layer().setBorderColor_(NSColor.systemOrangeColor().CGColor())
        label = NSTextField.labelWithString_(instruction[:140])
        label.setFrame_(NSMakeRect(0, 0, max(rect.size.width, 320), label_h - 4))
        label.setFont_(NSFont.boldSystemFontOfSize_(13))
        label.setDrawsBackground_(True)
        label.setBackgroundColor_(NSColor.systemOrangeColor())
        label.setTextColor_(NSColor.whiteColor())
        content.addSubview_(box)
        content.addSubview_(label)
        win.setContentView_(content)
        win.orderFrontRegardless()
        self._guide_win = win

    def _clear_guide_main(self) -> None:
        if self._guide_win is not None:
            self._guide_win.orderOut_(None)
            self._guide_win = None

    # ---------- app ----------
    def run_app(self, worker) -> None:
        """Run the menu-bar app on the main thread and the companion loop on a background thread."""
        import rumps  # type: ignore[import-not-found]

        platform = self

        class StatusApp(rumps.App):
            def __init__(self):
                super().__init__("JoltIQ", title="JoltIQ", quit_button=None)
                self.state_item = rumps.MenuItem("Idle — nothing is being controlled")
                self.menu = [self.state_item, None, rumps.MenuItem(f"Stop JoltIQ now  ({STOP_HOTKEY})", callback=self.stop),
                             None, rumps.MenuItem("Quit JoltIQ", callback=self.quit)]

            def set_controlling(self, text):
                self.title = "● JoltIQ"
                self.state_item.title = text

            def set_idle(self):
                self.title = "JoltIQ"
                self.state_item.title = "Idle — nothing is being controlled"

            def stop(self, _=None):
                platform.stop_event.set()
                self.set_idle()
                rumps.notification("JoltIQ stopped", "", "JoltIQ will not control this computer until you allow it again.")

            def quit(self, _=None):
                platform.stop_event.set()
                time.sleep(2)  # give the worker a poll to tell the server
                rumps.quit_application()

        app = StatusApp()
        self._status_item = app

        def hotkey(event):
            want = (Quartz.kCGEventFlagMaskControl | Quartz.kCGEventFlagMaskAlternate | Quartz.kCGEventFlagMaskCommand)
            if (event.modifierFlags() & want) == want and (event.charactersIgnoringModifiers() or "").lower() == "s":
                AppHelper.callAfter(app.stop)

        NSApplication.sharedApplication()
        NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(1 << 10, hotkey)  # NSEventMaskKeyDown
        if self._indicator_text:
            app.set_controlling(self._indicator_text)
        threading.Thread(target=worker, name="joltiq-companion", daemon=True).start()
        app.run()
