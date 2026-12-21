"""Composed SoC register banks, native storage, translation and timed input."""
import unittest

from pi32v2_emu import AC695N, Machine, Plain
from pi32v2_emu import ac695n as soc
from pi32v2_emu.encoding import enc

NOP = enc("nop")
STORE = enc("st.w", b=0, d=1, n=0)
LOAD = enc("ld.w", b=0, d=2, n=0)
LOOP = NOP + enc("add.ri.neg7", r=3, n=127) + enc("bnez", r=3, n=253)


def transfer(m, address, value=None, trace=False):
    m.core.set_reg(0, address)
    if value is not None:
        m.core.set_reg(1, value)
    m.core.pc = 0 if value is not None else 2
    r = m.run_batches(1, trace=trace)
    if r.steps != 1:
        raise AssertionError((r, m.core.error, m.core.mmio_error))
    return m.core.r[2]


class Registers(unittest.TestCase):
    def test_status_debug_crc(self):
        m = Machine()
        m.map_rom(0, STORE + LOAD)
        status = m.add_device(32, 8, soc.Bits({1: 0x81}, cleared={1: 1, 3: 0xf0}))
        debug = m.add_device(64, 64, soc.JlDebug(0x56))
        crc = m.add_device(128, 16, soc.JlCrc())
        transfer(m, 32, 0xf0000100)
        self.assertEqual(transfer(m, 32), 0x8000)
        self.assertEqual(status.read(1, 1), 0x80)
        transfer(m, 68, 0xaa56)
        self.assertEqual(debug.read(3, 3), 0xaa0100)
        transfer(m, 132, 0xabcd0000)
        for b in b"123456789":
            transfer(m, 128, 0x100 | b)
        self.assertEqual(transfer(m, 132), 0x31c3)
        state = m.export_state()
        transfer(m, 68, 0x56)
        self.assertEqual(transfer(m, 68), 0)
        crc.write(4, 4, 0)
        m.import_state(state)
        self.assertEqual((debug.read(4, 1), crc.read(4, 2)), (1, 0x31c3))
        status.forced[1] = 0
        self.assertRaises(ValueError, m.import_state, state)
        for bad in ({-1: 1}, {0: 256}):
            self.assertRaises(ValueError, soc.Bits, bad)

    def test_first_address_across_plain(self):
        for native in (False, True):
            m = Machine()
            m.map_rom(0, STORE + LOAD)
            left = m.add_device(32, 2, Plain())
            right = m.add_device(40, 2, Plain())
            right.write(0, 2, 0xbeef)
            m.set_fallback(Plain())
            if native:
                m.map_plain(34, 6)
            transfer(m, 32, 0x12345678)
            self.assertEqual(left.read(0, 4), 0x12345678)
            self.assertEqual(transfer(m, 32), 0x12345678)
            self.assertEqual(transfer(m, 34), 0)
            if native:
                self.assertEqual(m.dma_read(34, 2), bytes(2))
            transfer(m, 38, 0xaabbccdd)
            self.assertEqual(transfer(m, 38), 0xaabbccdd)
            self.assertEqual(right.read(0, 2), 0xbeef)
            if native:
                self.assertEqual(m.dma_read(38, 2), b"\xdd\xcc")

    def test_registration_order_and_gaps(self):
        m = Machine()
        m.map_rom(0, STORE + LOAD)
        m.set_fallback(Plain())
        hi = m.add_device(64, 4, Plain())
        transfer(m, 32, 0x1234)  # fallback before late registration
        self.assertEqual(transfer(m, 32), 0x1234)
        m.map_ram(48, 4)
        m.alias(16, 48)
        self.assertRaises(ValueError, m.add_device, 40, 4, hi)
        low = m.add_device(32, 4, Plain())
        self.assertEqual(transfer(m, 32), 0)
        transfer(m, 32, 0x5678)
        self.assertEqual(low.read(0, 4), 0x5678)
        transfer(m, 62, 0x11223344)
        self.assertEqual(transfer(m, 62), 0x11223344)
        self.assertFalse(hi.mem)
        m.dma_write(16, b"test")
        self.assertEqual(m.dma_read(48, 4), b"test")
        for addr in (14, 46):
            m.core.pc = 0
            m.core.set_reg(0, addr)
            self.assertEqual(m.step().reason, "fault")
        self.assertEqual(m.dma_read(48, 4), b"test")
        for addr, size in ((32, 0), (32, -1), (2**32, 1), (0, 2**32), (2**32 - 1, 2)):
            self.assertRaises(ValueError, m.dma_read, addr, size)

    def test_multiple_plain_spans(self):
        m = Machine()
        m.map_rom(0, STORE + LOAD)
        m.set_fallback(Plain())
        m.map_plain(34, 2)
        m.map_plain(36, 2)
        dev = m.add_device(32, 2, Plain())
        transfer(m, 34, 0x11223344)
        transfer(m, 33, 0x55667788)
        self.assertEqual(transfer(m, 33), 0x55667788)
        self.assertEqual(dev.read(1, 4), 0x55667788)
        self.assertEqual(transfer(m, 34), 0x11223344)

    def test_plain_crossing_guards(self):
        for kind in ("ram", "rom", "alias", "overflow"):
            m = Machine()
            m.map_rom(0, STORE + LOAD)
            m.set_fallback(Plain())
            base = 2**32 - 4 if kind == "overflow" else 32
            dev = m.add_device(base, 2, Plain())
            m.map_plain(base + 2, 2)
            if kind == "ram":
                m.map_ram(36, 2)
            elif kind == "rom":
                m.map_rom(36, NOP)
            elif kind == "alias":
                m.alias(36, 34)
            m.core.set_reg(0, base + 1)
            m.core.set_reg(1, 0x12345678)
            for pc in (0, 2):
                m.core.pc = pc
                self.assertEqual(m.step().reason, "fault")
                self.assertEqual(dev.mem, {})
                self.assertEqual(m.dma_read(base + 2, 2), bytes(2))

    def test_plain_edges_and_permissions(self):
        def build(native):
            m = Machine()
            m.map_rom(0, STORE + LOAD)
            m.set_fallback(Plain())
            if native:
                m.map_plain(32, 8)
            return m

        results = []
        for native in (False, True):
            m = build(native)
            transfer(m, 32, 0x11223344)
            transfer(m, 36, 0x55667788)
            seen = [transfer(m, a) for a in (30, 38)]
            transfer(m, 30, 0xaabbccdd)
            transfer(m, 38, 0x12345678)
            clone = build(native)
            clone.import_state(m.export_state())
            results.append(seen + [transfer(clone, a) for a in (30, 32, 36, 38)])
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1], [0x33440000, 0x5566, 0xaabbccdd, 0x1122aabb, 0x56787788, 0x12345678])
        m.alias(64, 32)
        m.dma_write(64, LOOP)
        self.assertEqual(m.dma_read(32, 6), LOOP)
        for pc in (32, 64):
            m.core.pc = pc
            self.assertEqual(m.core.decode(pc), (None, 0))
            self.assertRaises(ValueError, m.core.add_counted_loop, pc)
            self.assertEqual(m.run_batches(1).reason, "fault")
        token = m.snapshot()
        m.dma_write(32, bytes(6))
        m.restore(token)
        self.assertEqual(m.dma_read(64, 6), LOOP)
        m.map_rom(40, NOP)
        m.core.pc = 0
        m.core.set_reg(0, 38)
        before = m.dma_read(32, 8)
        self.assertEqual(m.step().reason, "fault")
        self.assertEqual((m.dma_read(32, 8), m.dma_read(40, 2)), (before, NOP))
        self.assertRaises(ValueError, m.map_plain, 34, 8)
        other = build(False)
        other.map_ram(32, 8)
        self.assertRaises(ValueError, other.import_state, build(True).export_state())


class Translation(unittest.TestCase):
    def test_guest_and_dma(self):
        for native in ((), ("mmu",)):
            m = AC695N(STORE + LOAD, base=0x400000, native=native, mmu_dma=True)
            m.dma_write(0x100, bytes.fromhex("04200620"))
            m.mmu_regs.write(4, 4, 0x100)
            m.dma_write(soc.VIRT + 126, b"abcd")
            self.assertEqual(m.dma_read(0x27e, 2), b"ab")
            self.assertEqual(m.dma_read(0x300, 2), b"cd")
            self.assertEqual(m.dma_read(soc.VIRT + 126, 4), b"abcd")
            m.core.set_reg(0, soc.VIRT + 126)
            m.core.set_reg(1, 0x12345678)
            self.assertEqual(m.run_batches(2, trace=True).steps, 2)
            self.assertEqual(m.core.r[2], 0x12345678)
            m.map_rom(0x40000, b"xy")
            for second in (0, 0x2800, 0x2900):
                m.dma_write(0x102, second.to_bytes(2, "little"))
                self.assertRaises(ValueError, m.dma_write, soc.VIRT + 126, b"1234")
                self.assertEqual(m.dma_read(0x27e, 2), b"xV")
            other = AC695N(STORE + LOAD, base=0x400000, native=native)
            self.assertRaises(ValueError, other.import_state, m.export_state())
            other.mmu_regs.write(4, 4, 0x100)
            other.dma_write(0x100, bytes.fromhex("0420"))
            self.assertRaises(ValueError, other.dma_read, soc.VIRT, 1)

    def test_data_only_mmu_target(self):
        for native in ((), ("mmu",)):
            m = AC695N(STORE + LOAD, base=0x400000, native=native, mmu_dma=True)
            m.set_fallback(Plain())
            m.map_plain(0x40000, 128)
            m.alias(0x50000, 0x40000)
            m.dma_write(0x100, bytes.fromhex("0028"))
            m.mmu_regs.write(4, 4, 0x100)
            m.core.set_reg(0, soc.VIRT)
            m.core.set_reg(1, 0x12345678)
            self.assertEqual(m.run_batches(2).steps, 2)
            self.assertEqual(m.dma_read(0x50000, 4), b"xV4\x12")
            m.dma_write(soc.VIRT, LOOP)
            for pc in (0x40000, 0x50000):
                m.core.pc = pc
                self.assertEqual(m.run(1).reason, "fault")
                self.assertRaises(ValueError, m.core.add_counted_loop, pc)

    def test_custom_window_geometry(self):
        for native in (False, True):
            m = Machine()
            m.map_rom(0, STORE + LOAD)
            m.map_ram(0x100, 0x400)
            regs = m.add_device(soc.MMU_REGS, 16, soc.JlMmuRegs(native))
            m.add_device(0x300000, 128, soc.JlMmu(regs, dma=True))
            m.dma_write(0x100, bytes.fromhex("04200620"))
            regs.write(4, 4, 0x100)
            transfer(m, 0x300000, 0x12345678)
            self.assertEqual(m.dma_read(0x200, 4), b"xV4\x12")
            m.core.pc = 0
            m.core.set_reg(0, 0x300080)
            self.assertEqual(m.step().reason, "fault")
            self.assertEqual(m.dma_read(0x300, 4), bytes(4))

    def test_native_low_word(self):
        m = Machine()
        m.map_rom(0, STORE + LOAD)
        regs = m.add_device(soc.MMU_REGS, 16, soc.JlMmuRegs(True))
        m.add_device(0x300000, 256, soc.JlMmu(regs, dma=True))
        regs.map_word()
        transfer(m, soc.MMU_REGS, 0x12345678)
        self.assertEqual(regs.read(0, 8), 0x12345678)
        regs.write(0, 8, 0x100abcdef12)
        self.assertEqual(transfer(m, soc.MMU_REGS), 0xabcdef12)
        self.assertEqual(regs.read(2, 4), 0x100abcd)
        self.assertFalse(regs.write(0, 8, 0xffffffff00000000))
        self.assertEqual(transfer(m, soc.MMU_REGS), 0xabcdef12)
        self.assertEqual(m.core.decode(soc.MMU_REGS), (None, 0))
        state = m.export_state()
        transfer(m, soc.MMU_REGS, 0)
        m.import_state(state)
        self.assertEqual(regs.read(0, 8), 0x100abcdef12)


def rig(clock=400):
    m = Machine()
    m.map_rom(0, STORE + NOP * 240)
    m.map_rom(0x200, enc("rti"))
    m.map_ram(0x400, 0x400)
    m.core.irq_setup(0x400, 60)
    m.core.irq_config(5, True, 3)
    m.core.set_reg("icfg", 0x300)
    m.core.set_reg("ssp", 0x7e0)
    m.dma_write(0x414, (0x200).to_bytes(4, "little"))
    u = m.add_device(0x1000, 48, soc.JlUartRx(irq=5, clock=clock))
    for off, value in ((0, 0x29), (0x10, 3), (0x1c, 0x600), (0x24, 4)):
        u.write(off, 4, value)
    m.core.set_reg(0, 0x100c)
    m.core.set_reg(1, 65)
    return m, u


class Reception(unittest.TestCase):
    def test_callback_deadline_irq_and_replay(self):
        for trace in (True, False):
            m, u = rig()
            sent = []

            def respond(data, baud):
                sent.append((data, baud))
                u.receive(b"X", 100)
                with self.assertRaises(ValueError):
                    m.step()

            u.on_send = respond
            r = m.run_batches(43, trace=trace)
            self.assertEqual((r.now, r.steps, u.next_event(), u.wp), (43, 43, 43, 0))
            self.assertEqual(sent, [(b"A", 100)])
            exported = m.export_state()
            other, copy = rig()
            other.import_state(exported)
            for machine, uart in ((m, u), (other, copy)):
                machine.core.add_breakpoint(0x200)
                r = machine.run_batches(1, trace=trace)
                self.assertEqual((r.reason, r.pc, r.now, r.steps), ("break", 0x200, 43, 0))
                self.assertEqual(machine.dma_read(0x600, 1), b"X")
                self.assertEqual((uart.wp, uart.read(0, 4) & 0x4800), (1, 0x800))
                uart.write(0, 4, 0x429)
                machine.core.del_breakpoint(0x200)
                self.assertEqual(machine.run_batches(1).pc, 86)
            self.assertEqual(m.export_state(), other.export_state())
            self.assertRaises(ValueError, rig(800)[0].import_state, exported)

    def test_queue_bounds_and_partial_replay(self):
        m, u = rig()
        m.core.set_reg("ipmask", 7)
        u.receive(b"a", 100)
        u.receive(b"bc", 100)
        m.run_batches(45)
        self.assertEqual(u.wp, 1)
        data = m.export_state()
        other, dst = rig()
        observed = []
        dst.on_send = lambda chunk, rate: observed.append((chunk, rate))
        other.import_state(data)
        self.assertEqual(observed, [])
        dst.write(12, 4, 65)
        self.assertEqual(observed, [(b"A", 100)])
        other.run_batches(40)
        self.assertEqual((dst.wp, other.dma_read(0x600, 3)), (3, b"abc"))
        dst.receive(b"x" * dst.MAX_BYTES, 100)
        self.assertRaises(ValueError, dst.receive, b"x", 100)
        other.import_state(data)
        dst.receive(b"x" * (dst.MAX_BYTES - 2), 100)
        self.assertRaises(ValueError, dst.receive, b"x", 100)

    def test_notification_shortens_slice(self):
        m, u = rig()
        u.on_send = lambda data, baud: u.receive(b"X", 100)
        m.core.add_breakpoint(0x200)
        r = m.run_batches(120)
        self.assertEqual((r.reason, r.steps, r.now), ("break", 43, 43))

    def test_rdc_latches_each_dma_count_including_empty(self):
        m, u = rig()
        m.core.pc = 2
        m.core.set_reg("ipmask", 7)
        u.receive(b"ab", 100)
        m.run_batches(85)
        self.assertEqual((u.wp, m.dma_read(0x600, 2)), (2, b"ab"))
        token = m.snapshot()
        for _ in range(2):
            m.restore(token)
            u.write(0, 4, 0xA9)  # RDC
            self.assertEqual((u.wp, u.read(0, 4)), (0, 0x829))
            u.write(0, 4, 0x429)  # clear timeout only
            self.assertEqual((u.read(0x28, 4), u.read(0, 4)), (2, 0x29))
            u.write(0x1C, 4, 0x600)
            u.write(0, 4, 0xA9)
            self.assertEqual((u.read(0x28, 4), u.wp), (0, 0))
            for burst in (b"cd", b"e"):
                u.receive(burst, 100)
                ticks = 40 * len(burst) + 5
                self.assertEqual(m.run_batches(ticks).steps, ticks)
                u.write(0, 4, 0x4A9)  # latch and clear timeout together
                self.assertEqual((u.read(0x28, 4), u.wp), (len(burst), 0))
                self.assertEqual(m.dma_read(0x600, len(burst)), burst)
            self.assertEqual(u.lost, 0)

    def test_rdc_policy_is_boolean_and_keyword_only(self):
        for invalid in (0, 1, None, "false"):
            with self.assertRaises(ValueError):
                soc.JlUartRx(latch_count_on_rdc=invalid)
        with self.assertRaises(TypeError):
            soc.JlUartRx(5, 48_000_000, False)

    def test_rdc_policy_dma_and_state_identity(self):
        def receiver(latch):
            machine = Machine()
            machine.map_rom(0, enc("idle"))
            machine.map_ram(0x400, 0x400)
            uart = machine.add_device(0x1000, 48, soc.JlUartRx(latch_count_on_rdc=latch))
            for off, value in ((0, 0x29), (8, 1249), (0x1c, 0x400), (0x24, 544)):
                uart.write(off, 4, value)
            return machine, uart

        for latch in (True, False):
            with self.subTest(latch=latch):
                m, u = receiver(latch)
                data = b"abcd" * 136
                u.receive(data, 9600)
                token = m.export_state()
                other, _ = receiver(not latch)
                with self.assertRaisesRegex(ValueError, "incompatible machine state"):
                    other.import_state(token)
                for _ in range(2):
                    m.import_state(token)
                    self.assertEqual(m.run(8).reason, "idle")
                    self.assertEqual(m.dma_read(0x400, 544), data)
                    self.assertEqual((u.wp, u.read(0, 4)), (544, 0x4029))
                    u.write(0, 4, 0xA9)
                    self.assertEqual((u.wp, u.read(0, 4)), (0, 0x4029))
                    u.write(0, 4, 0x1029)
                    u.write(0x1c, 4, 0x400)
                    self.assertEqual((u.read(0x28, 4), u.read(0, 4)), (544, 0x29))
                    u.write(0, 4, 0xA9)
                    self.assertEqual(u.read(0x28, 4), 0 if latch else 544)
                    self.assertEqual((u.wp, u.read(0, 4)), (0, 0x29))
                    u.receive(b"xy", 9600)
                    self.assertEqual(m.run(8).reason, "idle")
                    self.assertEqual(m.dma_read(0x400, 2), b"xy")
                    self.assertEqual((u.wp, u.read(0, 4)), (2, 0x829))
                    u.write(0, 4, 0x4A9)
                    self.assertEqual((u.wp, u.read(0x28, 4), u.read(0, 4), u.lost), (0, 2, 0x29, 0))

    def test_queue_order_rate_and_rearm(self):
        m, u = rig()
        m.core.pc = 2
        m.core.set_reg("ipmask", 7)
        u.receive(b"a", 100)
        u.receive(b"!", 90)
        u.receive(b"bcde", 100, delay=3)
        self.assertEqual(u.next_event(), 43)
        m.run(45)
        self.assertEqual((u.wp, u.lost), (1, 0))
        token = m.snapshot()
        for _ in range(2):
            m.restore(token)
            m.run_batches(125)
            self.assertEqual((u.wp, u.lost, u.read(0x28, 4)), (4, 2, 4))
            self.assertEqual(m.dma_read(0x600, 4), b"abcd")
            self.assertEqual(u.read(0, 4) & 0x4800, 0x4800)
            u.write(0, 4, 0x1480)
            self.assertEqual((u.wp, u.read(0x28, 4), u.read(0, 4)), (0, 4, 0))
            u.receive(b"?", 100)
            m.run(44)
            self.assertEqual(u.lost, 3)

    def test_fifo_and_observer_error(self):
        m, u = rig()
        m.core.set_reg("ipmask", 7)
        u.receive(b"ab", 100)
        u.receive(b"c", 100)
        m.run_batches(83)
        self.assertEqual(u.wp, 0)
        m.run_batches(1)
        self.assertEqual(m.dma_read(0x600, 3), b"abc")
        m.core.pc = 0
        u.on_send = lambda data, baud: m.run(1)
        self.assertEqual(m.run_batches(1).reason, "fault")
        self.assertIsInstance(m.core.mmio_error, ValueError)
        u.on_send = lambda data, baud: m.core.request_stop()
        self.assertEqual(m.run_batches(1).reason, "fault")
        self.assertEqual(m.run_batches(1).reason, "stop")
        u.on_send = None
        self.assertEqual(m.run_batches(1).steps, 1)

    def test_invalid_inputs_and_retry(self):
        m, u = rig()
        for args in ((b"", 100), (b"a", 0), (b"a", 100, -1), (b"a", 100, 2**64),
                     (b"a", 1.5), (b"a" * (2**20 + 1), 100)):
            self.assertRaises(ValueError, u.receive, *args)
        self.assertIsNone(u.next_event())
        u.write(0x1c, 4, 0x7ff)
        u.receive(b"ab", 100)
        m.core.pc = 2
        with self.assertRaises(ValueError):
            m.run_batches(100)
        self.assertEqual((m.now, u.wp, u.next_event(), m.dma_read(0x7ff, 1)), (83, 0, 83, b"\0"))
        u.write(0x1c, 4, 0x600)
        m.run_batches(1)
        self.assertEqual(m.dma_read(0x600, 2), b"ab")
