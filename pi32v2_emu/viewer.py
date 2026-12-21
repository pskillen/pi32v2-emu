"""Board-neutral display, controls and single-threaded execution for local viewers."""
from dataclasses import dataclass
from math import isfinite
from typing import Protocol


def _positive(value):
    return type(value) is int and value > 0


@dataclass(frozen=True)
class Frame:
    width: int
    height: int
    pixels: bytes
    format: str = "RGB888"  # packed rows, top left first

    def __post_init__(self):
        if (not _positive(self.width) or not _positive(self.height)
                or max(self.width, self.height) > 8192 or self.format != "RGB888"
                or type(self.pixels) is not bytes or len(self.pixels) != 3 * self.width * self.height):
            raise ValueError("expected packed RGB888, 1..8192 pixels per side")


@dataclass(frozen=True)
class Key:
    id: str
    label: str
    shortcut: str = ""  # GTK key name


@dataclass(frozen=True)
class Rect:
    """Left, top, right and bottom edges, relative to the full artwork."""
    left: float
    top: float
    right: float
    bottom: float

    def __post_init__(self):
        if (not all(type(v) in (int, float) and 0 <= v <= 1 for v in
                    (self.left, self.top, self.right, self.bottom))
                or self.left >= self.right or self.top >= self.bottom):
            raise ValueError("invalid normalized bounds")

    def overlaps(self, other):
        return (self.left < other.right and other.left < self.right
                and self.top < other.bottom and other.top < self.bottom)

    def within(self, box):
        x, y, w, h = box
        return x + self.left*w, y + self.top*h, (self.right-self.left)*w, (self.bottom-self.top)*h


@dataclass(frozen=True)
class Skin:
    image: Frame
    lcd: Rect
    buttons: tuple[tuple[str, Rect], ...]

    def validate(self, ids, frame):
        w, h = self.image.width, self.image.height
        _, _, lw, lh = self.lcd.within((0, 0, w, h))
        if min(lw, lh) < 1 or abs(lw*frame.height - lh*frame.width) > max(frame.width, frame.height):
            raise ValueError("LCD aperture does not fit the frame")
        unused = set(ids)
        used = [self.lcd]
        for key, region in self.buttons:
            if key not in unused or any(region.overlaps(r) for r in used):
                raise ValueError("unknown, repeated or overlapping button")
            unused.remove(key)
            used.append(region)

    def fit(self, width, height):
        w, h = self.image.width, self.image.height
        scale = min(width/w, height/h)
        return (width-w*scale)/2, (height-h*scale)/2, w*scale, h*scale

    def hit(self, width, height, x, y):
        box = self.fit(width, height)
        for key, region in self.buttons:
            left, top, w, h = region.within(box)
            if left <= x < left+w and top <= y < top+h:
                return key
        return None


@dataclass(frozen=True)
class Advance:
    steps: int
    counts: int  # elapsed, including idle skips
    reason: str  # budget/time yield, all other reasons stop


class Session(Protocol):
    name: str
    keys: tuple[tuple[Key, ...], ...]
    skin: Skin | None
    rate: int | None  # counts per second, None for unpaced sessions
    quantum: int     # maximum steps and counts per callback

    def frame(self) -> Frame: ...
    def set_key(self, key: str, down: bool) -> None: ...
    def advance(self, max_steps: int, max_counts: int) -> Advance: ...
    def reset(self) -> None: ...


class Controller:
    """Use only on the owning event thread. Host times are monotonic seconds."""
    def __init__(self, session: Session):
        self.session = session
        self.ids = set()
        self.shortcuts = {}
        for row in session.keys:
            for key in row:
                if (not all(type(s) is str and s.strip() for s in (key.id, key.label))
                        or key.id in self.ids or type(key.shortcut) is not str
                        or key.shortcut.casefold() in self.shortcuts):
                    raise ValueError("invalid or duplicate key or shortcut")
                self.ids.add(key.id)
                if key.shortcut:
                    self.shortcuts[key.shortcut.casefold()] = key.id
        if not _positive(session.quantum) or session.rate is not None and not _positive(session.rate):
            raise ValueError("invalid execution limits")
        frame = session.frame()
        self._size = frame.width, frame.height
        if session.skin:
            session.skin.validate(self.ids, frame)
        self._sources = {}
        self.running = False
        self.steps = self.counts = 0
        self.reason = ""

    def frame(self):
        frame = self.session.frame()
        if (frame.width, frame.height) != self._size:
            raise ValueError("display dimensions changed")
        return frame

    @property
    def held(self):
        return set(self._sources.values())

    def down(self, source, key):
        if key not in self.ids:
            raise ValueError("unknown key")
        if source not in self._sources and not self.reason:
            first = key not in self.held
            self._sources[source] = key
            if first:
                self.session.set_key(key, True)

    def up(self, source):
        key = self._sources.pop(source, None)
        if key is not None and key not in self.held:
            self.session.set_key(key, False)

    def release(self):
        first_error = None
        for source in tuple(self._sources):
            try:
                self.up(source)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                else:
                    first_error.add_note(f"Another key release failed: {exc!r}")
        if first_error is not None:
            self.pause()
            self.reason = self.reason or "key release failed"
            raise first_error

    def reset(self):
        self.running = False
        self.release()
        self.session.reset()
        self.steps = self.counts = 0
        self.reason = ""

    def resume(self, now):
        if not isfinite(now) or self.reason:
            raise ValueError("invalid start time or reset required")
        self._start = now
        self._base = self.counts
        self.running = True

    def pause(self):
        self.running = False

    def _advance(self, steps, counts):
        result = self.session.advance(steps, counts)
        if (type(result.steps) is not int or type(result.counts) is not int
                or not 0 <= result.steps <= steps or not 0 <= result.counts <= counts
                or not isinstance(result.reason, str) or not result.reason):
            raise ValueError("invalid advance result")
        self.steps += result.steps
        self.counts += result.counts
        if result.reason not in ("budget", "time"):
            self.reason = result.reason
        elif not result.steps and not result.counts:
            self.reason = "no progress"
        if self.reason:
            self.pause()
            self.release()

    def step(self):
        if self.running or self.reason:
            raise ValueError("step requires a paused session")
        self._advance(1, self.session.quantum)

    def tick(self, now):
        if not self.running:
            return
        q = self.session.quantum
        rate = self.session.rate
        counts = q
        if rate:
            counts = int((now - self._start)*rate) - (self.counts - self._base)
            if counts <= 0:
                return
            if counts > q:
                # Drop excess host lag. Never skip guest work or drain a backlog.
                self._start, self._base = now, self.counts + q
                counts = q
        self._advance(q, counts)
