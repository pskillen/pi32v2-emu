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
