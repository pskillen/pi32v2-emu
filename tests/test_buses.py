"""Composed buses with caller-selected timing, wiring and local policies."""
import unittest

from pi32v2_emu import AC695N, Machine
from pi32v2_emu.ac695n import VIRT
from pi32v2_emu.buses import JlGpio, JlSpi, Lcd, SpiNor
from pi32v2_emu.encoding import enc
from pi32v2_emu.mini import Keypad, RfChip, REG_RSSI, REG_STATUS


def command(slave, *data):
    slave.cs(0)
    reply = bytes(slave.xfer(b) for b in data)
    slave.cs(1)
    return reply


def memory():
    return bytearray([255]) * 65536


def panel(lcd, cmd, data):
    lcd.dc(0)
    lcd.xfer(cmd)
    lcd.dc(1)
    for byte in data:
        lcd.xfer(byte)


class Pins(unittest.TestCase):
    def test_edge_order_and_sampling(self):
        for local in (False, True):
            gpio = JlGpio(port_edges=local)
            keys = Keypad(gpio, rows=(4, None), cols=(18, 19), keys={"X": (0, 0), "Y": (1, 1)})
            gpio.write(72, 4, 12)
            events = []
            for pin in (4, 1, 1, 18, 19):
                gpio.watch(pin, lambda level, p=pin: events.append((p, level)))
            gpio.write(1, 1, 0x10012)
            self.assertEqual(gpio.read(0, 2), 18)
            high = [(1, 1), (1, 1), (4, 1)] if local else [(4, 1), (1, 1), (1, 1)]
            self.assertEqual(events, high)
            events.clear()
            keys.down("X")
            keys.down("Y")
            self.assertEqual(gpio.read(69, 1), 4)
            for v in (2, 2, 18):
                gpio.write(0, 2, v)
                self.assertEqual(gpio.read(68, 4), 4 if v == 18 else 0)
            keys.up("X")
            self.assertEqual(keys.pressed, {"Y"})
            keys.up()
            self.assertEqual(gpio.read(68, 4), 12)
            self.assertEqual(events, [(4, 0), (4, 1)] if local else
                             [(19, 0), (4, 0), (18, 0), (4, 1), (18, 1), (19, 1)])

    def test_late_watcher_and_input_order(self):
        gpio = JlGpio(ports=2, port_edges=True)
        events = []

        def first(level):
            events.append(("first", level))
            if level:
                gpio.watch(17, lambda v: events.append(("late", v)))

        gpio.watch(19, lambda v: events.append(("last", v)))
        gpio.watch(16, first)
        gpio.write(64, 4, 11)
        self.assertEqual(events, [("first", 1), ("last", 1)])
        gpio.write(64, 4, 0)
        self.assertEqual(events[2:], [("first", 0), ("late", 0), ("last", 0)])
        calls = []
        gpio.write(8, 4, 0xffff)
        for p in reversed(range(16)):
            gpio.sources[p] = lambda p=p: calls.append(p) or p % 2
        self.assertEqual(gpio.read(4, 4), 0xaaaa)
        self.assertEqual(calls, list(range(16)))
        self.assertRaises(ValueError, gpio.read, 132, 4)
        self.assertRaises(ValueError, gpio.watch, 32, calls.append)
        self.assertRaises(ValueError, gpio.level, True)

    def test_bad_config(self):
        g = JlGpio()
        for args in (dict(cols=(6,)), dict(rows=(64,)), dict(keys={"A": (0, -1)})):
            self.assertRaises(ValueError, Keypad, g, **args)
        self.assertFalse(g.parts or g.sources)
        self.assertRaises(ValueError, JlGpio, port_edges=1)
        self.assertRaises(ValueError, JlSpi, bulk=None)
        self.assertRaises(ValueError, JlSpi, rx_transform=bytes)
        self.assertRaises(ValueError, JlSpi, transform_id="v1")
        self.assertRaises(ValueError, SpiNor, memory(), 1, guard_id="v1")
        self.assertRaises(ValueError, RfChip, g, read_policy=print, policy_id="")
        self.assertRaises(ValueError, Lcd, first_col=-1)
        self.assertRaises(ValueError, Lcd, first_col=160)

    def test_scripted_input(self):
        signal = []
        calls = []

        def policy(chip, reg, default):
            calls.append(reg)
            if signal and reg == REG_STATUS:
                return default | 8
            if signal and reg == REG_RSSI:
                return (default & ~511) | signal[0]
            return default

        rf = RfChip(JlGpio(), idle={22: 9}, read_policy=policy, policy_id="script-1")
        rf.rssi, rf.status, rf.regs[REG_RSSI] = 7, 4, 0xE000
        for expected in ((4, 0xE007), (12, 0xE100)):
            self.assertEqual((rf.value(REG_STATUS), rf.value(REG_RSSI)), expected)
            signal.append(256)
        self.assertEqual(rf.value(22), 9)
        rf.regs[22] = 1
        self.assertEqual(rf.value(22), 1)
        self.assertEqual(calls, [REG_STATUS, REG_RSSI] * 2 + [22, 22])
        signal[0] = 65536
        self.assertRaises(ValueError, rf.value, REG_RSSI)


class Storage(unittest.TestCase):
    def test_program_timing(self):
        for streaming in (False, True):
            data = memory()
            events = []

            def observe(*args):
                events.append((args, n.writes[-1], n.wel, n.selected, data[0]))

            n = SpiNor(data, 1, streaming=streaming, on_write=observe, guard_id="watch-1")
            command(n, 2, 0, 0, 0, 0)
            command(n, 6)
            command(n, 2, 0, 0)
            self.assertFalse(n.wel or events)
            command(n, 6)
            n.cs(0)
            for b in (2, 0, 0, 255, 0xA5, 0x57):
                n.xfer(b)
            self.assertEqual((data[255], data[0]), (165, 87) if streaming else (255, 255))
            self.assertFalse(events or n.writes)
            # A fresh controller on the same backing discards any open command.
            fresh = SpiNor(data, 1, streaming=streaming)
            self.assertEqual(command(fresh, 3, 0, 0, 0, 0)[-1], 87 if streaming else 255)
            self.assertFalse(fresh.wel or fresh.writes)
            n.cs(1)
            n.cs(1)
            self.assertEqual(events, [((2, 0, 256), (2, 0, 256), 1, True, 87)])
            command(n, 6)
            command(n, 2, 0, 0, 0, 0xF0)
            self.assertEqual(data[0], 0x50)
            for op, size in ((129, 256), (32, 4096), (82, 32768), (216, 65536), (199, 65536)):
                data[0] = 0
                command(n, 6)
                command(n, op, 0, 0, 7)
                self.assertEqual((n.wel, data[0], events[-1][0]), (0, 255, (op, 0, size)))
            command(n, 0xB9)
            command(n, 0xD2)
            self.assertEqual(n.unknown, {210: 1} if streaming else {185: 1, 210: 1})

    def test_panel_fragments(self):
        fast, slow = Lcd(first_col=0), Lcd(first_col=0)
        for lcd in (fast, slow):
            lcd.cs(0)
            panel(lcd, 44, bytes(64))
        fast.xfer_many(b"\xab\xcd")
        slow.xfer(171)
        slow.xfer(205)
        self.assertEqual(fast.pixel(0, 0), 0xABCD)
        for cols in ((32, 34), (31, 160), (36, 34)):
            for lcd in (fast, slow):
                panel(lcd, 42, (0, cols[0], 0, cols[1]))
                panel(lcd, 43, (0, 126, 0, 129))
                panel(lcd, 44, ())
            for data in (b"\x20", b"", b"\0", b"\x12", bytes(range(255)) * 5, b"\x81"):
                fast.xfer_many(data)
                for b in data:
                    slow.xfer(b)
                self.assertEqual(fast.save(), slow.save())
                for lcd in (fast, slow):
                    lcd.cs(1)
                    lcd.xfer_many(b"ignored")
                    lcd.cs(0)
        fast.dc(0)
        fast.xfer_many(b"\x2a")
        fast.dc(1)
        fast.xfer_many(bytes.fromhex("0021002377"))
        self.assertEqual((fast.hi, fast.cols, len(fast.params)), (None, (33, 35), 4))
        self.assertEqual(fast.png(), slow.png())


class Dma(unittest.TestCase):
    def test_single_and_multiple(self):
        events = []

        class Sink:
            selected = True

            def __init__(self, reply):
                self.reply = reply

            def xfer(self, b):
                events.append((self.reply, b))
                return self.reply

            def xfer_many(self, data):
                events.append(data)

        for bulk in (False, True):
            m = Machine()
            m.map_ram(0, 32)
            m.dma_write(0, b"ab")
            a, b = Sink(0xA6), Sink(0xE3)
            s = m.add_device(32, 32, JlSpi([a, b], bulk=bulk))
            events.clear()
            s.write(16, 4, 2)
            self.assertEqual(events, [(166, 97), (227, 97), (166, 98), (227, 98)])
            s.write(0, 4, s.RX | s.CLR)
            s.write(16, 4, 2)
            self.assertEqual(m.dma_read(0, 2), b"\xa2\xa2")
            s.write(0, 4, s.CLR)
            b.selected = False
            events.clear()
            s.write(16, 4, 2)
            self.assertEqual(events, [b"\xa2\xa2"] if bulk else [(166, 162)] * 2)
            self.assertEqual((s.bytes, s.con, s.cnt, m.now), (6, s.DONE, 2, 0))

    def test_transform_and_preflight(self):
        for native in ((), ("mmu",)):
            calls = []

            def reverse(data):
                calls.append(data)
                return data[::-1]

            m = AC695N(enc("nop"), base=0x400000, native=native, mmu_dma=True)
            n = SpiNor(memory(), 0xABCD12)
            s = m.add_device(0x500000, 32, JlSpi([n], rx_transform=reverse, transform_id="reverse"))
            n.cs(0)
            s.write(8, 1, 0x9F)
            s.write(0, 4, s.CLR | s.RX)
            s.write(12, 4, VIRT + 126)
            s.write(16, 4, 0)
            self.assertEqual((s.con, calls, s.bytes), (s.RX | s.DONE, [], 1))
            s.write(0, 4, s.CLR | s.RX)
            m.mmu_regs.write(4, 4, 256)
            m.dma_write(256, bytes.fromhex("04200000"))
            before = m.export_state()
            for bad in (4, 1 << 21):
                self.assertRaises(ValueError, s.write, 16, 4, bad)
                self.assertEqual(m.export_state(), before)
            self.assertFalse(calls)
            m.dma_write(258, bytes.fromhex("0620"))
            s.write(16, 4, 4)
            self.assertEqual(calls, [b"\xab\xcd\x12\xff"])
            self.assertEqual(m.dma_read(VIRT + 126, 4), calls[0][::-1])

    def test_transform_failure(self):
        for bad in (lambda b: b[:-1], lambda b: bytearray(b), lambda b: b + b, lambda b: int(b)):
            m = Machine()
            m.map_ram(0, 8)
            s = m.add_device(16, 32, JlSpi(rx_transform=bad, transform_id="invalid"))
            s.write(0, 4, s.RX)
            self.assertRaises(ValueError, s.write, 16, 4, 4)
            self.assertEqual((m.dma_read(0, 4), s.bytes, s.cnt, s.con), (bytes(4), 4, 4, s.RX))


def compose(events, *, port_edges=True, bulk=True, streaming=True, first_col=0, column=18,
            transform="reverse", policy="sample", guard="writes", role="select"):
    m = Machine()
    m.map_ram(0, 64)
    g = m.add_device(256, 256, JlGpio(port_edges=port_edges))
    m.keys = Keypad(g, rows=(None,), cols=(column,), keys={"K": (0, 0)})

    def sample(chip, reg, default):
        events.append(("read", reg))
        return default | 0x500

    def reverse(data):
        events.append(("rx", data))
        return data[::-1]

    m.rf = RfChip(g, read_policy=sample, policy_id=policy)
    m.flash = SpiNor(memory(), 0x123456, streaming=streaming, guard_id=guard,
                     on_write=lambda *args: events.append(args))
    m.lcd = Lcd(first_col=first_col)
    m.bus = m.add_device(512, 32, JlSpi([m.flash, m.lcd], bulk=bulk, rx_transform=reverse, transform_id=transform))
    g.write(0, 4, 8)
    g.watch(3, m.flash.cs, role=role)
    g.watch(3, lambda level: events.append(("cs", level)))
    m.gpio = g
    return m


def shift(g, bits):
    value = 0
    for bit in bits:
        g.write(128, 4, int(bit))
        g.write(0, 4, 8)
        g.write(0, 4, 1032)
        value = 2 * value + g.level(32)
    return value


class Replay(unittest.TestCase):
    def test_partial(self):
        src = compose([])
        src.keys.down("K")
        src.rf.rssi = 0x23
        src.gpio.write(128, 4, 2)
        shift(src.gpio, "11100111")
        src.gpio.write(136, 4, 1)
        high = shift(src.gpio, "0000")
        src.lcd.cs(0)
        panel(src.lcd, 42, (0, 32, 0, 32))
        panel(src.lcd, 44, (0x81,))
        src.lcd.cs(1)
        command(src.flash, 6)
        src.gpio.write(0, 4, 0)
        for b in (2, 0, 0, 0, 88):
            src.bus.write(8, 4, b)
        state = src.export_state()
        events = []
        dst = compose(events)
        for m in (src, dst, dst):
            events.clear()
            m.import_state(state)
            self.assertEqual(events, [])
            self.assertEqual(m.keys.pressed, {"K"})
            self.assertEqual(m.flash.data[0], 88)
            m.bus.write(8, 4, 89)
            m.gpio.write(0, 4, 8)
            self.assertEqual(high << 12 | shift(m.gpio, "0" * 12), 0x523)
            self.assertEqual((m.rf.reads, m.rf.tx_writes), (1, 0))
            m.gpio.write(128, 4, 2)
            m.gpio.write(136, 4, 0)
            shift(m.gpio, "10001100")
            m.gpio.write(0, 4, 0)
            for b in (3, 0, 0, 0):
                m.bus.write(8, 4, b)
            m.bus.write(0, 4, m.bus.RX)
            m.bus.write(16, 4, 2)
            self.assertEqual(m.dma_read(0, 2), b"YX")
            m.lcd.cs(0)
            m.lcd.xfer_many(b"\x24")
            self.assertEqual(m.lcd.pixel(0, 0), 0x8124)
            if m is src:
                expected = m.export_state()
            else:
                self.assertEqual(events, [(2, 0, 2), ("cs", 1), ("read", 12), ("cs", 0), ("rx", b"XY")])
                self.assertEqual(m.export_state(), expected)

    def test_mismatch(self):
        state = compose([]).export_state()
        for name, value in dict(port_edges=False, streaming=False, first_col=1, column=19,
                                bulk=False, transform="other", policy="other", guard="other", role=None).items():
            with self.subTest(name=name):
                target = compose([], **{name: value})
                before = target.export_state()
                self.assertRaises(ValueError, target.import_state, state)
                self.assertEqual(target.export_state(), before)


STORE = enc("st.w", b=0, d=1, n=0)


def wiring(drive_first, passive=None, local=True):
    m = Machine()
    m.map_rom(0, STORE)
    g = m.add_device(256, 256, JlGpio(port_edges=local))
    g.write(128, 4, 2)

    def drive(_):
        g.write(128, 4, 1)

    if passive is not None:
        g.watch(10, passive.append)
    if drive_first:
        g.watch(10, drive, role="drive-data")
    rf = RfChip(g)
    if not drive_first:
        g.watch(10, drive, role="drive-data")
    g.write(128, 4, 0)
    m.core.set_reg(0, 256)
    m.core.set_reg(1, 1024)
    return m, rf


def storage(guard, *, local=True, streaming=True):
    m = Machine()
    m.map_rom(0, STORE * 2)
    g = m.add_device(256, 256, JlGpio(port_edges=local))
    g.write(0, 4, 8)
    n = SpiNor(memory(), 1, streaming=streaming, on_write=guard, guard_id="guard")
    g.watch(3, n.cs, role="select")
    s = m.add_device(512, 32, JlSpi([n]))
    m.core.set_reg(0, 256)
    m.core.set_reg(1, 8)
    return m, g, n, s


class CallbackOrder(unittest.TestCase):
    def test_rf_interleaving(self):
        for local in (True, False):
            source, rf = wiring(True, local=local)
            state = source.export_state()
            other, wrong = wiring(False, local=local)
            other.core.set_reg(1, 99)
            before = other.export_state()
            self.assertRaises(ValueError, other.import_state, state)
            self.assertEqual(other.export_state(), before)
            self.assertFalse(wrong.bits)
            events = []
            dst, chip = wiring(True, events, local)
            dst.import_state(state)
            self.assertEqual(events, [])
            for m, part in ((source, rf), (dst, chip)):
                self.assertEqual(m.run_batches(1).steps, 1)
                self.assertEqual(part.bits, [1])
            self.assertEqual(events, [1])
            self.assertEqual(source.export_state(), dst.export_state())

    def test_passive_pin_order(self):
        # An earlier passive registration can move the clock ahead of CS
        # in global mode. In port mode it cannot affect dispatch order.
        for local in (False, True):
            source, _ = wiring(False, local=local)
            target, _ = wiring(False, [], local)
            state = source.export_state()
            if local:
                target.import_state(state)
            else:
                self.assertRaises(ValueError, target.import_state, state)

    def test_required_roles(self):
        g = JlGpio()
        RfChip(g)
        RfChip(g)
        self.assertEqual(len(set(g.roles)), 4)
        g.watch(3, print, role="select")
        before = g.config()
        for invalid in ("", 2, "select"):
            self.assertRaises(ValueError, g.watch, 3, print, role=invalid)
        self.assertEqual(g.config(), before)

    def test_guard_reentry(self):
        for local in (True, False):
            for streaming in (True, False):
                reports = []

                def guard(*args):
                    reports.append((args, n.writes[-1], n.wel, n.selected, n.data[0]))
                    m.run_batches(1)

                m, g, n, s = storage(guard, local=local, streaming=streaming)
                g.write(0, 4, 0)
                s.write(8, 4, 6)
                g.write(0, 4, 8)
                g.write(0, 4, 0)
                for b in (2, 0, 0, 0, 85):
                    s.write(8, 4, b)
                result = m.run_batches(1)
                self.assertEqual((result.reason, result.steps), ("fault", 0))
                self.assertIsInstance(m.core.mmio_error, ValueError)
                self.assertEqual(reports, [((2, 0, 1), (2, 0, 1), 1, True, 85)])
                self.assertEqual((g.level(3), n.selected, n.wel, n.cmd), (1, False, 0, []))
                self.assertEqual(n.log, [(6, None, 1), (2, 0, 5)])
                saved = m.export_state()
                clone = storage(guard, local=local, streaming=streaming)
                clone[0].import_state(saved)
                self.assertEqual(clone[0].export_state(), saved)
                for target, _, flash, bus in ((m, g, n, s), clone):
                    bus.write(8, 4, 51)
                    self.assertEqual((bus.buf, flash.data[:2], flash.cmd), (255, b"\x55\xff", []))
                    self.assertEqual(target.run_batches(1).steps, 1)
                self.assertEqual(len(reports), 1)
                self.assertEqual(m.export_state(), clone[0].export_state())

    def test_simultaneous_release(self):
        for local in (True, False):
            for op in (2, 0x20, 0xC7):
                g = JlGpio(port_edges=local)
                g.write(0, 4, 3)
                events, chips = [], {}
                errors = [RuntimeError("zero"), ValueError("one")]
                for pin in (1, 0):
                    def guard(*args, index=pin):
                        events.append((index, args, chips[index].wel, chips[index].data[0]))
                        raise errors[index]

                    n = chips[pin] = SpiNor(memory(), 1, streaming=True, on_write=guard, guard_id="reject")
                    g.watch(pin, n.cs, role="select")
                    g.watch(pin, lambda level, index=pin: events.append((index, level)))
                    command(n, 6)
                    n.data[0] = 0xF0
                g.write(0, 4, 0)
                events.clear()
                for n in chips.values():
                    for b in (op, 0, 0, 0, 85):
                        n.xfer(b)
                order = (0, 1) if local else (1, 0)
                with self.assertRaises(Exception) as failure:
                    g.write(0, 4, 3)
                self.assertIs(failure.exception, errors[order[0]])
                end = {2: 1, 32: 4096, 199: 65536}[op]
                expected = []
                for pin in order:
                    n = chips[pin]
                    expected.extend([(pin, (op, 0, end), 1, 80 if op == 2 else 255), (pin, 1)])
                    self.assertEqual((g.level(pin), n.selected, n.wel, n.cmd), (1, False, 0, []))
                    self.assertEqual(n.writes, [(op, 0, end)])
                self.assertEqual(events, expected)

    def test_guard_stop(self):
        m, g, n, s = storage(lambda *args: m.core.request_stop())
        command(n, 6)
        g.write(0, 4, 0)
        for b in (2, 0, 0, 0, 99):
            s.write(8, 4, b)
        result = m.run_batches(2)
        self.assertEqual((result.reason, result.steps), ("fault", 0))
        self.assertIn("stop requested by the memory callback", m.core.error)
        self.assertIsNone(m.core.mmio_error)
        self.assertEqual((n.selected, n.wel, n.cmd, n.data[0]), (False, 0, [], 99))
        self.assertEqual(m.run_batches(1).reason, "stop")
        self.assertEqual(m.run_batches(1).steps, 1)
