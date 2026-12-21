import unittest

from pi32v2_emu import CallError, Program, parse_symbols
from pi32v2_emu.debug import first_difference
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


class Trace(unittest.TestCase):
    def test_budget_and_destination_before_mutation(self):
        p = program(LOOP)
        before = p.core.snapshot()
        for rows, limit in [([], 4097), ([], 0), ([1], 1), (True, 1), ((), 1)]:
            with self.assertRaises(ValueError):
                p.call(None, 23, budget=limit, trace=rows)
            self.assertEqual(p.core.snapshot(), before)
            self.assertFalse(p.core.breakpoints)
        rows = []
        with self.assertRaisesRegex(CallError, "timeout"):
            p.call(budget=4096, trace=rows)
        self.assertEqual(len(rows), 4096)

    def test_replay_and_raw_prefix(self):
        p = program()
        c = p.core
        start = c.snapshot()
        self.assertEqual(p.call("sum", 5, 7, RAM, budget=3), 12)
        end = c.snapshot()
        traces = []
        for a in (5, 5, 6):
            c.restore(start)
            rows = []
            self.assertEqual(p.call("sum", a, 7, RAM, budget=3, trace=rows), a + 7)
            self.assertEqual([r[0] for r in rows], [BASE, BASE + 2, BASE + 4])
            if a == 5:
                self.assertEqual(c.snapshot(), end)
            traces.append(rows)
        first, second, changed = traces
        self.assertIsNone(first_difference(first, second))
        self.assertEqual(first_difference(first, changed), (0, BASE, BASE, {"r0": (5, 6)}))
        self.assertEqual(first_difference(first, second[:2]), (2, BASE + 4, None, {}))
        self.assertEqual(first_difference([], second), (0, None, BASE, {}))
        c.restore(start)
        c.set_reg("sp", 0x3100)
        c.set_reg("rets", TRAP)
        for i, value in enumerate((5, 7, RAM)):
            c.set_reg(i, value)
        c.add_breakpoint(TRAP)
        done, raw = c.run_raw_trace(8)
        self.assertEqual(done, 3)
        self.assertEqual(raw[:20 * done], [v for pc, regs, sp, rets, psr in first
                                           for v in (pc, *regs, sp, rets, psr)])

    def test_failures_keep_only_completed_rows(self):
        for image, dest, bp, budget, reason, count in [
            (SUM, BASE, None, 3, "fault", 1),
            (STORE, BASE, None, 1, "fault", 0),
            (SUM, RAM, BASE, 3, "breakpoint", 0),
            (SUM, RAM, BASE + 4, 3, "breakpoint", 2),
            (SUM, RAM, None, 2, "timeout", 2),
        ]:
            for borrowed in (False, True):
                p = program(image)
                c = p.core
                if bp:
                    c.add_breakpoint(bp)
                if borrowed:
                    c.add_breakpoint(TRAP)
                before = c.breakpoints
                start = c.snapshot()
                states = []
                traced = []
                for rows in (None, traced):
                    c.restore(start)
                    with self.assertRaises(CallError) as caught:
                        p.call(None, 5, 7, dest, budget=budget, trace=rows)
                    error = caught.exception
                    self.assertEqual((error.reason, error.steps, error.pc), (reason, count, BASE + 2 * count))
                    self.assertEqual(c.breakpoints, before)
                    states.append((c.snapshot(), c.status, c.error, str(error)))
                self.assertEqual(*states)
                self.assertEqual(len(traced), count)

    def test_named_fields(self):
        left = (BASE, [0] * 16, 1, 2, 3)
        right = (BASE + 2, [0] * 15 + [4], 5, 6, 7)
        diff = first_difference([left], [right])
        self.assertEqual(diff.changes, {"pc": (BASE, BASE + 2), "r15": (0, 4),
                                         "sp": (1, 5), "rets": (2, 6), "psr": (3, 7)})

    def test_parallel_and_terminal_effects(self):
        p = program(enc("mov.rr.p", x=1, y=2) + enc("mov.rr", x=2, y=1) + RETURN)
        rows = []
        p.call(None, 0, 1, 2, budget=2, trace=rows)
        self.assertEqual([row[0] for row in rows], [BASE, BASE + 4])
        self.assertEqual(rows[1][1][1:3], [2, 1])
        traces, memory = [], []
        for image in (STORE, enc("nop")):
            p = program(image)
            rows = []
            with self.assertRaisesRegex(CallError, "timeout"):
                p.call(None, 5, 0, RAM, budget=1, trace=rows)
            traces.append(rows)
            memory.append(p.core.peek(RAM, 4))
        self.assertIsNone(first_difference(*traces))
        self.assertNotEqual(*memory)

    def test_machine_idle_and_irq(self):
        from examples.machine import timer_guest
        m = timer_guest()
        start = m.snapshot()
        left = m.run(20, until=13, trace=True)
        m.restore(start)
        right = m.run(20, until=13, trace=True)
        self.assertEqual((left.now, len(left.trace), m.core.get_reg("irq_entries")), (13, 5, 1))
        self.assertIsNone(first_difference(left.trace, right.trace))
