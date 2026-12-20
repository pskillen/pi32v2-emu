import unittest

from pi32v2_emu import CallError, Program, parse_symbols
from pi32v2_emu.encoding import enc

BASE, RAM, TRAP = 0x1000, 0x2000, 0x4000
RETURN = enc("rts")
STORE = enc("st.w", d=0, b=2, n=0)
SUM = enc("add.rrr", d=0, a=0, b=1) + STORE + RETURN
LOOP = enc("goto.s", n=0x7ff)


def program(image=SUM, **options):
    layout = dict(base=BASE, entry=BASE, ram=[(RAM, 4), (0x3000, 256)],
                  stack=(0x3080, 128), sentinel=TRAP, symbols={"sum": BASE})
    return Program(image, **(layout | options))


class Routine(unittest.TestCase):
    def test_invalid_layout(self):
        for options in [
            dict(image=b""), dict(image=b"abc"), dict(base=1), dict(base=0xfffffffe),
            dict(entry=BASE + 1), dict(entry=BASE + len(SUM)), dict(entry=-2),
            dict(ram=[(BASE, 0x3000)]), dict(ram=[(0x3000, 256), (0x30fe, 8)]),
            dict(ram=[(0xfffffffe, 4)]), dict(stack=(BASE, 4)), dict(stack=(RAM, 8)),
            dict(stack=(0x3002, 8)), dict(stack=(0x3000, 6)), dict(stack=(RAM, 0)),
            dict(stack=(0xfffffffc, 4), ram=[(0xfffffffc, 4)]),
            dict(sentinel=BASE), dict(sentinel=RAM), dict(sentinel=3),
            dict(sentinel=0x08000000), dict(sentinel=-2), dict(symbols={"": BASE}),
            dict(symbols={"bad": RAM}), dict(symbols={"bad": BASE + 1}),
        ]:
            with self.subTest(options=options), self.assertRaises(ValueError):
                program(**options)

    def test_symbol_text(self):
        text = "# routines\n\nsum 0x1000 # absolute\n"
        self.assertEqual(parse_symbols(text), {"sum": BASE})
        for bad in ["sum 0x1000", "2nd 0x1000", "name 1000", "name 0x12z",
                    "x 0x100000000", "x 0x1001", "x 0x1000 extra", "x"]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_symbols(text + bad)

    def test_validation_leaves_state_intact(self):
        p = program()
        start = p.core.snapshot()
        for target, args, budget in [(RAM, (), 1), (BASE + 1, (), 1), (BASE, (1,) * 5, 2),
                                     (BASE, (3.5,), 3), (BASE, (), 0), (BASE, (), 2**64)]:
            with self.assertRaises(ValueError):
                p.call(target, *args, budget=budget)
        with self.assertRaisesRegex(CallError, "missing: unknown symbol"):
            p.call("missing")
        self.assertEqual(p.core.snapshot(), start)
        self.assertFalse(p.core.breakpoints)

    def test_replay(self):
        p = program()
        c = p.core
        start = c.snapshot()
        for target, a, b, expected in [("sum", 5, 7, 12), (BASE, -1, 2, 1),
                                       (None, 2**32, -1, 0xffffffff), ("sum", 0, 0, 0)]:
            states = []
            for _ in range(2):
                c.restore(start)
                self.assertEqual(c.peek(RAM, 4), bytes(4))
                self.assertEqual(p.call(target, a, b, RAM, 42, budget=3), expected)
                self.assertEqual(c.peek(RAM, 4), expected.to_bytes(4, "little"))
                self.assertEqual((c.pc, c.steps, c.r[0], c.r[3]), (TRAP, 3, expected, 42))
                states.append(c.snapshot())
            self.assertEqual(*states)

    def test_stack_and_entry(self):
        code = LOOP + enc("push.rets_rl", l=4) + enc("li.u8", r=4, n=0) + enc("pop.pc_rl", l=4)
        p = program(code, entry=BASE + 2, sentinel=0x07fffffe)
        c = p.core
        c.set_reg("r4", 99)
        p.call()
        self.assertEqual((c.pc, c.get_reg("sp"), c.r[4]), (0x07fffffe, 0x3100, 99))
        self.assertEqual(c.peek(0x30fc, 4), bytes.fromhex("fe ff ff 07"))

    def failure(self, p, reason, pc, steps, *args, budget=4):
        before = p.core.breakpoints
        with self.assertRaises(CallError) as caught:
            p.call("sum", *args, budget=budget)
        e = caught.exception
        self.assertEqual((e.target, e.reason, e.pc, e.steps), ("sum", reason, pc, steps))
        self.assertEqual(p.core.breakpoints, before)
        return str(e)

    def test_breakpoint_ownership(self):
        for existing in (False, True):
            p = program()
            c = p.core
            c.add_breakpoint(RAM)
            if existing:
                c.add_breakpoint(TRAP)
            before = c.breakpoints
            self.assertEqual(p.call("sum", 2, 3, RAM), 5)
            self.assertEqual(c.breakpoints, before)
            for dest in (0xdead, BASE):
                self.failure(p, "fault", BASE + 2, 1, 2, 3, dest)
            self.failure(p, "timeout", BASE + 2, 1, budget=1)
            c.add_breakpoint(BASE + 2)
            self.failure(p, "breakpoint", BASE + 2, 1)
            c.add_breakpoint(BASE)
            self.failure(p, "breakpoint", BASE, 0)

    def test_loop_limit_and_stop(self):
        p = program(LOOP)
        self.failure(p, "timeout", BASE, 4)
        p.core.set_limit(6)
        self.failure(p, "step limit", BASE, 2)
        self.failure(p, "step limit", BASE, 0)
        p.core.set_limit(0)
        p.core.request_stop()
        self.failure(p, "stopped", BASE, 0)
        self.failure(p, "timeout", BASE, 4)

    def test_trap_status(self):
        p = program(enc("idle"), sentinel=BASE + 2)
        self.failure(p, "idle", BASE + 2, 1, budget=1)
        p = program(enc("sat16.s.rr", r=0, s=1))
        self.assertIn("sat16.s.rr", self.failure(p, "fault", BASE, 0))
        p = program(enc("goto.s", n=1), sentinel=BASE + 4)
        self.assertEqual(p.call(None, 17), 17)
