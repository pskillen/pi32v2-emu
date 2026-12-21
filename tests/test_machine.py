import unittest

from examples.machine import BASE, timer_guest
from pi32v2_emu import AC695N, Device, Machine, Plain
from pi32v2_emu.ac695n import CORE, IRAM, MMU_REGS, P33, VIRT
from pi32v2_emu.encoding import enc

IDLE = enc("idle")
STORE = enc("st.w", b=0, d=1, n=0)
LOAD = enc("ld.w", b=0, d=2, n=0)


class Scheduling(unittest.TestCase):
    def test_timer_edge_and_replay(self):
        m = timer_guest()
        before = m.run(20, until=10, trace=True)
        self.assertEqual((before.steps, before.now, before.reason, len(before.trace)), (3, 10, "time", 3))
        self.assertEqual(m.timer1.con, 1)
        saved = m.snapshot()
        for _ in range(2):
            edge = m.run(20, until=11)
            self.assertEqual((edge.steps, m.now, m.timer1.con), (0, 11, 0x8001))
            self.assertEqual(m.core.get_reg("irq_entries"), 0)
            irq = m.snapshot()
            for _ in range(2):
                result = m.run(2, trace=True)
                self.assertEqual((result.pc, result.now, result.steps), (BASE + 6, 13, 2))
                self.assertEqual([row[0] for row in result.trace], [BASE + 8, BASE + 10])
                self.assertEqual((m.core.get_reg("irq_entries"), m.timer1.con), (1, 0))
                m.restore(irq)
            m.restore(saved)

    def test_mask_and_break(self):
        m = timer_guest()
        m.core.set_reg("ipmask", 4)
        self.assertEqual(m.run(20).reason, "idle")
        self.assertEqual((m.now, m.core.steps), (11, 3))
        m.core.request_stop()
        self.assertEqual(m.run(2).reason, "stop")
        m.core.set_reg("ipmask", 0)
        m.core.add_breakpoint(BASE + 8)
        self.assertEqual(m.step().reason, "break")
        self.assertEqual(m.step().reason, "break")
        self.assertEqual(m.now, 11)
        m.core.del_breakpoint(BASE + 8)
        self.assertEqual(m.run(2).pc, BASE + 6)

    def test_budget_limit(self):
        m = timer_guest()
        m.core.add_breakpoint(BASE)
        self.assertEqual(m.step().reason, "break")
        m.core.del_breakpoint(BASE)
        self.assertEqual(m.run(0).steps, 0)
        self.assertEqual(m.run(3).reason, "budget")
        m.core.set_limit(3)
        self.assertEqual(m.run(4).reason, "limit")
        self.assertEqual(m.now, 3)

    def test_same_deadline(self):
        order = []

        class Alarm(Device):
            when = 42

            def next_event(self):
                return self.when

            def tick(self):
                order.append(self.base)
                self.when = None

            def save(self):
                return self.when

            def load(self, state):
                self.when = state

        m = Machine()
        m.map_rom(0, IDLE)
        for i in (4, 2):
            m.add_device(i, 1, Alarm())
        saved = m.snapshot()
        for _ in range(2):
            self.assertEqual(m.run(10, until=42).reason, "time")
            m.restore(saved)
        self.assertEqual(order, [4, 2, 4, 2])


class Bus(unittest.TestCase):
    def test_edges_alias_dma(self):
        m = Machine()
        m.map_ram(0, 16)
        m.alias(32, 0)
        d = m.add_device(16, 4, Plain())
        m.map_rom(20, IDLE)
        m.dma_write(46, b"ab")
        self.assertEqual(m.dma_read(14, 2), b"ab")
        for fn, args in [(m.map_ram, (0, 2)), (m.alias, (16, 0)), (m.dma_write, (20, b"a")),
                         (m.dma_read, (15, 2)), (m.dma_read, (16, 1)), (m.dma_read, (0, 0)),
                         (m.add_device, (23, 0, Plain())), (m.add_device, (2**32 - 1, 2, Plain())),
                         (m.add_device, (23, 1, d)), (m.dma_write, (47, b"xy"))]:
            with self.assertRaises(ValueError):
                fn(*args)
        self.assertEqual(m.dma_read(46, 2), b"ab")

    def test_refused_writes(self):
        for addr in (0, 8, 10, 12):
            m = Machine()
            m.map_rom(0, STORE + IDLE)
            m.add_device(8, 4, Device())
            m.core.set_reg(0, addr)
            self.assertEqual(m.step().reason, "fault")
            self.assertEqual(m.dma_read(0, 4), STORE + IDLE)

    def test_incompatible(self):
        m = timer_guest()
        saved = m.snapshot()
        m.run(3)
        m.dma_write(IRAM, b"ab")
        m.timer1.schema = 2
        for state in (saved, None, b"bad", timer_guest().snapshot(),
                      AC695N(b"ab" * 6, base=BASE).snapshot(),
                      AC695N(b"ab" * 6, base=BASE + 2).snapshot()):
            with self.assertRaises(ValueError):
                m.restore(state)
            self.assertEqual((m.now, m.dma_read(0, 2)), (3, b"ab"))
        m.timer1.schema = 1
        m.core.poke(BASE, b"xy")
        with self.assertRaises(ValueError):
            m.restore(saved)
        self.assertEqual(m.now, 3)

    def test_adc_uart(self):
        m = AC695N(IDLE, base=BASE, adc_values={3: 420})
        m.adc.write(0, 4, 0x328)
        self.assertEqual(m.adc.read(4, 4), 420)
        m.dma_write(0, b"abc")
        saved = m.snapshot()
        u = m.uarts[1]
        u.write(0x18, 4, 3)
        self.assertEqual(u.tx, b"abc")
        m.adc.values[3] = 0
        m.restore(saved)
        self.assertEqual((u.tx, m.adc.read(4, 4)), (b"", 420))


class Native(unittest.TestCase):
    def checkpoints(self, native):
        m = AC695N((STORE + LOAD) * 20, base=BASE, native=native)
        events = []
        m.p33.watch(0x99, events.append)

        def transfer(addr, word):
            m.core.set_reg(0, addr)
            m.core.set_reg(1, word)
            self.assertEqual(m.run(2, trace=True).steps, 2, m.core.error)
            return m.core.r[2]

        self.assertEqual(transfer(CORE + 0x1a8, 3), 3)
        self.assertEqual(m.core.get_reg("ipmask"), 3)
        transfer(CORE + 0xf4, 6)
        self.assertEqual(transfer(CORE + 0xec, 1), 1)
        m.dma_write(0x100, bytes.fromhex("04200620"))
        transfer(MMU_REGS + 4, 0x100)
        self.assertEqual(transfer(VIRT + 126, 0x12345678), 0x12345678)
        self.assertEqual(m.dma_read(0x27e, 2), b"\x78\x56")
        self.assertEqual(m.dma_read(0x300, 2), b"\x34\x12")
        transfer(P33 + 8, 1)
        transfer(P33 + 12, 0)
        transfer(P33 + 8, 17)
        state = m.snapshot()
        results = []
        for i in range(2):
            for byte in (0x99, 42):
                transfer(P33 + 12, byte)
                transfer(P33 + 8, 17)
            self.assertEqual(events, [42] * (i + 1))
            self.assertEqual(transfer(VIRT, 1234), 1234)
            self.assertEqual(m.dma_read(0x200, 2), b"\xd2\x04")
            transfer(MMU_REGS + 4, 0)
            results.append((m.now, m.core.r, m.p33.reg(0x99), m.core_regs.read(0xec, 4),
                            m.core_regs.read(0xf0, 4), m.core.get_reg("ipmask")))
            m.restore(state)
            self.assertEqual(m.p33.reg(0x99), 0)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][2:4], (42, 129))
        return results

    def test_parity(self):
        ref = self.checkpoints(())
        for options in [("p33",), ("tick",), ("mmu",), ("ipmask",), ("p33", "tick", "mmu", "ipmask")]:
            self.assertEqual(self.checkpoints(options), ref)

    def test_efuse_and_invalid_page(self):
        with self.assertRaises(ValueError):
            AC695N(IDLE, base=BASE, native=["p33"], efuse=b"x")
        for native in ((), ("mmu",)):
            m = AC695N(STORE, base=BASE, native=native, efuse=b"x")
            p = m.p33
            p.write(8, 4, 1)
            for b in (0x80, 0xb2):
                p.write(12, 4, b)
                p.write(8, 4, 17)
            self.assertEqual(p.read(12, 4), ord("x"))
            m.mmu_regs.write(4, 4, 0x100)
            m.core.set_reg(0, VIRT)
            self.assertEqual(m.step().reason, "fault")

    def test_mmu_split_physical_word(self):
        for native in ((), ("mmu",)):
            for second in ("ram", "missing", "rom", "alias"):
                with self.subTest(native=native, second=second):
                    m = AC695N(STORE + LOAD, base=BASE, native=native)
                    m.map_ram(0x40000, 2)
                    m.dma_write(0x40000, b"ab")
                    if second == "ram":
                        m.map_ram(0x40002, 2)
                    elif second == "rom":
                        m.map_rom(0x40002, b"cd")
                    elif second == "alias":
                        m.map_ram(0x50000, 2)
                        m.alias(0x40002, 0x50000)
                    m.dma_write(0x100, bytes.fromhex("0028"))
                    m.mmu_regs.write(4, 4, 0x100)
                    m.core.set_reg(0, VIRT)
                    m.core.set_reg(1, 0x12345678)
                    m.core.set_reg(2, 99)

                    def fault():
                        before = m.snapshot()
                        result = m.step()
                        self.assertEqual((result.reason, result.steps), ("fault", 0))
                        self.assertIn(f"{VIRT:08x}", m.core.error)
                        self.assertIsInstance(m.core.mmio_error, ValueError)
                        self.assertEqual((m.core.r[2], m.dma_read(0x40000, 2)), (99, b"ab"))
                        m.restore(before)

                    if second in ("missing", "rom"):
                        fault()
                        m.core.pc = BASE + len(STORE)
                        if second == "missing":
                            fault()
                        else:
                            self.assertEqual(m.step().steps, 1)
                            self.assertEqual(m.core.r[2], 0x64636261)
                    else:
                        self.assertEqual(m.run(2).steps, 2, m.core.error)
                        self.assertEqual(m.dma_read(0x40000, 2), b"\x78\x56")
                        self.assertEqual(m.dma_read(0x40002, 2), b"\x34\x12")
                        self.assertEqual(m.core.r[2], 0x12345678)


class Alarm(Device):
    def __init__(self, log, when=None):
        self.log = log
        self.when = when

    def next_event(self):
        return self.when

    def tick(self):
        self.log.append((self.base, self.h.now, self.h.core.steps))
        self.when = None

    def write(self, off, size, value):
        self.when = self.h.now + value if value else None
        self.h.event_changed()


NOP = enc("nop")


class Batches(unittest.TestCase):
    def test_ties_and_last_idle(self):
        log = []
        m = Machine()
        m.map_rom(0, IDLE + NOP)
        for i in (32, 16):
            m.add_device(i, 4, Alarm(log, 12))
        result = m.run_batches(1, until=12)
        self.assertEqual((result.steps, result.now, result.reason), (1, 12, "budget"))
        self.assertEqual(m.run_batches(0).steps, 0)
        self.assertEqual(m.run_batches(2, until=12).reason, "time")
        self.assertEqual(log, [])
        self.assertEqual(m.run_batches(1).pc, 4)
        self.assertEqual(log, [(16, 12, 1), (32, 12, 1)])

    def test_idle_resume_and_sleep_guard(self):
        m = Machine()
        m.map_rom(0, IDLE * 3)
        self.assertEqual(m.run_batches(2).reason, "idle")
        self.assertEqual(m.run_batches(2, until=30).now, 30)
        self.assertEqual(m.run(1).steps, 1)
        with self.assertRaises(ValueError):
            m.run_batches(1)

    def test_cross_device_tick_and_bad_deadline(self):
        m = Machine()
        m.map_rom(0, NOP * 8)
        log = []
        first = m.add_device(32, 4, Alarm(log))

        class Trigger(Alarm):
            def tick(self):
                super().tick()
                first.when = self.h.now + 2

        m.add_device(64, 4, Trigger(log, 1))
        m.run_batches(6)
        self.assertEqual(log, [(64, 1, 1), (32, 3, 3)])
        first.when = 6
        first.tick = lambda: None
        with self.assertRaises(ValueError):
            m.run_batches(1)

    def test_native_tick_boundary(self):
        for native in ((), ("tick",)):
            m = AC695N(STORE + NOP * 8, base=BASE, native=native)
            m.core_regs.write(0xf4, 4, 3)
            m.core.set_reg(0, CORE + 0xec)
            m.core.set_reg(1, 1)
            m.run_batches(4)
            self.assertFalse(m.core_regs.tcon & 0x80)
            m.run_batches(1)
            self.assertTrue(m.core_regs.tcon & 0x80)

    def test_reschedule_and_limit(self):
        for initial, delay in ((None, 3), (8, 3), (2, 5), (3, 0), (8, 1)):
            m = Machine()
            log = []
            m.map_rom(0, STORE + NOP * 12)
            m.add_device(64, 4, Alarm(log, initial))
            m.core.set_reg(0, 64)
            m.core.set_reg(1, delay)
            m.core.set_limit(4)
            r = m.run_batches(10)
            self.assertEqual((r.reason, r.steps), ("limit", 4))
            self.assertEqual(log, [(64, delay, delay)] if 0 < delay <= 4 else [])
            m.core.set_limit(0)
            self.assertEqual(m.run_batches(6).now, 10)
            self.assertEqual(log, [(64, delay, delay)] if delay else [])

    def test_break_resume_stop_fault(self):
        m = Machine()
        m.map_rom(0, NOP * 2 + STORE)
        m.core.add_breakpoint(2)
        self.assertEqual(m.run_batches(5).reason, "break")
        self.assertEqual(m.now, 1)
        m.core.request_stop()
        self.assertEqual(m.run_batches(3).reason, "stop")
        self.assertEqual(m.run_batches(3).reason, "fault")
        self.assertEqual(m.now, 2)
        m.core.set_reg(0, 64)
        m.add_device(64, 4, Plain())
        self.assertEqual(m.run_batches(1).pc, 6)

    def test_irq_entry_break_and_resume(self):
        m = timer_guest()
        m.core.add_breakpoint(BASE + 8)
        r = m.run_batches(5)
        self.assertEqual((r.reason, r.steps, r.now, r.pc), ("break", 3, 11, BASE + 8))
        self.assertEqual(m.run_batches(2).pc, BASE + 6)
        self.assertEqual(m.core.get_reg("irq_entries"), 1)

    def test_notification_then_fault(self):
        class Broken(Alarm):
            def write(self, *args):
                super().write(*args)
                raise RuntimeError("failed device")

        m = Machine()
        m.map_rom(0, STORE + NOP * 8)
        m.add_device(64, 4, Broken([]))
        m.core.set_reg(0, 64)
        m.core.set_reg(1, 2)
        m.core.set_limit(5)
        self.assertEqual(m.run_batches(10).reason, "fault")
        self.assertIsInstance(m.core.mmio_error, RuntimeError)
        m.core.pc = 2
        self.assertEqual(m.run_batches(10).steps, 5)

    def test_irq_trace(self):
        reference = timer_guest().run(5, trace=True)
        for trace in (False, True):
            m = timer_guest()
            r = m.run_batches(5, trace=trace)
            self.assertEqual((r.steps, r.now, r.pc), (5, 13, BASE + 6))
            self.assertEqual(r.trace, reference.trace if trace else None)
            self.assertEqual((m.core.get_reg("irq_entries"), m.timer1.con), (1, 0))

    def test_counted_deadline(self):
        loop = NOP + enc("add.ri.neg7", r=3, n=127) + enc("bnez", r=3, n=253)
        states = []
        for trace in (True, False):
            m = Machine()
            log = []
            m.map_rom(0, loop)
            m.core.set_reg(3, 1000)
            m.core.add_counted_loop(0)
            m.add_device(32, 4, Alarm(log, 1001))
            r = m.run_batches(3000, trace=trace)
            self.assertEqual(log, [(32, 1001, 1001)])
            self.assertEqual((r.steps, r.now, r.pc, m.core.r[3]), (3000, 3000, 6, 0))
            self.assertEqual(m.core.accelerated_steps > 0, not trace)
            states.append(m.core.get_reg("psr"))
        self.assertEqual(*states)


class ProfileBus(unittest.TestCase):
    def test_gap_and_first_address(self):
        m = Machine()
        m.map_rom(0, STORE + LOAD)
        d = m.add_device(32, 2, Plain())
        fb = m.set_fallback(Plain())
        m.core.set_reg(0, 32)
        m.core.set_reg(1, 1234)
        self.assertEqual(m.run(1).steps, 1)
        self.assertEqual(d.read(0, 4), 1234)
        fb.write(40, 4, 65)
        m.core.set_reg(0, 40)
        self.assertEqual(m.run(1).steps, 1)
        self.assertEqual(m.core.r[2], 65)
        saved = m.snapshot()
        fb.write(40, 4, 0)
        m.restore(saved)
        self.assertEqual(fb.read(40, 4), 65)
        for address in (40, 32):
            m.core.pc = address
            self.assertEqual(m.step().reason, "fault")
        m.map_rom(42, b"ab")
        for addr in (40, 42, 0xfffffffe):
            m.core.pc = 0
            m.core.set_reg(0, addr)
            self.assertEqual(m.step().reason, "fault")
        self.assertEqual(m.core.peek(42, 2), b"ab")

    def test_invalid_translation(self):
        m = Machine()
        m.map_ram(0, 8)
        d = m.add_device(16, 2 << 20, Device())
        for count in (0, -1, 5):
            d.dma_span = lambda off, size, write: (0, count)
            with self.assertRaises(ValueError):
                m.dma_read(16, 4)
        with self.assertRaises(ValueError):
            m.dma_read(16, (1 << 20) + 1)

    def test_split_dma_preflight(self):
        class Window(Device):
            second = 16

            def dma_span(self, off, size, write):
                page, index = divmod(off, 128)
                return (self.second if page else 256) + index, min(size, 128 - index)

        m = Machine()
        m.map_ram(256, 128)
        m.map_ram(16, 128)
        m.map_rom(512, b"xx")
        window = m.add_device(1024, 256, Window())
        m.dma_write(1150, b"abcd")
        self.assertEqual(m.dma_read(1150, 4), b"abcd")
        self.assertEqual(m.core.peek(16, 2), b"cd")
        for target in (512, 1024, 0xffffffff, 0):
            window.second = target
            with self.assertRaises(ValueError):
                m.dma_write(1150, b"1234")
            self.assertEqual(m.core.peek(382, 2), b"ab")


class Reentry(unittest.TestCase):
    def test_tick_cannot_exceed_outer_budget(self):
        class Nested(Alarm):
            def tick(self):
                self.when = None
                self.h.run_batches(3)

        m = Machine()
        m.map_rom(0, NOP * 10)
        m.add_device(64, 4, Nested([], 0))
        with self.assertRaises(ValueError):
            m.run_batches(1)
        self.assertEqual((m.core.steps, m.now, m.core.pc), (0, 0, 0))
        self.assertEqual(m.run_batches(1).pc, 2)

    def test_query_tick_and_mmio_caught(self):
        for outer in ("run", "run_batches", "step"):
            with self.subTest(outer=outer):
                m = Machine()
                m.map_rom(0, STORE + NOP)
                m.core.set_reg(0, 64)
                seen = set()

                def check(where):
                    before = (m.core.steps, m.core.pc)
                    for execute in (lambda: m.run(1), lambda: m.run_batches(1), m.step):
                        with self.assertRaisesRegex(ValueError, "active"):
                            execute()
                        self.assertEqual((m.core.steps, m.core.pc), before)
                    seen.add(where)

                class Nested(Alarm):
                    def next_event(self):
                        check("query")
                        return self.when

                    def tick(self):
                        self.when = None
                        check("tick")

                    def write(self, off, size, value):
                        check("write")
                        self.h.event_changed()

                m.add_device(64, 4, Nested([], 0))
                result = m.step() if outer == "step" else getattr(m, outer)(1)
                self.assertEqual((result.reason, result.steps, result.pc), ("budget", 1, 2))
                self.assertEqual(seen, {"query", "tick", "write"})
                self.assertEqual(m.run(1).pc, 4)

    def test_uncaught_mmio_reentry_faults_then_recovers(self):
        class Nested(Device):
            def write(self, off, size, value):
                self.h.step()

        for outer in ("run", "run_batches"):
            m = Machine()
            m.map_rom(0, STORE + NOP)
            m.core.set_reg(0, 64)
            m.add_device(64, 4, Nested())
            result = getattr(m, outer)(1)
            self.assertEqual((result.reason, result.steps, m.now), ("fault", 0, 0))
            self.assertIsInstance(m.core.mmio_error, ValueError)
            m.core.pc = 2
            self.assertEqual(m.run_batches(1).pc, 4)
            self.assertIsNone(m.core.mmio_error)


class Transfer(unittest.TestCase):
    def test_sleep_pending_and_local_controls(self):
        src = timer_guest()
        src.run(10, until=11)
        state = src.export_state()
        expected = src.run(2, trace=True)
        dst = timer_guest()
        token = dst.snapshot()
        dst.core.add_breakpoint(BASE + 8)
        dst.core.set_limit(4)
        dst.import_state(state)
        self.assertEqual(dst.export_state(), state)
        self.assertEqual(dst.run(5).reason, "break")
        dst.core.del_breakpoint(BASE + 8)
        self.assertEqual(dst.run(2).reason, "limit")
        dst.core.set_limit(0)
        for _ in range(2):
            dst.import_state(state)
            self.assertEqual(dst.run(2, trace=True), expected)
            self.assertEqual(dst.export_state(), src.export_state())
        dst.restore(token)
        self.assertEqual(dst.now, 0)
        self.assertRaises(ValueError, dst.restore, src.snapshot())

    def test_corruption_and_incompatibility(self):
        def build(image=NOP, size=4, reverse=False, fallback=True):
            m = Machine()
            m.map_rom(0, image)
            m.map_ram(16, 4)
            for addr in ((64, 32) if reverse else (32, 64)):
                m.add_device(addr, size, Plain())
            if fallback:
                m.set_fallback(Plain())
            else:
                m.add_device(96, 4, Plain())
            return m

        src = build()
        src.dma_write(16, b"data")
        src._fallback.write(200, 1, 9)
        src.run_batches(1)
        state = src.export_state()
        dst = build()
        dst.import_state(state)
        self.assertEqual(dst._fallback.read(200, 1), 9)
        dst._fallback.write(200, 1, 0)
        self.assertEqual(src.export_state(), state)
        for target in (build(image=IDLE), build(size=5), build(reverse=True), build(fallback=False)):
            before = target.export_state()
            with self.assertRaises(ValueError):
                target.import_state(state)
            self.assertEqual(target.export_state(), before)
        for i, bad in enumerate((2, bytes(32), state[2][:-1], -1, 1, (), bytes(32))):
            before = dst.export_state()
            with self.assertRaises(ValueError):
                dst.import_state(state[:i] + (bad,) + state[i + 1:])
            self.assertEqual(dst.export_state(), before)
        damaged = state[2][:-1] + bytes([state[2][-1] ^ 1])
        self.assertRaises(ValueError, dst.import_state, state[:2] + (damaged,) + state[3:])
        self.assertEqual(dst.export_state(), before)
        self.assertRaises(ValueError, dst.import_state, state[:-1])
        self.assertRaises(ValueError, dst.import_state, dst.snapshot())
        state[5][-1][200] = 42
        self.assertRaises(ValueError, dst.import_state, state)
        self.assertEqual(dst._fallback.read(200, 1), 0)
        self.assertEqual(src._fallback.read(200, 1), 9)

    def test_reject_before_device_load(self):
        calls = []

        class Meter(Plain):
            def load(self, data):
                calls.append(data)
                super().load(data)

        class Other(Meter):
            pass

        def build(cls, image):
            m = Machine()
            m.map_rom(0, image)
            m.add_device(32, 4, cls())
            return m

        state = build(Meter, NOP).export_state()
        for m in (build(Other, NOP), build(Meter, IDLE)):
            with self.assertRaises(ValueError):
                m.import_state(state)
        self.assertEqual(calls, [])

    def test_counted_loop_and_layout(self):
        loop = NOP + enc("add.ri.neg7", r=3, n=127) + enc("bnez", r=3, n=253)
        src, dst = Machine(), Machine()
        for m in (src, dst):
            m.map_rom(0, loop)
            m.map_ram(16, 8)
        src.core.add_counted_loop(0)
        src.core.set_reg(3, 100)
        src.run_batches(4)
        state = src.export_state()
        self.assertRaises(ValueError, dst.import_state, state)
        dst.core.add_counted_loop(0)
        dst.import_state(state)
        self.assertEqual(dst.run_batches(296), src.run_batches(296))
        self.assertEqual(dst.export_state(), src.export_state())
        dst.alias(32, 16)
        self.assertRaises(ValueError, dst.import_state, state)

    def test_device_contract_and_rollback(self):
        class Gate(Plain):
            reject = False
            mode = 1

            def config(self):
                return self.mode

            def load(self, data):
                super().load(data)
                if self.reject and self.mem:
                    raise ValueError("rejected")

        src, dst = Machine(), Machine()
        for m in (src, dst):
            m.map_ram(0, 8)
            m.add_device(32, 4, Plain())
            m.add_device(64, 4, Gate())
        src.core.poke(0, NOP)
        src.run(1)
        for d in src._devices:
            d.write(0, 1, 3)
        gate = dst._devices[1]
        state = src.export_state()
        for option in ("mode", "schema", "reject"):
            setattr(gate, option, 2)
            before = dst.export_state()
            with self.assertRaises(ValueError):
                dst.import_state(state)
            self.assertEqual(dst.export_state(), before)
            delattr(gate, option)
        dst.import_state(state)
        self.assertEqual(dst.export_state(), state)
        gate.mem[4] = lambda: None
        with self.assertRaises(ValueError):
            dst.export_state()

    def test_state_during_execution(self):
        class Busy(Device):
            def write(dev, off, size, value):
                for fn, args in ((m.import_state, (state,)), (m.export_state, ()), (m.restore, (token,))):
                    with self.assertRaises(ValueError):
                        fn(*args)

        m = Machine()
        m.map_rom(0, STORE)
        m.add_device(32, 4, Busy())
        m.core.set_reg(0, 32)
        token = m.snapshot()
        state = m.export_state()
        self.assertEqual(m.run_batches(1).steps, 1)
        m.import_state(state)
        self.assertEqual(m.run(1).steps, 1)

    def test_invalid_data_trees(self):
        import sys

        calls = []

        class Buffer(Device):
            options = None
            data = None

            def config(self):
                return self.options

            def save(self):
                return self.data

            def load(self, data):
                calls.append(data)
                self.data = data

        m = Machine()
        m.map_rom(0, NOP)
        dev = m.add_device(32, 4, Buffer())
        state = m.export_state()
        loop = []
        loop.append(loop)
        mapping = {}
        mapping["back"] = mapping
        child = []
        parent = (child,)
        child.append(parent)
        deep = None
        for _ in range(sys.getrecursionlimit() + 1):
            deep = [deep]

        for bad in (loop, mapping, parent, deep):
            with self.assertRaises(ValueError):
                m.import_state(state[:5] + ((bad,), state[6]))
            self.assertEqual(m.export_state(), state)
            for field in ("data", "options"):
                setattr(dev, field, bad)
                with self.assertRaises(ValueError):
                    m.export_state()
                setattr(dev, field, None)
                self.assertEqual(m.export_state(), state)
        self.assertEqual(calls, [])
        m.import_state(state)
        self.assertEqual(calls, [None])
        self.assertEqual(m.step().steps, 1)

    def test_shared_acyclic_data(self):
        m = Machine()
        dev = m.add_device(32, 4, Plain())
        shared = [None, False, 3, "value", b"bytes", ({"key": 4},)]
        dev.mem = {0: shared, 1: shared}
        state = m.export_state()
        shared.append(5)
        for _ in range(2):
            m.import_state(state)
            self.assertEqual(dev.mem[0], shared[:-1])
            dev.mem[0].append(6)
            self.assertEqual(dev.mem[1], shared[:-1])
