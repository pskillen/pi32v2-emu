"""A small non-radio session with a monochrome display and two image buttons."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pi32v2_emu.viewer import Advance, Frame, Key, Rect, Skin
from pi32v2_emu.viewer_gtk import show


def panel():
    # Original pixel artwork. The chevrons sit below and beside the display.
    pixels = bytearray()
    for y in range(100):
        for x in range(240):
            colour = b"\x2c\x36\x44"
            if 16 <= x < 128 and 12 <= y < 68:
                colour = b"\x10\x18\x20"
            for cx, cy, direction in ((54, 83, -1), (192, 50, 1)):
                dx, dy = (x-cx)*direction, abs(y-cy)
                if abs(dx) < 30 and dy < 12:
                    colour = b"\x53\x67\x79" if direction < 0 else b"\xdd\x71\x40"
                    if dy <= 6 and 0 <= dx + dy <= 4:
                        colour = b"\xff\xff\xff"
            pixels.extend(colour)
    return Skin(Frame(240, 100, bytes(pixels)), Rect(.1, .2, .5, .6),
                (("left", Rect(.1, .71, .35, .95)), ("right", Rect(.675, .38, .925, .62))))


class Slider:
    name = "Slider · Move the bar"
    keys = ((Key("left", "Left", "Left"), Key("right", "Right", "Right")),)
    rate, quantum = 60, 2

    def __init__(self):
        self.skin = panel()
        self.reset()

    def reset(self):
        self.position = 46
        self.held = set()

    def set_key(self, key, down):
        (self.held.add if down else self.held.discard)(key)

    def advance(self, max_steps, max_counts):
        n = min(max_steps, max_counts)
        delta = ("right" in self.held) - ("left" in self.held)
        self.position = min(92, max(0, self.position + n*delta))
        return Advance(n, n, "budget")

    def frame(self):
        bits = bytes(self.position) + bytes([1])*4 + bytes(92 - self.position)
        row = b"".join(b"\x22\x3c\x32" if bit else b"\xb4\xd7\xaf" for bit in bits)
        return Frame(96, 40, row*40)


if __name__ == "__main__":
    show(Slider())
