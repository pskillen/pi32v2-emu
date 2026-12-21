"""Exercise the same controls and display contracts without importing a GUI."""
from pathlib import Path
import runpy
import sys
import unittest

from pi32v2_emu.viewer import Advance, Controller, Frame, Key, Rect, Skin


class Counter:
    name = "Counter"
    rate, quantum = 1024, 16
    keys = ((Key("next", "Next", "n"), Key("back", "Back")),)
    image = Frame(240, 100, b"\x36\x42\x54" * 24000)
    lcd = Rect(.1, .1, .5, .5)
    buttons = (("back", Rect(.1, .6, .35, .9)), ("next", Rect(.7, .2, .9, .8)))
    skin = Skin(image, lcd, buttons)

    def __init__(self):
        self.reset()

    def reset(self):
        self.calls = []
        self.levels = []
        self.result = None

    def frame(self):
        return Frame(96, 40, b"\xff\xff\xff" + bytes(3*3839))

    def set_key(self, key, down):
        self.levels.append((key, down))

    def advance(self, steps, counts):
        self.calls.append((steps, counts))
        n = min(steps, counts)
        return self.result or Advance(n, n, "time")


class Viewer(unittest.TestCase):
    def setUp(self):
        self.session = Counter()
        self.c = Controller(self.session)

    def test_slider(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "panel.py"
        session = runpy.run_path(str(example))["Slider"]()
        c = Controller(session)
        start = c.frame()
        self.assertEqual((start.width, start.height), (96, 40))
        c.resume(0)
        c.down(7, session.skin.hit(480, 400, 384, 200))
        c.tick(.04)
        self.assertEqual(session.position, 48)
        self.assertNotEqual(start, c.frame())
        c.up(7)
        c.down(7, session.skin.hit(480, 400, 108, 266))
        c.tick(.08)
        self.assertEqual(start, c.frame())
        c.reset()
        self.assertFalse(session.held)
        self.assertNotIn("gi", sys.modules)

    def test_frame(self):
        self.assertNotIn("gi", sys.modules)
        for args in [(1, 1, bytes(4)), (0, 1, b""), (True, 1, bytes(3)), (1, 1, bytearray(3)),
                     (1, 1, bytes(3), "BGR"), (8193, 1, bytes(8193*3))]:
            with self.assertRaises(ValueError):
                Frame(*args)
        self.session.frame = lambda: Frame(1, 1, bytes(3))
        with self.assertRaises(ValueError):
            self.c.frame()

    def test_geometry(self):
        skin = self.session.skin
        self.assertEqual(skin.fit(480, 400), (0, 100, 480, 200))
        self.assertEqual(skin.lcd.within(skin.fit(480, 400)), (48, 120, 192, 80))
        self.assertEqual(skin.hit(480, 400, 48, 220), "back")
        self.assertIsNone(skin.hit(480, 400, 168, 220))
        self.assertIsNone(skin.hit(480, 400, 360, 50))
        self.assertEqual(skin.hit(440, 100, 300, 50), "next")
        self.assertIsNone(skin.hit(440, 100, 168, 50))
        self.assertIsNone(skin.hit(440, 100, 250, 50))

    def test_bad_skin(self):
        for r in ((0, 0, 0, .5), (-1, 0, .3, .8), (0, 0, float("nan"), 1), (0, 0, 1, 1.1)):
            with self.assertRaises(ValueError):
                Rect(*r)
        s = self.session
        for buttons in (s.buttons * 2, (("bad", s.buttons[0][1]),), (("back", s.lcd),),
                        (("back", s.buttons[0][1]), ("next", s.buttons[0][1]))):
            s.skin = Skin(s.image, s.lcd, buttons)
            with self.assertRaises(ValueError):
                Controller(s)
        s.skin = Skin(s.image, Rect(0, 0, 1, .5), ())
        with self.assertRaises(ValueError):
            Controller(s)

    def test_description(self):
        for field, value in (("rate", 0), ("quantum", False), ("quantum", -1),
                             ("keys", Counter.keys*2),
                             ("keys", ((Key("a", "A", "b"), Key("b", "B", "B")),))):
            s = Counter()
            s.skin = None
            setattr(s, field, value)
            with self.assertRaises(ValueError):
                Controller(s)

    def test_sources(self):
        c = self.c
        with self.assertRaises(ValueError):
            c.down(0, "oops")
        for source in (5, 5, "pointer"):
            c.down(source, c.shortcuts["n"])
        c.up("pointer")
        c.down(6, "back")
        self.assertEqual(c.held, {"next", "back"})
        c.release()
        c.up(5)
        self.assertEqual(self.session.levels, [("next", True), ("back", True),
                                               ("next", False), ("back", False)])
        c.down(6, "back")
        c.reset()
        self.assertFalse(c.held)

    def test_shortcuts_and_rearming(self):
        from pi32v2_emu.viewer_gtk import Keyboard
        self.session.keys = ((Key("next", "Next", "space"), Key("back", "Back", "Return")),)
        c = Controller(self.session)
        keyboard = Keyboard(c)
        self.assertFalse(keyboard.press(8, "Tab", None))
        for name, target in (("space", "next"), ("Return", "back")):
            self.assertTrue(keyboard.press(1, name, None))
            self.assertEqual(c.held, {target})
            c.release()  # window loses focus
            self.assertTrue(keyboard.press(1, name, "back"))
            self.assertFalse(c.held)
            keyboard.release(1)
            self.assertTrue(keyboard.press(1, name, None))
            self.assertEqual(c.held, {target})
            c.reset()
            self.assertTrue(keyboard.press(1, name, None))
            self.assertFalse(c.held)
            keyboard.release(1)
            self.assertTrue(keyboard.press(1, name, "next"))
            self.assertEqual(c.held, {"next"})
            keyboard.release(1)

    def test_release_after_adapter_failure(self):
        c = self.c
        c.resume(0)
        c.down(1, "next")
        c.down(2, "back")

        def fail(key, down):
            self.session.levels.append((key, down))
            raise RuntimeError(key)

        self.session.set_key = fail
        self.session.result = Advance(0, 0, "fault")
        with self.assertRaisesRegex(RuntimeError, "next") as caught:
            c.tick(1)
        self.assertIn("back", caught.exception.__notes__[0])
        self.assertEqual(c.reason, "fault")
        self.assertFalse(c.running or c.held)
        c.release()
        self.assertEqual(self.session.levels, [("next", True), ("back", True),
                                               ("next", False), ("back", False)])

    def test_pacing(self):
        c = self.c
        c.resume(1)
        c.tick(1)
        c.tick(1 + 1/128)
        c.tick(200)
        c.tick(200)
        c.pause()
        c.tick(300)
        c.step()
        self.assertFalse(c.running)
        c.resume(500)
        c.tick(500 + 1/256)
        self.assertEqual(self.session.calls, [(16, 8), (16, 16), (1, 16), (16, 4)])
        self.assertEqual((c.steps, c.counts), (29, 29))
        with self.assertRaises(ValueError):
            c.step()

    def test_stops(self):
        c = self.c
        for reason in ("idle", "fault", "stop", "limit", "break", "time"):
            c.reset()
            c.resume(0)
            c.down(1, "next")
            self.session.result = Advance(0, 0, reason)
            c.tick(1)
            c.tick(2)
            self.assertFalse(c.running or c.held)
            self.assertEqual(self.session.calls, [(16, 16)])
            self.assertEqual(c.reason, "no progress" if reason == "time" else reason)
            with self.assertRaises(ValueError):
                c.resume(3)
        c.reset()
        self.session.result = Advance(0, 4, "time")
        c.step()
        self.assertFalse(c.reason)
        for bad in (Advance(2, 1, "budget"), Advance(1, 17, "time"), Advance(-1, 0, "stop")):
            self.session.result = bad
            with self.assertRaises(ValueError):
                c.step()


class MiniGuest(unittest.TestCase):
    def setUp(self):
        from pi32v2_emu.viewer_mini import MiniSession
        self.s = MiniSession()
        self.c = Controller(self.s)
        self.m = self.s.board

    def test_pixels(self):
        self.c.resume(0)
        for i, key in enumerate((None, "UP", "UP", None, "DOWN", None), 1):
            if key:
                self.c.down("keyboard", key)
            else:
                self.c.up("keyboard")
            self.c.tick(0)
            self.assertEqual(self.m.now, self.s.quantum*i)
            self.assertEqual(self.m.core.pc, 0x400000)
            self.assertEqual(self.m.spi1.bytes, 8203*i)
            self.assertEqual(self.m.lcd.pixels, 4096*i)
            self.assertEqual(self.m.keypad.pressed, {key} if key else set())
            colour = 2016 if key == "UP" else 31
            row = [0]*32 + [colour]*64 + [0]*32
            self.assertEqual(self.m.lcd.frame, [0]*4096 + row*64 + [0]*4096)
            pixel = b"\x00\xff\x00" if key == "UP" else b"\x00\x00\xff"
            line = bytes(96) + pixel*64 + bytes(96)
            self.assertEqual(self.c.frame().pixels, bytes(12288) + line*64 + bytes(12288))
        self.assertFalse(self.m.int_flash.writes or self.m.ext_flash.writes or self.m.rf.writes)

    def test_step_and_replay(self):
        snapshots = []
        for _ in range(2):
            self.c.down(1, "UP")
            self.c.step()
            self.assertEqual(self.m.now, 1)
            self.assertEqual(self.s.advance(10, 3), Advance(3, 3, "time"))
            self.s.advance(self.s.quantum - 4, self.s.quantum)
            snapshots.append((self.m.lcd.png(), self.m.now, self.m.core.pc))
            self.s.advance(40, 40)
            self.assertTrue(self.m.lcd.selected)
            self.c.reset()
            self.assertFalse(self.m.lcd.selected or self.m.keypad.pressed or self.m.now)
            self.assertFalse(any(self.c.frame().pixels))
        self.assertEqual(*snapshots)
