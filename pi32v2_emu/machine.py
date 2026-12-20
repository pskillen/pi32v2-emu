"""Deterministic single-core machines for trusted guests and devices."""
from copy import deepcopy
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from .emu import BREAK, FAULT, IDLE, STOPPED, Core, _range, _unsigned


@dataclass(frozen=True)
class RunResult:
    reason: str
    steps: int
    now: int
    pc: int
    trace: list | None


class _Snapshot:
    __slots__ = ("__weakref__",)


class Device:
    schema = 1
    h = None

    def attach(self, harness, base):
        self.h, self.base = harness, base

    def read(self, off, size):
        return False

    def write(self, off, size, value):
        return False

    def next_event(self):
        return None

    def tick(self):
        pass

    def config(self):
        return ()

    def save(self):
        return None

    def load(self, state):
        pass


class Plain(Device):
    """Little-endian byte storage with no side effects."""

    def __init__(self):
        self.mem = {}

    def read(self, off, size):
        return sum(self.mem.get(off + i, 0) << (8 * i) for i in range(size))

    def write(self, off, size, value):
        for i in range(size):
            self.mem[off + i] = (value >> (8 * i)) & 255

    def save(self):
        return dict(self.mem)

    def load(self, state):
        self.mem = dict(state)


class Machine:
    def __init__(self):
        self.core = Core()
        self.core.set_mmio(self._access)
        self._regions = {}
        self._devices = []
        self._skipped = 0
        self._sleeping = False
        self._snapshots = WeakKeyDictionary()

    @property
    def now(self):
        return self.core.steps + self._skipped

    def _check(self, base, size):
        _range(base, size)
        if not size or any(base < end and start < base + size
                           for start, (end, _, _) in self._regions.items()):
            raise ValueError("empty or overlapping region")

    def _map(self, base, size, writable):
        self._check(base, size)
        self.core.map(base, size, writable)
        self._regions[base] = base + size, writable, None

    def map_ram(self, base, size):
        self._map(base, size, True)

    def map_rom(self, base, image):
        if not isinstance(image, bytes):
            raise TypeError("expected image bytes")
        self._map(base, len(image), False)
        self.core.poke(base, image)

    def alias(self, base, target):
        _range(target)
        if target not in self._regions or self._regions[target][2] is not None:
            raise ValueError("expected a flat region base")
        end, writable, _ = self._regions[target]
        size = end - target
        self._check(base, size)
        self.core.alias(base, target)
        self._regions[base] = base + size, writable, None

    def add_device(self, base, size, device):
        self._check(base, size)
        if not isinstance(device, Device) or device.h is not None:
            raise ValueError("expected an unattached Device")
        device.attach(self, base)
        self._regions[base] = base + size, False, device
        self._devices.append(device)
        return device

    def _find(self, addr, size):
        _range(addr, size)
        for base, (end, writable, dev) in self._regions.items():
            if size and base <= addr and addr + size <= end:
                return addr - base, writable, dev
        raise ValueError(f"unmapped or crossing access {addr:#x}+{size}")

    def _access(self, addr, size, write, value):
        off, _, dev = self._find(addr, size)
        if dev is None:
            return False
        return dev.write(off, size, value) if write else dev.read(off, size)

    def _dma(self, addr, size, write):
        _, writable, dev = self._find(addr, size)
        if dev is not None or (write and not writable):
            raise ValueError("DMA requires accessible flat memory")

    def dma_read(self, addr, size):
        self._dma(addr, size, False)
        return self.core.peek(addr, size)

    def dma_write(self, addr, data):
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("expected DMA bytes")
        self._dma(addr, len(data), True)
        self.core.poke(addr, data)

    def set_irq(self, index, level):
        self.core.irq_line(index, bool(level))

    def _events(self):
        future = []
        for dev in self._devices:
            when = dev.next_event()
            if when is not None and _unsigned(when, 64) <= self.now:
                dev.tick()
                when = dev.next_event()
                if when is not None and _unsigned(when, 64) <= self.now:
                    raise ValueError("device did not advance its deadline")
            if when is not None:
                future.append(when)
        return min(future, default=None)

    def step(self, **kwargs):
        return self.run(1, **kwargs)

    def run(self, budget, *, until=None, trace=False, idle_jumps=10000):
        _unsigned(idle_jumps, 64)
        _unsigned(budget, 64)
        end = _unsigned(until, 64) if until is not None else 2**64 - 1
        rows = [] if trace else None
        start = self.core.steps
        while True:
            event = self._events()
            if self.now >= end:
                reason = "time"
                break
            if self.core.steps - start >= budget:
                reason = "budget"
                break
            entries = self.core.get_reg("irq_entries") if self._sleeping else None
            done = self.core._machine_step(self._sleeping, rows)
            status = self.core.status
            if status == IDLE:
                self._sleeping = True
                if done:
                    continue
                if event is None and until is None:
                    reason = "idle"
                    break
                if not idle_jumps:
                    reason = "idle_limit"
                    break
                idle_jumps -= 1
                self._skipped += (min(event, end) if event is not None else end) - self.now
                self.core.set_skipped(self._skipped)
                continue
            if status == BREAK or done or (self._sleeping and entries != self.core.get_reg("irq_entries")):
                self._sleeping = False
            if not done:
                reason = {BREAK: "break", FAULT: "fault", STOPPED: "stop"}.get(status, "limit")
                break
        return RunResult(reason, self.core.steps - start, self.now, self.core.pc, rows)

    def _config(self):
        return [(d.base, type(d), d.schema, d.config()) for d in self._devices]

    def snapshot(self):
        token = _Snapshot()
        data = (self._config(), [d.save() for d in self._devices])
        self._snapshots[token] = (self.core.snapshot(), self._skipped, self._sleeping, deepcopy(data))
        return token

    def restore(self, token):
        # Only accept live handles issued by this machine. Device payloads never
        # escape, and load receives fresh copies even on repeated restores.
        if type(token) is not _Snapshot or token not in self._snapshots:
            raise ValueError("invalid or foreign machine snapshot")
        cpu, skipped, sleeping, data = self._snapshots[token]
        config, states = deepcopy(data)
        if config != self._config():
            raise ValueError("device configuration changed")
        self.core.restore(cpu)
        self._skipped, self._sleeping = skipped, sleeping
        self.core.set_skipped(skipped)
        for dev, state in zip(self._devices, states, strict=True):
            dev.load(state)
