import unittest

from examples.mini import demo, NATIVE
from pi32v2_emu import Mini
from pi32v2_emu.encoding import enc
from pi32v2_emu.mini import CS_LCD, KEYS


def board(**kwargs):
    return Mini(enc("idle"), base=0x400000, **kwargs)


def clock(bus, *values):
    for value in values:
        bus.write(8, 4, value)
    return bus.read(8, 4)


class BoardTests(unittest.TestCase):
    def test_guest(self):
        self.assertEqual(demo().lcd.frame, demo(NATIVE).lcd.frame)

    def test_validation(self):
        m = board()
        for key in ("PTT", "up", "", None, []):
            for level in (True, False):
                self.assertRaises(ValueError, m.set_key, key, level)
        for n in (-1, 0, 0.1, True, 1 << 64):
            self.assertRaises(ValueError, m.press, "UP", n)
        self.assertRaises(ValueError, m.set_key, "UP", 1)
        self.assertRaises(ValueError, board, battery=1024)
        self.assertRaises(ValueError, board, history=-1)
        self.assertRaises(ValueError, board, native=("gpio",))
        self.assertRaises(ValueError, m.receive, rssi=512, status=0)
        self.assertRaises(ValueError, m.receive, rssi=100, status=-1)
        self.assertRaises(ValueError, m.gpio.watch, -1, print)
        self.assertRaises(ValueError, m.gpio.level, 64)
        self.assertEqual((m.now, m.keypad.pressed, m.rf.rssi), (0, set(), 0))

    def test_matrix(self):
        m = board()
        g = m.gpio
        g.write(0x88, 4, 0x3C)
        for row, names in enumerate(("SK1 A/B SK2 V/M", "EXIT DOWN UP MENU",
                                     "# 9 8 7", "0 6 5 4", "* 3 2 1")):
            for col, name in enumerate(names.split()):
                g.write(0, 4, 0x3C8)
                m.set_key(name, True)
                bit = 4 << col
                self.assertEqual(bool(g.read(0x84, 4) & bit), row != 0)
                if row:
                    g.write(0, 4, 0x3C8 ^ (32 << row))
                self.assertEqual(g.read(0x84, 4) & 0x3C, 0x3C ^ bit)
                m.set_key(name, False)
        self.assertEqual(len(KEYS), 20)

    def test_timed(self):
        m = board(history=2)
        m.gpio.write(0x88, 4, 16)
        self.assertEqual(m.press("UP", 120).reason, "time")
        self.assertEqual(list(m.events), [(0, 36, 0), (120, 36, 1)])
        self.assertFalse(m.keypad.pressed)

    def test_edges(self):
        m = board(history=2)
        g = m.gpio
        edges = []
        g.watch(0, edges.append)
        for value in (9, 9, 8):
            g.write(0, 4, value)
        self.assertEqual(edges, [1, 0])
        self.assertEqual(list(m.events), [(0, 0, 1), (0, 0, 0)])
        g.write(8, 4, 1)
        g.write(20, 4, 1)
        g.write(16, 4, 1)
        self.assertEqual(edges, [1, 0, 1, 0, 1])

    def test_nor(self):
        m = board()
        for bus, flash, port in ((m.spi0, m.int_flash, 192), (m.spi1, m.ext_flash, 0)):
            def tx(*values):
                m.gpio.write(port, 4, 0)
                result = clock(bus, *values)
                m.gpio.write(port, 4, 8)
                return result

            clock(bus, 6, 2, 0, 0, 0, 1)
            tx(2, 0, 0, 0, 1)
            self.assertEqual(tx(3, 0, 0, 0, 0), 255)
            self.assertFalse(flash.writes)
            tx(6)
            self.assertEqual(tx(5, 0), 2)
            tx(2, 0, 0, 255, 0x55, 0xF3)
            self.assertEqual(tx(3, 0, 0, 255, 0), 0x55)
            tx(6)
            tx(2, 0, 0, 0, 0x3F)
            self.assertEqual(tx(3, 0, 0, 0, 0), 0x33)
            tx(6)
            tx(32, 0, 0, 1)
            self.assertEqual(flash.data[:4096], b"\xff" * 4096)
            self.assertEqual(flash.writes, [(2, 0, 256), (2, 0, 1), (32, 0, 4096)])
        self.assertFalse(m.lcd.commands)

    def test_spi_dma(self):
        m = board()
        bus = m.spi1
        bus.write(0, 4, bus.RX)
        bus.write(12, 4, 0x2FFFF)
        for n in (2, 0xFFFFFFFF):
            self.assertRaises(ValueError, bus.write, 16, 4, n)
        self.assertEqual(bus.bytes, 0)
        bus.write(16, 4, 1)
        self.assertEqual(m.dma_read(0x2FFFF, 1), b"\xff")
        self.assertTrue(bus.con & bus.DONE)

    def test_panel(self):
        m = board()
        lcd, bus = m.lcd, m.spi1
        clock(bus, 44)
        self.assertFalse(lcd.commands)
        m.gpio.write(64, 4, 0)
        for cmd, values in ((42, [0, 34, 0, 35]), (43, [0, 4, 0, 5]), (44, [0xF8])):
            lcd.dc(0)
            clock(bus, cmd)
            lcd.dc(1)
            clock(bus, *values)
        saved = m.snapshot()
        for _ in range(2):
            m.restore(saved)
            clock(bus, 0, 0x12, 0x34, 0xAB, 0xCD)
            m.gpio.write(64, 4, 32)
            clock(bus, 255, 255)
            self.assertEqual(lcd.region(2, 4, 2, 2), (0xF800, 0x1234, 0xABCD, 0))
            self.assertEqual(lcd.rgb()[4][6:9], b"\xff\0\0")
            self.assertTrue(lcd.png().startswith(b"\x89PNG"))
            self.assertFalse(m.ext_flash.log)
        self.assertRaises(ValueError, lcd.pixel, -1, 2)
        self.assertRaises(ValueError, lcd.region, 127, 0, 2, 1)

    def test_snapshot(self):
        m = board(native=NATIVE, history=10)
        m.set_battery(777)
        m.set_key("9", True)
        m.receive(rssi=150, status=2)
        m.gpio.write(0, 4, 0)
        clock(m.spi1, 6)
        m.gpio.write(0, 4, 8)
        m.gpio.write(0, 4, 0)
        clock(m.spi1, 2, 0, 0, 0, 33)
        saved = m.snapshot()
        calls = []
        m.gpio.watch(3, calls.append)
        for _ in range(2):
            m.restore(saved)
            self.assertEqual(len(calls), _)
            self.assertEqual(m.ext_flash.data[0], 255)
            self.assertEqual(m.keypad.pressed, {"9"})
            self.assertEqual(m.rf.value(0x67), 150)
            m.adc.write(0, 4, 6 << 8)
            self.assertEqual(m.adc.read(4, 4), 777)
            m.gpio.write(0, 4, 8)
            self.assertEqual(m.ext_flash.data[0], 33)
            m.set_key("9", False)
            m.set_battery(0)
            m.receive(rssi=0, status=0)
        m.lcd.x_offset = 0
        self.assertRaises(ValueError, m.restore, saved)
        m.lcd.x_offset = 32
        m.native = frozenset()
        self.assertRaises(ValueError, m.restore, saved)
        self.assertEqual(m.ext_flash.data[0], 33)
        self.assertRaises(ValueError, board().restore, saved)

    def test_rf_bus(self):
        m = board()
        g = m.gpio

        def send(bits):
            for bit in bits:
                g.write(128, 4, int(bit))
                g.write(0, 4, 8)
                g.write(0, 4, 1032)

        m.receive(rssi=305, status=2)
        send("11100111")
        g.write(136, 4, 1)
        result = 0
        for _ in range(16):
            send("0")
            result = 2 * result + g.level(32)
        self.assertEqual(result, 305)
        g.write(128, 4, 2)
        g.write(136, 4, 0)
        send("00110000")
        saved = m.snapshot()
        send("1100000111111110")
        self.assertEqual(m.rf.tx_writes, 1)
        m.restore(saved)
        send("0000000000000010")
        self.assertEqual(m.rf.writes, [(48, 2)])
        self.assertEqual(m.rf.tx_writes, 0)


def partial(native):
    m = board(native=native, history=7)
    m.set_key("9", True)
    m.receive(rssi=150, status=2)
    m.gpio.write(0, 4, 0)
    clock(m.spi1, 6)
    m.gpio.write(0, 4, 8)
    m.gpio.write(0, 4, 0)
    clock(m.spi1, 2, 0, 0, 0, 44)
    m.lcd.cs(0)
    m.lcd.dc(0)
    m.lcd.xfer(0x2c)
    m.lcd.dc(1)
    m.lcd.xfer(0x12)
    m.rf.cs(0)
    m.rf.clk(1)
    m.uarts[1].write(12, 4, 65)
    m.dma_write(0, b"ram!")
    m.core_regs.write(0xf4, 4, 10)
    m.core_regs.write(0xec, 4, 1)
    m.run(10, until=4)
    return m


def finish(m):
    m.gpio.write(0, 4, 8)
    m.lcd.xfer(0x34)
    m.rf.clk(1)
    m.uarts[1].write(12, 4, 66)
    m.run(10, until=11)
    return m.export_state()


class BoardTransfer(unittest.TestCase):
    def test_partial_transactions(self):
        for native in ((), NATIVE):
            src = partial(native)
            state = src.export_state()
            expected = finish(src)
            dst = board(native=native, history=7)
            events = []
            dst.ext_flash.on_write = lambda *args: events.append(args)
            for i in range(2):
                dst.import_state(state)
                self.assertEqual(dst.export_state(), state)
                self.assertEqual(len(events), i)
                self.assertEqual(finish(dst), expected)
                self.assertEqual(len(events), i + 1)
                self.assertEqual(dst.ext_flash.data[0], 44)
                self.assertEqual(dst.lcd.pixel(0, 0), 0x1234)
                self.assertEqual(dst.uarts[1].tx, b"AB")
                self.assertEqual(dst.keypad.pressed, {"9"})
                self.assertEqual(len(dst.rf.bits), 2)
                self.assertEqual(dst.now, 11)

    def test_configuration(self):
        state = partial(NATIVE).export_state()
        for different in (board(history=7), board(native=NATIVE, history=8)):
            before = different.export_state()
            self.assertRaises(ValueError, different.import_state, state)
            self.assertEqual(different.export_state(), before)
        dst = board(native=NATIVE, history=7)
        for field in ("schema", "jedec"):
            prior = getattr(dst.ext_flash, field, 1)
            setattr(dst.ext_flash, field, 99)
            self.assertRaises(ValueError, dst.import_state, state)
            setattr(dst.ext_flash, field, prior)
        dst.gpio.parts.reverse()
        self.assertRaises(ValueError, dst.import_state, state)

    def test_fresh_interpreter(self):
        import marshal
        import subprocess
        import sys
        from pathlib import Path

        # Both ends are this test. The pipe only carries locally produced data.
        code = """
import marshal, sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path[:0] = [str(root), str(root / 'tests')]
from test_mini import board, finish, NATIVE
from examples.machine import timer_guest
m = board(native=NATIVE, history=7)
t = timer_guest()
a, b = marshal.load(sys.stdin.buffer)
m.import_state(a)
t.import_state(b)
t.run(2)
marshal.dump((finish(m), t.export_state()), sys.stdout.buffer)
"""
        from examples.machine import timer_guest
        src = partial(NATIVE)
        timer = timer_guest()
        timer.run(10, until=11)
        data = marshal.dumps((src.export_state(), timer.export_state()))
        out = subprocess.check_output([sys.executable, "-I", "-c", code, str(Path(__file__).resolve().parents[1])],
                                      input=data)
        timer.run(2)
        self.assertEqual(marshal.loads(out), (finish(src), timer.export_state()))
