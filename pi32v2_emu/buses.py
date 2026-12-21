"""Synchronous GPIO, SPI and in-memory slaves."""
from bisect import insort
from contextlib import contextmanager

from .machine import Device, _component


def _policy_id(fn, identity):
    if fn is None and identity is None:
        return None
    if not callable(fn) or type(identity) is not str or not identity:
        raise ValueError("expected a callable and a non-empty policy ID")
    return identity


class JlGpio(Device):
    """16 pins per port. A set direction bit means input."""

    name = "gpio"
    OUT, IN, DIR, PU, PD = 0x0, 0x4, 0x8, 0x10, 0x14

    def __init__(self, ports=4, *, port_edges=False):
        if type(port_edges) is not bool:
            raise ValueError("expected boolean port_edges")
        self.port_edges = port_edges
        self.regs = [[0] * 16 for _ in range(ports)]
        self.inputs = {}
        self.events = []
        self.watchers = {}
        self._port_pins = [[] for _ in self.regs]
        self.roles = []
        self.parts = []                  # pin-driven models (keypad, RF chip) whose state snapshots carry
        self.sources = {}                # input pin -> fn() giving its level now, or None (keypad matrix)

    def config(self):
        parts = tuple(_component(p) if hasattr(p, "config") else type(p) for p in self.parts)
        # In global mode even a passive observer can establish a pin's
        # position before the first stateful handler is registered there.
        required = {pin for pin, _ in self.roles}
        order = () if self.port_edges else tuple(p for p in self.watchers if p in required)
        return len(self.regs), getattr(self.events, "maxlen", None), parts, self.port_edges, tuple(self.roles), order

    def watch(self, pin, fn, *, role=None):
        if not callable(fn):
            raise ValueError("expected callable")
        self._watch(pin, fn, None if role is None else _policy_id(fn, role))

    def _watch(self, pin, fn, role):
        self.level(pin)
        if role is not None:
            entry = pin, role
            if entry in self.roles:
                raise ValueError("duplicate GPIO role on this pin")
            self.roles.append(entry)
        if pin not in self.watchers:
            insort(self._port_pins[pin >> 4], pin)
            self.watchers[pin] = []
        self.watchers[pin].append(fn)

    def level(self, pin):
        if type(pin) is not int or not 0 <= pin < 16 * len(self.regs):
            raise ValueError("invalid GPIO pin")
        return self._level(pin)

    def _level(self, pin):
        r = self.regs[pin >> 4]
        bit = 1 << (pin & 15)
        if not r[self.DIR >> 2] & bit:
            return int(bool(r[self.OUT >> 2] & bit))
        if pin in self.sources:
            v = self.sources[pin]()
            if v is not None:
                return v
        if pin in self.inputs:
            return self.inputs[pin]
        if r[self.PD >> 2] & bit and not r[self.PU >> 2] & bit:
            return 0
        return 1

    def read(self, off, size):
        port, reg = off // 0x40, (off % 0x40) & ~3
        if reg == self.IN:
            # Check the port once for this contiguous set of pins.
            if not 0 <= port < len(self.regs):
                raise ValueError("invalid GPIO pin")
            sample = self._level if type(self) is JlGpio else self.level
            return sum(sample(16 * port + b) << b for b in range(16))
        return self.regs[port][reg >> 2]

    def write(self, off, size, value):
        port, reg = off // 0x40, (off % 0x40) & ~3
        if self.port_edges and type(self) is JlGpio and 0 <= port < len(self.regs):
            # Registration validated these pins. Keep the before sample
            # independent of callbacks that register further observers.
            before = [(p, self._level(p)) for p in self._port_pins[port]]
            self.regs[port][reg >> 2] = value & 0xFFFF
            self._notify(before, self._level)
            return
        with self.changes(port):
            self.regs[port][reg >> 2] = value & 0xFFFF

    @contextmanager
    def changes(self, port=None):
        # A row write may change an input on a different port. Sample RF
        # data after the clock and select callbacks have driven the line.
        pins = self.watchers
        if self.port_edges:
            # External input changes are sampled on read. Only a register
            # write notifies observers, in pin order on the written port.
            pins = () if port is None else (p for p in range(port * 16, port * 16 + 16) if p in self.watchers)
        before = [(p, self.level(p)) for p in pins]
        yield
        self._notify(before, self.level)

    def _notify(self, before, sample):
        # The latch has changed for every pin. Complete all accepted
        # edges before reporting the first error to the caller.
        failure = None
        for p, was in before:
            new = sample(p)
            if new != was:
                for fn in tuple(self.watchers[p]):
                    try:
                        fn(new)
                    except BaseException as exc:
                        if failure is None:
                            failure = exc
        if failure is not None:
            raise failure

    def save(self):
        return [list(r) for r in self.regs], dict(self.inputs), [p.save() for p in self.parts], list(self.events)

    def load(self, state):
        regs, inputs, parts, events = state
        self.events.clear()
        self.events.extend(events)
        self.regs = [list(r) for r in regs]
        self.inputs = dict(inputs)
        for p, st in zip(self.parts, parts, strict=True):
            p.load(st)


class JlSpi(Device):
    """Synchronous byte and DMA transfers. Selected responses are ANDed."""

    name = "spi"
    DONE, CLR, RX = 1 << 15, 1 << 14, 1 << 12

    def __init__(self, slaves=(), *, bulk=False, rx_transform=None, transform_id=None):
        if type(bulk) is not bool:
            raise ValueError("expected boolean bulk")
        self.bulk = bulk
        self.rx_transform = rx_transform
        self.transform_id = _policy_id(rx_transform, transform_id)
        self.slaves = list(slaves)
        self.con = self.baud = self.buf = self.adr = self.cnt = 0
        self.bytes = 0                       # bytes clocked, for tests and logs

    def config(self):
        return tuple(map(_component, self.slaves)), self.bulk, _policy_id(self.rx_transform, self.transform_id)

    def _xfer(self, out):
        self.bytes += 1
        got = 0xFF
        for s in self.slaves:
            if s.selected:
                got &= s.xfer(out)
        return got

    def read(self, off, size):
        return {0x0: self.con, 0x4: self.baud, 0x8: self.buf, 0xC: self.adr, 0x10: self.cnt}.get(off & ~3, 0)

    def write(self, off, size, value):
        reg = off & ~3
        value &= 0xFFFFFFFF
        if reg == 0x0:
            done = 0 if value & self.CLR else self.con & self.DONE
            self.con = (value & ~(self.DONE | self.CLR)) | done
        elif reg == 0x4:
            self.baud = value
        elif reg == 0x8:
            self.buf = self._xfer(0xFF if self.con & self.RX else value & 0xFF)
            self.con |= self.DONE
        elif reg == 0xC:
            self.adr = value
        elif reg == 0x10:
            if value > 1 << 20:
                raise ValueError("SPI DMA exceeds 1 MiB")
            if value:
                self.h._dma(self.adr, value, bool(self.con & self.RX))
            self.cnt = value
            if not value:
                self.con |= self.DONE
                return
            if self.con & self.RX:
                data = bytes(self._xfer(0xFF) for _ in range(value))
                if self.rx_transform is not None:
                    data = self.rx_transform(data)
                    if type(data) is not bytes or len(data) != value:
                        raise ValueError("RX transform must return the same number of bytes")
                self.h.dma_write(self.adr, data)
            else:
                data = self.h.dma_read(self.adr, value)
                if self.bulk:
                    selected = [s for s in self.slaves if s.selected]
                    if len(selected) == 1 and callable(send := getattr(selected[0], "xfer_many", None)):
                        self.bytes += value
                        send(data)
                        self.con |= self.DONE
                        return
                for byte in data:
                    self._xfer(byte)
            self.con |= self.DONE

    def save(self):
        return (self.con, self.baud, self.buf, self.adr, self.cnt, self.bytes), [s.save() for s in self.slaves]

    def load(self, state):
        (self.con, self.baud, self.buf, self.adr, self.cnt, self.bytes), slaves = state
        for s, st in zip(self.slaves, slaves, strict=True):
            s.load(st)


class SpiNor:
    """Byte-addressed NOR. Report program and erase transactions on deselect."""

    def __init__(self, data, jedec, *, streaming=False, on_write=None, guard_id=None):
        if type(streaming) is not bool:
            raise ValueError("expected boolean streaming")
        self.streaming = streaming
        self.guard_id = _policy_id(on_write, guard_id)
        if not isinstance(data, bytearray) or not len(data) or len(data) % 65536:
            raise ValueError("expected whole 64 KiB NOR blocks")
        self.data = data
        self.jedec = jedec
        self.selected = False
        self.cmd = []
        self.wel = 0
        self.unknown = {}
        self.log = []                      # (op, addr, length) per command, when cs rises
        self.writes = []                   # (op, start, end) of every program and erase that took effect
        self.on_write = on_write           # fn(op, start, end), called for each of them

    def cs(self, level):
        """Chip-select level (active low)."""
        sel = not level
        if sel == self.selected:
            return
        if sel:
            self.cmd = []
            self.selected = True
        else:
            try:
                self._end()
            finally:
                self.selected = False

    def config(self):
        guard = _policy_id(self.on_write, self.guard_id) if self.guard_id is not None else None
        return len(self.data), self.jedec, self.streaming, guard

    def _addr(self):
        c = self.cmd
        return ((c[1] << 16) | (c[2] << 8) | c[3]) % len(self.data)

    def xfer(self, b):
        if not self.selected:
            return 0xFF
        c = self.cmd
        c.append(b)
        op = c[0]
        n = len(c)
        if op in (0x03, 0x0B):
            first = 4 if op == 0x03 else 5
            if n > first:
                return self.data[(self._addr() + n - first - 1) % len(self.data)]
            return 0xFF
        if op == 0x9F and n > 1:
            return (self.jedec >> (8 * (3 - (n - 1)))) & 0xFF if n <= 4 else 0xFF
        if op == 0x05 and n > 1:
            return self.wel << 1
        if self.streaming and op == 2 and self.wel and n > 4:
            self._program(self._addr(), n - 5, b)
            return 0xFF
        if self.streaming and op in (0xB9, 0x01, 0x35, 0x31, 0x50):
            return 0xFF
        if op == 0xAB and n > 4:
            return self.jedec & 0xFF
        if n == 1 and op not in (0x03, 0x0B, 0x9F, 0x05, 0x02, 0x06, 0x04, 0x20, 0x52, 0xD8, 0x60, 0xC7, 0xAB,
                                 0x81):
            self.unknown[op] = self.unknown.get(op, 0) + 1
        return 0xFF

    def _program(self, addr, offset, byte):
        self.data[(addr & ~255) | ((addr + offset) & 255)] &= byte

    def _end(self):
        c = self.cmd
        if not c:
            return
        op = c[0]
        written = None
        if op == 0x06:
            self.wel = 1
        elif op == 0x04:
            self.wel = 0
        elif op in (0x81, 0x20, 0x52, 0xD8) and len(c) >= 4 and self.wel:
            size = {0x81: 0x100, 0x20: 0x1000, 0x52: 0x8000, 0xD8: 0x10000}[op]
            a = self._addr() & ~(size - 1)
            self.data[a:a + size] = b"\xFF" * size
            written = op, a, a + size
        elif op in (0x60, 0xC7) and self.wel:
            self.data[:] = b"\xFF" * len(self.data)
            written = op, 0, len(self.data)
        elif op == 0x02:
            if len(c) > 4 and self.wel:
                a, n = self._addr(), len(c) - 4
                if not self.streaming:
                    for i, byte in enumerate(c[4:]):
                        self._program(a, i, byte)
                if (a & 0xFF) + n > 0x100:
                    a, n = a & ~0xFF, 0x100
                written = op, a, a + n
        # A post-write observer sees the accepted bytes and the old
        # latch. It cannot cancel the write or keep the transaction open.
        try:
            if written is not None:
                self.writes.append(written)
                if self.on_write is not None:
                    self.on_write(*written)
        finally:
            if written is not None or op == 0x02:
                self.wel = 0
            self.log.append((op, self._addr() if len(c) >= 4 else None, len(c)))
            if len(self.log) > 1000:
                del self.log[:500]
            self.cmd = []

    def save(self):
        return bytes(self.data), self.selected, list(self.cmd), self.wel, list(self.writes), self.log[:], self.unknown.copy()

    def load(self, state):
        data, self.selected, cmd, self.wel, writes, self.log, self.unknown = state
        self.data[:] = data
        self.cmd = list(cmd)
        self.writes = list(writes)


class Lcd:
    """Fixed-orientation LCD with a column offset and MSB-first RGB565 data."""

    W = H = 128

    def __init__(self, x_offset=0x20, *, first_col=None):
        if first_col is not None and (type(first_col) is not int or not 0 <= first_col <= 127 + x_offset):
            raise ValueError("invalid initial column")
        self.first_col = x_offset if first_col is None else first_col
        self.x_offset = x_offset
        self.frame = [0] * (self.W * self.H)
        self.selected = False
        self.data = 1
        self.cmd = None
        self.params = []
        self.cols = (self.first_col, 0x7F + x_offset)
        self.rows = (0, 0x7F)
        self.cur = None
        self.hi = None
        self.pixels = 0
        self.commands = {}
        self.writes = 0                          # memory-write commands seen

    def cs(self, level):
        self.selected = not level

    def config(self):
        return self.W, self.H, self.x_offset, self.first_col

    def dc(self, level):
        self.data = 1 if level else 0

    def xfer(self, b):
        if not self.selected:
            return 0xFF
        if not self.data:
            self.cmd, self.params, self.hi = b, [], None
            self.commands[b] = self.commands.get(b, 0) + 1
            if b == 0x2C:
                self.writes += 1
                self.cur = (self.cols[0], self.rows[0])
            return 0xFF
        if self.cmd in (0x2A, 0x2B):
            if len(self.params) == 4:
                return 0xFF
            self.params.append(b)
            if len(self.params) == 4:
                p = self.params
                rng = ((p[0] << 8) | p[1], (p[2] << 8) | p[3])
                if self.cmd == 0x2A:
                    self.cols = rng
                else:
                    self.rows = rng
        elif self.cmd == 0x2C and self.cur is not None:
            if self.hi is None:
                self.hi = b
                return 0xFF
            self._pixel((self.hi << 8) | b)
            self.hi = None
        return 0xFF

    def xfer_many(self, data):
        """Transmit a byte block, discarding responses and retaining an odd high byte."""
        if not self.selected or not data:
            return
        if not self.data or self.cmd != 0x2C or self.cur is None:
            for byte in data:
                self.xfer(byte)
            return
        from struct import iter_unpack
        block = memoryview(data)
        if self.hi is not None:
            self.xfer(block[0])
            block = block[1:]
        if len(block) % 2:
            self.hi = block[-1]
            block = block[:-1]
        for word, in iter_unpack(">H", block):
            self._pixel(word)

    def _pixel(self, v):
        c, r = self.cur
        x = c - self.x_offset
        if 0 <= x < self.W and 0 <= r < self.H:
            self.frame[r * self.W + x] = v
        self.pixels += 1
        c += 1
        if c > self.cols[1]:
            c, r = self.cols[0], r + 1
            if r > self.rows[1]:
                r = self.rows[0]
        self.cur = (c, r)

    def pixel(self, x, y):
        if type(x) is not int or type(y) is not int or not (0 <= x < self.W and 0 <= y < self.H):
            raise ValueError("invalid pixel")
        return self.frame[y * self.W + x]

    def region(self, x, y, width, height):
        self.pixel(x, y)
        if type(width) is not int or type(height) is not int or min(width, height) <= 0:
            raise ValueError("invalid dimensions")
        self.pixel(x + width - 1, y + height - 1)
        return tuple(self.pixel(i, j) for j in range(y, y + height) for i in range(x, x + width))

    def rgb(self):
        """The frame as 8-bit RGB rows."""
        out = []
        for y in range(self.H):
            row = bytearray()
            for v in self.frame[y * self.W:(y + 1) * self.W]:
                r, g, b = v >> 11, (v >> 5) & 0x3F, v & 0x1F
                row += bytes(((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)))
            out.append(bytes(row))
        return out

    def png(self, scale=1):
        """The frame as PNG bytes (pure Python: zlib and struct), each pixel `scale` x `scale`."""
        if type(scale) is not int or not 1 <= scale <= 16:
            raise ValueError("expected scale 1..16")
        import struct
        import zlib
        rows = []
        for row in self.rgb():
            wide = b"".join(row[i:i + 3] * scale for i in range(0, len(row), 3))
            rows += [b"\0" + wide] * scale

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        hdr = struct.pack(">IIBBBBB", self.W * scale, self.H * scale, 8, 2, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", hdr) + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
                + chunk(b"IEND", b""))

    def save(self):
        return (list(self.frame), self.selected, self.data, self.cmd, list(self.params), self.cols, self.rows,
                self.cur, self.hi, self.pixels, dict(self.commands), self.writes)

    def load(self, state):
        (frame, self.selected, self.data, self.cmd, params, self.cols, self.rows, self.cur, self.hi, self.pixels,
         commands, self.writes) = state
        self.frame = list(frame)
        self.params = list(params)
        self.commands = dict(commands)
