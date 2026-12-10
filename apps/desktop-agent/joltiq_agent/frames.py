"""Platform-neutral frame bookkeeping shared by every native driver.

A *frame* is one scaled screenshot of the whole virtual desktop. Mutating input from the server is bound to the
`frame_generation` and `layout_hash` of the last frame the device sent, so a click aimed at an old picture (or at a
display arrangement that has since changed) is refused instead of landing somewhere unexpected.
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Display:
    id: int
    left: float  # global coordinates in points (macOS) / pixels (Windows)
    top: float
    width: float
    height: float
    scale: float = 1.0  # backing scale factor (2.0 on Retina)
    primary: bool = False


@dataclass(frozen=True)
class Frame:
    png: bytes
    width: int  # scaled image size sent to the server/model
    height: int
    left: float  # virtual desktop bounds in global coordinates
    top: float
    virtual_width: float
    virtual_height: float
    displays: tuple[Display, ...]
    layout_hash: str
    generation: int

    @property
    def scale_x(self) -> float:
        return self.virtual_width / self.width

    @property
    def scale_y(self) -> float:
        return self.virtual_height / self.height

    def to_global(self, x: int, y: int) -> tuple[float, float]:
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise FrameError("point is outside the captured frame")
        return self.left + (x + 0.5) * self.scale_x, self.top + (y + 0.5) * self.scale_y

    def result(self) -> dict:
        return {
            "width": self.width, "height": self.height,
            "virtual_bounds": {"left": self.left, "top": self.top, "width": self.virtual_width, "height": self.virtual_height},
            "scale_x": self.scale_x, "scale_y": self.scale_y,
            "layout_hash": self.layout_hash, "frame_generation": self.generation,
            "displays": [{"id": d.id, "left": d.left, "top": d.top, "width": d.width, "height": d.height,
                          "scale": d.scale, "primary": d.primary} for d in self.displays],
        }


class FrameError(Exception):
    pass


def layout_hash(displays: tuple[Display, ...] | list[Display]) -> str:
    canon = sorted(
        ([d.id, round(d.left, 2), round(d.top, 2), round(d.width, 2), round(d.height, 2), round(d.scale, 3), d.primary]
         for d in displays))
    return hashlib.sha256(json.dumps(canon, separators=(",", ":")).encode()).hexdigest()


def virtual_bounds(displays: tuple[Display, ...] | list[Display]) -> tuple[float, float, float, float]:
    left = min(d.left for d in displays)
    top = min(d.top for d in displays)
    right = max(d.left + d.width for d in displays)
    bottom = max(d.top + d.height for d in displays)
    return left, top, right - left, bottom - top


def scaled_size(w: float, h: float, max_long_edge: int) -> tuple[int, int]:
    s = min(1.0, max_long_edge / max(w, h))
    return max(1, round(w * s)), max(1, round(h * s))


class FrameTracker:
    """Holds the latest frame and checks the binding on every mutating command."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gen = 0
        self.latest: Frame | None = None

    def next_generation(self) -> int:
        with self._lock:
            self._gen += 1
            return self._gen

    def accept(self, frame: Frame) -> None:
        with self._lock:
            self.latest = frame

    def bound(self, generation: object, lhash: object, current_layout_hash: str) -> Frame:
        f = self.latest
        if f is None:
            raise FrameError("no screenshot has been taken yet")
        if generation != f.generation or lhash != f.layout_hash:
            raise FrameError("the command refers to an older screenshot; take a new one first")
        if current_layout_hash != f.layout_hash:
            raise FrameError("the display arrangement changed since the last screenshot")
        return f
