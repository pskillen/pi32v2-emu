"""Inferred AC695N register models. Times are model clocks."""
from binascii import crc_hqx
from collections import deque

from .machine import Device, Machine, Plain

CORE, TIMER0, TIMER1 = 0x10F000, 0x1E0400, 0x1E0500
P33, ADC, UART0 = 0x1E3E00, 0x1E3100, 0x1E2000
MMU_REGS, VIRT, VIRT_SIZE = 0x100300, 0x200000, 0x48000
RAM_SIZE, IRAM, VECTORS = 0x30000, 0x2000000, 0x2BF00


class Bits(Plain):
    """Read-back storage with byte masks applied only on reads."""

    def __init__(self, forced, *, cleared=None):
        super().__init__()
        self.forced = dict(forced)
        self.cleared = {} if cleared is None else dict(cleared)
        for offset, mask in (*self.forced.items(), *self.cleared.items()):
            if type(offset) is not int or not 0 <= offset < 2**32 or type(mask) is not int or not 0 <= mask < 256:
                raise ValueError("expected a byte mask at an unsigned offset")

    def config(self):
        return sorted(self.forced.items()), sorted(self.cleared.items())

    def read(self, off, size):
        value = super().read(off, size)
        for i in range(size):
            value |= self.forced.get(off + i, 0) << (8 * i)
            value &= ~(self.cleared.get(off + i, 0) << (8 * i))
        return value


class JlDebug(Plain):
    """Toggle the low status byte at offset four. No window enforcement."""

    def __init__(self, toggle):
        super().__init__()
        if type(toggle) is not int or not 0 <= toggle < 256:
            raise ValueError("expected a toggle byte")
        self.toggle = toggle
        self.unlocked = 0

    def config(self):
        return self.toggle

    def read(self, off, size):
        value = super().read(off, size)
        if off <= 4 < off + size:
            shift = (4 - off) * 8
            value = (value & ~(255 << shift)) | (self.unlocked << shift)
        return value

    def write(self, off, size, value):
        super().write(off, size, value)
        if off == 4 and value & 255 == self.toggle:
            self.unlocked ^= 1

    def save(self):
        return super().save(), self.unlocked

    def load(self, state):
        mem, self.unlocked = state
        super().load(mem)


class JlCrc(Device):
    """CRC-16/XMODEM. Each FIFO write feeds its low byte."""

    def __init__(self):
        self.reg = 0

    def read(self, off, size):
        return self.reg if off & ~3 == 4 else 0

    def write(self, off, size, value):
        if off & ~3 == 4:
            self.reg = value & 0xffff
        elif off & ~3 == 0:
            self.reg = crc_hqx(bytes([value & 255]), self.reg)

    def save(self):
        return self.reg

    def load(self, state):
        self.reg = state


class JlTimer(Device):

    name = "timer"
    PND, PCLR = 1 << 15, 1 << 14

    def __init__(self, steps_per_count=1, irq=None):
        if type(steps_per_count) is not int or steps_per_count <= 0:
            raise ValueError("expected positive timer divider")
        self.spc = steps_per_count
        self.irq = irq
        self.con = self.cnt = self.prd = self.pwm = 0
        self.t0 = 0                # core step at which cnt was last brought up to date

    DIV = (1, 4, 16, 64, 2, 8, 32, 128)

    @property
    def _spc(self):
        return self.spc * self.DIV[(self.con >> 4) & 7] * (2 if (self.con >> 2) & 3 == 2 else 1)

    def _line(self):
        if self.irq is not None:
            self.h.set_irq(self.irq, self.con & self.PND)

    def next_event(self):
        if self.irq is None or not (self.con & 3) or not self.prd or self.con & self.PND:
            return None
        return self.t0 + (self.prd - min(self.cnt, self.prd)) * self._spc

    def tick(self):
        self._sync()
        self._line()

    def _sync(self):
        now = self.h.now
        if not (self.con & 3) or not self.prd:
            self.t0 = now
            return
        counts, rem = divmod(now - self.t0, self._spc)
        self.t0 = now - rem
        total = self.cnt + counts
        if total >= self.prd:
            self.con |= self.PND
            total %= self.prd
        self.cnt = total

    def read(self, off, size):
        self._sync()
        return {0x0: self.con & ~self.PCLR, 0x4: self.cnt, 0x8: self.prd, 0xC: self.pwm}.get(off & ~3, 0)

    def write(self, off, size, value):
        self._sync()
        value &= 0xFFFFFFFF
        reg = off & ~3
        if reg == 0x0:
            pnd = 0 if value & self.PCLR else self.con & self.PND
            self.con = (value & ~(self.PND | self.PCLR)) | pnd
        elif reg == 0x4:
            self.cnt = value
        elif reg == 0x8:
            self.prd = value
        elif reg == 0xC:
            self.pwm = value
        self._line()
        self.h.event_changed()

    def save(self):
        return (self.con, self.cnt, self.prd, self.pwm, self.t0)

    def load(self, state):
        self.con, self.cnt, self.prd, self.pwm, self.t0 = state

    def config(self):
        return self.irq, self.spc


class CoreRegs(Device):

    name = "core"
    TT, IRQ_TICK = 0xEC, 3
    native = False                 # the tick timer's state lives in the core (go_native)

    def __init__(self):
        self.plain = Plain()
        self.tcon = self.tcnt = self.tprd = 0
        self.t0 = 0
        self.icfg = [0] * 8

    def attach(self, harness, base):
        super().attach(harness, base)
        self.plain.attach(harness, base)

    def go_native(self):
        """Serve tick-timer reads in the core (emu.h emu_native_tick). The state then lives there: each operation
        here fetches it once (_tt_pull) and puts it back once if it may have changed (_tt_push)."""
        self.native = True
        self.h.core.native_tick(self.base + self.TT)
        self._tt_push()

    def config(self):
        return self.native

    def _tt_pull(self):
        if self.native:
            self.tcon, self.tcnt, self.tprd, self.t0 = self.h.core.tick_get()

    def _tt_push(self):
        if self.native:
            self.h.core.tick_set(self.tcon, self.tcnt, self.tprd, self.t0)

    # tick timer
    def _sync(self):
        now = self.h.now
        if not (self.tcon & 1):
            self.t0 = now
            return
        period = self.tprd + 1
        total = self.tcnt + now - self.t0
        self.t0 = now
        if total > self.tprd:
            self.tcon |= 0x80
            total = (total - period) % period if period else 0
        self.tcnt = total

    def next_event(self):
        self._tt_pull()
        if not (self.tcon & 1) or self.tcon & 0x80:
            return None
        return self.t0 + (self.tprd - min(self.tcnt, self.tprd)) + 1

    def tick(self):
        self._tt_pull()
        self._sync()
        self._tt_push()
        self.h.set_irq(self.IRQ_TICK, self.tcon & 0x80)

    def _push(self, i):
        core = self.h.core
        for k in range(8):
            v = (self.icfg[i] >> (4 * k)) & 0xF
            core.irq_config(8 * i + k, v & 1, v >> 1)

    def _ipmask_plain_sync(self, off, size, put=False):
        """Synchronize plain bytes touched by native IPMASK writes, including their unaligned tail."""
        core = self.h.core
        start = 0x1A8
        if core.native_ipmask_addr != self.base + start or off >= start + 7 or off + size <= start:
            return
        if put:
            core.ipmask_plain_set(sum(self.plain.mem.get(start + i, 0) << (8 * i) for i in range(7)))
        else:
            value = core.ipmask_plain_get()
            self.plain.mem.update((start + i, (value >> (8 * i)) & 0xFF) for i in range(7))

    def read(self, off, size):
        self._ipmask_plain_sync(off, size)
        reg = off & ~3
        if self.TT <= reg < self.TT + 0xC:
            self._tt_pull()
            self._sync()
            self._tt_push()
            return {0: self.tcon, 4: self.tcnt, 8: self.tprd}[reg - self.TT]
        if 0x100 <= reg < 0x120:
            return self.icfg[(reg - 0x100) >> 2]
        if reg == 0x1A8:
            return self.h.core.get_reg("ipmask")
        return self.plain.read(off, size)

    def write(self, off, size, value):
        self._ipmask_plain_sync(off, size)
        reg = off & ~3
        value &= 0xFFFFFFFF
        if self.TT <= reg < self.TT + 0xC:
            self._tt_pull()
            self._sync()
            if reg == self.TT:
                pnd = 0 if value & 0x40 else self.tcon & 0x80
                self.tcon = (value & ~0xC0) | pnd
            elif reg == self.TT + 4:
                self.tcnt = value
            else:
                self.tprd = value
            self._tt_push()
            self.h.set_irq(self.IRQ_TICK, self.tcon & 0x80)
            self.h.event_changed()
            return
        if 0x100 <= reg < 0x120:
            self.icfg[(reg - 0x100) >> 2] = value
            self._push((reg - 0x100) >> 2)
            return
        if reg == 0x1A8:
            self.h.core.set_reg("ipmask", value)
        elif reg == 0x1A4:
            core = self.h.core
            core.set_reg("swi_pending", core.get_reg("swi_pending") & ~value)
        self.plain.write(off, size, value)
        self._ipmask_plain_sync(off, size, put=True)

    def save(self):
        self._tt_pull()
        return (self.tcon, self.tcnt, self.tprd, self.t0, list(self.icfg), self.plain.save())

    def load(self, state):
        self.tcon, self.tcnt, self.tprd, self.t0, icfg, ps = state
        self._tt_push()
        self.icfg = list(icfg)
        self.plain.load(ps)


class JlAdc(Device):

    name = "adc"

    def __init__(self, values=None, default=0x200, irq=None):
        self.values = dict(values or {})
        self.default = default
        self.irq = irq
        self.con = 0
        self.pending = 0
        self.reads = 0

    def _line(self):
        if self.irq is not None:
            self.h.set_irq(self.irq, bool(self.pending and self.con & 0x20))

    def read(self, off, size):
        reg = off & ~3
        if reg == 0x0:
            return (self.con & ~0x10) | 0x80
        if reg == 0x4:
            self.reads += 1
            return self.values.get((self.con >> 8) & 0xF, self.default)
        return 0

    def write(self, off, size, value):
        if (off & ~3) == 0x0:
            self.con = value & ~0xC0 & 0xFFFFFFFF
            self.pending = 1 if value & 0x8 else 0
            self._line()

    def save(self):
        return self.con, self.reads, self.pending, dict(self.values)

    def load(self, state):
        self.con, self.reads, self.pending, self.values = state

    def config(self):
        return self.default, self.irq


class JlP33(Device):

    name = "p33"
    CON, DAT = 0x08, 0x0C
    EFUSE_SEL, EFUSE_DATA = 0xB1, 0xB2

    def __init__(self, efuse=None):
        self.regs = bytearray(1024)
        self.mem = {}
        self.frame = []
        self.resets = 0
        self.watchers = {}
        self.efuse = efuse

    native = None                 # the Core, when the link runs there (go_native)

    def go_native(self):
        """Run the link and the register file in the core (emu.h emu_native_p33); Python then hears only about the
        reset register and watched ones, through the core's notification. Not with an eFuse."""
        if self.efuse is not None:
            raise ValueError("the native P33 has no eFuse read")
        core = self.native = self.h.core
        core.notify = self._notified
        core.native_p33(self.base)
        for reg in {0xA0, *self.watchers}:
            core.native_p33_notify(reg)

    def config(self):
        return self.efuse, bool(self.native)

    def _notified(self, reg, packed):
        """_set's side effects, for a register the core changed: packed = old | new << 8 | value << 16."""
        old, new, value = packed & 0xFF, (packed >> 8) & 0xFF, packed >> 16
        if reg == 0xA0 and value & 0x10:
            self.resets += 1
        if old != new:
            for fn in self.watchers.get(reg, ()):
                fn(new)

    def reg(self, reg):
        """Register `reg` of the file, as it is now (in either mode)."""
        return self.native.native_p33_reg(reg) if self.native else self.regs[reg]

    def watch(self, reg, fn):
        if not 0 <= reg < 1024 or not callable(fn):
            raise ValueError("invalid P33 watcher")
        self.watchers.setdefault(reg, []).append(fn)
        if self.native:
            self.native.native_p33_notify(reg)

    def _set(self, reg, value):
        old = self.regs[reg]
        self.regs[reg] = value & 0xFF
        if reg == 0xA0 and value & 0x10:
            self.resets += 1
        if old != self.regs[reg]:
            for fn in self.watchers.get(reg, ()):
                fn(self.regs[reg])

    def _byte(self, b):
        f = self.frame
        f.append(b & 0xFF)
        if len(f) == 2:
            op, reg = f[0] & 0xE0, ((f[0] & 3) << 8) | f[1]
            if op == 0x80 and reg == self.EFUSE_DATA and self.efuse is not None:
                i = (self.regs[self.EFUSE_SEL] >> 2) & 0x1F
                self.regs[reg] = self.efuse[i] if i < len(self.efuse) else 0
            if op == 0x80:
                self.mem[self.DAT] = self.regs[reg]
                return
        if len(f) == 3:
            op, reg, v = f[0] & 0xE0, ((f[0] & 3) << 8) | f[1], f[2]
            if op == 0x80:
                self.mem[self.DAT] = self.regs[reg]
                return
            if op == 0x00:
                self._set(reg, v)
            elif op == 0x20:
                self._set(reg, self.regs[reg] | v)
            elif op == 0x40:
                self._set(reg, self.regs[reg] & v)
        self.mem[self.DAT] = b & 0xFF

    def read(self, off, size):
        if size > 4:
            return False
        if (off & ~3) == self.CON:
            return self.mem.get(self.CON, 0) & ~2
        return self.mem.get(off & ~3, 0)

    def write(self, off, size, value):
        if size > 4:
            return False
        reg = off & ~3
        value &= 0xFFFFFFFF
        if reg == self.CON:
            was = self.mem.get(self.CON, 0) & 1
            if value & 1 and not was:
                self.frame = []
            send = value & 0x10 and value & 1 and was and len(self.frame) < 3
            self.mem[reg] = value
            if send:
                self._byte(self.mem.get(self.DAT, 0))
            return
        self.mem[reg] = value

    def save(self):
        if self.native:                          # the link's state is in the core's
            return None, None, None, self.resets
        return bytes(self.regs), dict(self.mem), list(self.frame), self.resets

    def load(self, state):
        if self.native:
            self.resets = state[3]
            return
        regs, mem, frame, self.resets = state
        self.regs[:] = regs
        self.mem = dict(mem)
        self.frame = list(frame)


class JlUart(Device):

    name = "uart"
    TXP, RXP, OTP = 1 << 15, 1 << 14, 1 << 11
    MAX_TX = 4096

    def __init__(self, irq=None):
        self.irq = irq
        self.regs = {}
        self.tx = bytearray()
        self.sent = 0

    def config(self):
        return self.irq, self.MAX_TX

    def _send(self, data):
        self.sent += len(data)
        self.tx += data
        if len(self.tx) > self.MAX_TX:
            del self.tx[:len(self.tx) - self.MAX_TX]

    def _line(self):
        c = self.regs.get(0, 0)
        on = (c & 4 and c & self.TXP) or (c & 8 and c & self.RXP) or (c & 0x20 and c & self.OTP)
        if self.irq is not None:
            self.h.set_irq(self.irq, bool(on))

    def read(self, off, size):
        return self.regs.get(off & ~3, 0)

    def write(self, off, size, value):
        reg = off & ~3
        value &= 0xFFFFFFFF
        if reg == 0x0:
            pend = self.regs.get(0, 0) & (self.TXP | self.RXP | self.OTP)
            if value & (1 << 13):
                pend &= ~self.TXP
            if value & (1 << 12):
                pend &= ~self.RXP
            if value & (1 << 10):
                pend &= ~self.OTP
            self.regs[0] = (value & ~(self.TXP | self.RXP | self.OTP | 0x3400)) | pend
        else:
            self.regs[reg] = value
            if reg == 0xC:
                self._send(bytes([value & 0xFF]))
                self.regs[0] = self.regs.get(0, 0) | self.TXP
            elif reg == 0x18:
                self._send(self.h.dma_read(self.regs.get(0x14, 0), value) if value else b"")
                self.regs[0] = self.regs.get(0, 0) | self.TXP
        self._line()

    def save(self):
        return dict(self.regs), bytes(self.tx), self.sent

    def load(self, state):
        regs, tx, self.sent = state
        self.regs = dict(regs)
        self.tx = bytearray(tx)


class JlUartRx(JlUart):
    """Timed synthetic receive groups with a caller-owned transmit observer."""

    MAX_BYTES = 1 << 20
    MAX_GROUPS = 4096

    def __init__(self, irq=None, clock=48_000_000, *, latch_count_on_rdc=True):
        super().__init__(irq)
        if type(latch_count_on_rdc) is not bool:
            raise ValueError("expected a boolean RDC count policy")
        self.latch_count_on_rdc = latch_count_on_rdc
        if type(clock) is not int or not 0 < clock < 2**32:
            raise ValueError("expected positive 32-bit clock")
        self.clock = clock
        self.incoming = deque()
        self.wp = self.lost = self._queued = 0
        self.on_send = None

    def config(self):
        return super().config(), self.clock, self.MAX_BYTES, self.MAX_GROUPS, self.latch_count_on_rdc

    def baud(self):
        div = (self.regs.get(8, 0) + 1) * 4 + ((self.regs.get(4, 0) >> 4) & 3)
        return self.clock / div

    def char_time(self, baud):
        if type(baud) is not int or not 0 < baud <= 10 * self.clock:
            raise ValueError("expected positive integer baud with at least one clock per character")
        return 10 * self.clock // baud

    def receive(self, data, baud, delay=0):
        if (type(delay) is not int or delay < 0 or type(data) not in (bytes, bytearray) or not data
                or len(self.incoming) >= self.MAX_GROUPS or self._queued + len(data) > self.MAX_BYTES):
            raise ValueError("invalid or excessive receive group")
        due = self.h.now + delay + len(data) * self.char_time(baud) + self.regs.get(0x10, 0)
        if due >= 2**64:
            raise ValueError("receive deadline overflows model time")
        # One sender. Shorter groups cannot overtake an earlier submission.
        self.incoming.append((due, bytes(data), baud))
        self._queued += len(data)
        self.h.event_changed()

    def next_event(self):
        return self.incoming[0][0] if self.incoming else None

    def tick(self):
        while self.incoming and self.incoming[0][0] <= self.h.now:
            _, data, baud = self.incoming[0]
            count = 0
            if self.regs.get(0, 0) & 1 and abs(baud - self.baud()) <= 0.03 * baud:
                size = self.regs.get(0x24, 0)
                count = min(len(data), max(0, size - self.wp))
                if count:
                    # On a DMA error leave this group queued for a corrected mapping.
                    self.h.dma_write(self.regs.get(0x1c, 0) + self.wp, data[:count])
                    self.wp += count
                self.regs[0x28] = self.wp
                self.regs[0] |= self.RXP if self.wp >= size else self.OTP
            self.lost += len(data) - count
            self._queued -= len(data)
            self.incoming.popleft()
            self._line()

    def write(self, off, size, value):
        reg = off & ~3
        if reg == 0 and value & 0x80:
            # Earlier models reset the pointer but kept the last DMA count.
            if self.latch_count_on_rdc:
                self.regs[0x28] = self.wp
            self.wp = 0
        elif reg == 0x1c:
            self.wp = 0
        super().write(off, size, value)
        if reg == 0:
            self.regs[0] &= ~0x80

    def _send(self, data):
        super()._send(data)
        if self.on_send is not None:
            self.on_send(bytes(data), self.baud())

    def save(self):
        return super().save(), list(self.incoming), self.wp, self.lost

    def load(self, state):
        tx, incoming, self.wp, self.lost = state
        super().load(tx)
        self.incoming = deque(incoming)
        self._queued = sum(len(data) for _, data, _ in incoming)


class JlMmuRegs(Plain):
    """The second word selects a table in physical RAM."""

    def __init__(self, native):
        super().__init__()
        self.native = native
        self.flat = False
        self.window = None

    def config(self):
        return self.native, self.flat

    def map_word(self):
        """Optionally serve the first register in native data-only storage."""
        if not self.native or self.h is None or self.h._find(self.base, 8)[2] is not self:
            raise ValueError("expected attached native MMU register bank")
        data = self.read(0, 4).to_bytes(4, "little")
        self.h.core._map_data(self.base, 4)
        self.h.core.poke(self.base, data)
        self.flat = True

    def _sync(self):
        if self.flat:
            self.mem.update(enumerate(self.h.core.peek(self.base, 4)))

    def read(self, off, size):
        if off < 4:
            self._sync()
        return super().read(off, size)

    def save(self):
        self._sync()
        return super().save()

    def write(self, off, size, value):
        old = self.save()
        super().write(off, size, value)
        tlb = self.read(4, 4)
        window = self.window
        length = 0 if window is None else self.h._regions[window][0] - window
        if tlb and (not length or length % 128 or tlb + 2 * (length // 128) > RAM_SIZE):
            self.load(old)
            return False
        if self.flat and off < 4:
            self.h.core.poke(self.base, super().read(0, 4).to_bytes(4, "little"))
        if self.native and window is not None:
            # Guest-controlled TLB is CPU state, independent of host configuration.
            self.h.core._guest_tlb(window, length, tlb)


class JlMmu(Device):
    def __init__(self, regs, *, dma=False):
        if type(dma) is not bool:
            raise ValueError("expected boolean DMA option")
        self.regs = regs
        self.dma = dma

    def attach(self, harness, base):
        if self.regs.h is not harness or self.regs.window is not None or base % 128:
            raise ValueError("expected local register bank and one aligned MMU window")
        super().attach(harness, base)
        self.regs.window = base

    def config(self):
        return self.regs.base, self.dma

    def _translate(self, off):
        if self.base + off >= self.h._regions[self.base][0]:
            raise ValueError("access crosses MMU window")
        tlb = self.regs.read(4, 4)
        if not tlb:
            raise ValueError("MMU disabled")
        page, index = divmod(off, 128)
        entry = int.from_bytes(self.h.core.peek(tlb + 2 * page, 2), "little")
        if not entry & 0x2000:
            raise ValueError("invalid MMU page")
        return (entry & 0x1fff) * 128 + index

    def dma_span(self, off, size, write):
        if not self.dma:
            return super().dma_span(off, size, write)
        return self._translate(off), min(size, 128 - off % 128)

    def _addresses(self, off, size):
        for i in range(off, off + size):
            addr = self._translate(i)
            self.h._flat_dma(addr, 1, False)
            yield addr

    def read(self, off, size):
        return int.from_bytes(b"".join(self.h.dma_read(a, 1) for a in self._addresses(off, size)), "little")

    def write(self, off, size, value):
        addresses = list(self._addresses(off, size))
        for addr in addresses:
            self.h._flat_dma(addr, 1, True)
        for addr, byte in zip(addresses, value.to_bytes(size, "little")):
            self.h.dma_write(addr, bytes([byte]))


class AC695N(Machine):
    hz = 48_000_000

    def __init__(self, image, *, base, entry=None, native=(), efuse=None, adc_values=None, mmu_dma=False):
        super().__init__()
        self.native = frozenset(native)
        if self.native - {"tick", "ipmask", "p33", "mmu"}:
            raise ValueError("unknown native option")
        if efuse is not None and (not isinstance(efuse, bytes) or len(efuse) > 32):
            raise ValueError("expected up to 32 synthetic eFuse bytes")
        self.map_ram(0, RAM_SIZE)
        self.alias(IRAM, 0)
        self.map_rom(base, image)
        entry = base if entry is None else entry
        if type(entry) is not int or entry & 1 or not base <= entry < base + len(image):
            raise ValueError("expected even entry inside the image")
        self.core.pc = entry
        self.core.code_alias(0, RAM_SIZE, IRAM)
        self.core.irq_setup(VECTORS, 60)
        self.core_regs = self.add_device(CORE, 0x200, CoreRegs())
        self.timer0 = self.add_device(TIMER0, 16, JlTimer())
        self.timer1 = self.add_device(TIMER1, 16, JlTimer(irq=5))
        self.adc = self.add_device(ADC, 8, JlAdc(adc_values, irq=23))
        self.p33 = self.add_device(P33, 256, JlP33(efuse))
        self.uarts = [self.add_device(UART0 + i * 256, 0x2c, JlUart(18 + i)) for i in range(3)]
        self.mmu_regs = self.add_device(MMU_REGS, 256, JlMmuRegs("mmu" in self.native))
        self.add_device(VIRT, VIRT_SIZE, JlMmu(self.mmu_regs, dma=mmu_dma))
        if "tick" in self.native:
            self.core_regs.go_native()
        if "ipmask" in self.native:
            self.core.native_ipmask(CORE + 0x1a8)
        if "p33" in self.native:
            self.p33.go_native()

    def add_device(self, base, size, device):
        if "mmu" in self.native and base < 0x100000:
            raise ValueError("native MMU physical pages must remain flat")
        return super().add_device(base, size, device)

    def config(self):
        return self.hz, tuple(sorted(self.native))

    def _config(self):
        return self.native, super()._config()
