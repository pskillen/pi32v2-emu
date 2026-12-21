"""Deterministic single-core machines for trusted guests and devices."""
from bisect import bisect_right, insort
from copy import deepcopy
from dataclasses import dataclass
from functools import cache, wraps
from hashlib import sha256
import marshal
from pathlib import Path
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


_STATE_VERSION = 1


@cache
def _model_build():
    root = Path(__file__).parent
    files = ("emu.py", "machine.py", "ac695n.py", "buses.py", "mini.py")
    return sha256(b"".join(sha256((root / f).read_bytes()).digest() for f in files)).digest()


def _data(value):
    """Detach plain data without invoking custom copying or decoding hooks."""
    try:
        return _detach(value, set())
    except RecursionError as exc:
        raise ValueError("machine state nested too deeply") from exc


def _detach(value, ancestors):
    kind = type(value)
    if value is None or kind in (int, bool, str, bytes):
        return value
    if kind not in (tuple, list, dict):
        raise ValueError("unsupported machine state data")
    # Track only the current path. Sibling references get independent copies.
    key = id(value)
    if key in ancestors:
        raise ValueError("cyclic machine state")
    ancestors.add(key)
    try:
        if kind is dict:
            return {_detach(k, ancestors): _detach(v, ancestors) for k, v in value.items()}
        return kind(_detach(item, ancestors) for item in value)
    finally:
        ancestors.remove(key)


def _digest(data):
    # Format 2 records values without process-dependent object references.
    # Only encode local data. There is no decoder at this API boundary.
    try:
        return sha256(marshal.dumps(data, 2)).digest()
    except RecursionError as exc:
        raise ValueError("machine state nested too deeply") from exc


def _component(obj):
    cls = type(obj)
    return cls.__module__, cls.__qualname__, getattr(obj, "schema", 1), obj.config()


class Device:
    schema = 1
    h = None

    def attach(self, harness, base):
        self.h, self.base = harness, base

    def read(self, off, size):
        return False

    def write(self, off, size, value):
        return False

    def dma_span(self, off, size, write):
        """Translate a prefix to (flat address, positive byte count)."""
        raise ValueError("device does not support DMA")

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


def _scheduler(method):
    """Keep execution and state recovery exclusive, including device callbacks."""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        if self._active:
            raise ValueError("machine scheduler already active")
        self._active = True
        try:
            return method(self, *args, **kwargs)
        finally:
            self._active = False

    return guarded


class Machine:
    schema = 1

    def __init__(self):
        self.core = Core()
        self.core.set_mmio(self._access)
        self._regions = {}
        self._starts = []
        self._devices = []
        self._fallback = None
        self._plain = set()
        self._active = False
        self._batching = False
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

    def _register(self, base, size, writable, device=None):
        # Keep registration order for state and edge handling. Only index
        # after both region validation and the underlying attachment succeed.
        self._regions[base] = base + size, writable, device
        insort(self._starts, base)

    def _map(self, base, size, writable):
        self._check(base, size)
        self.core.map(base, size, writable)
        self._register(base, size, writable)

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
        self._register(base, size, writable)

    def add_device(self, base, size, device):
        self._check(base, size)
        if not isinstance(device, Device) or device.h is not None:
            raise ValueError("expected an unattached Device")
        device.attach(self, base)
        self._register(base, size, False, device)
        self._devices.append(device)
        return device

    def _find(self, addr, size):
        _range(addr, size)
        i = bisect_right(self._starts, addr)
        if i and size:
            base = self._starts[i - 1]
            end, writable, dev = self._regions[base]
            if addr + size <= end:
                return addr - base, writable, dev
        raise ValueError(f"unmapped or crossing access {addr:#x}+{size}")

    def set_fallback(self, device):
        """Opt into first-address MMIO with one device for unmapped data."""
        if self._fallback is not None or not isinstance(device, Device) or device.h is not None:
            raise ValueError("expected one unattached fallback")
        device.attach(self, 0)
        self._fallback = device
        self._devices.append(device)
        return device

    def map_plain(self, base, size):
        """Back part of a Plain fallback with non-executable native storage."""
        self._check(base, size)
        if type(self._fallback) is not Plain or any(base <= a < base + size for a in self._fallback.mem):
            raise ValueError("expected an unused Plain fallback range")
        self.core._map_data(base, size)
        self._register(base, size, True)
        self._plain.add(base)

    def _access(self, addr, size, write, value):
        if self._fallback is None:
            off, _, dev = self._find(addr, size)
        else:
            _range(addr, size)
            # A non-crossing transfer has at most one owner. Intersect
            # every span only at an edge or for a native Plain transfer.
            off, dev = addr, self._fallback
            i = bisect_right(self._starts, addr)
            if i:
                base = self._starts[i - 1]
                end, _, mapped = self._regions[base]
                if addr < end:
                    if mapped is None or addr + size > end:
                        return self._edge(addr, size, write, value)
                    off, dev = addr - base, mapped
            if i < len(self._starts) and addr + size > self._starts[i]:
                return self._edge(addr, size, write, value)
        if dev is None:
            return False
        return dev.write(off, size, value) if write else dev.read(off, size)

    def _edge(self, addr, size, write, value):
        off, dev = addr, self._fallback
        spans = []
        for base, (end, _, mapped) in self._regions.items():
            if mapped is None and base < addr + size and addr < end:
                if base not in self._plain:
                    return False  # never shadow RAM, ROM or aliases
                spans.append((max(base, addr), min(end, addr + size)))
            elif base <= addr < end:
                off, dev = addr - base, mapped
        if spans and dev is self._fallback:
            # The core handles full native words. Split only fallback
            # transfers across an edge. Keep a single owner per byte.
            if write:
                for i in range(size):
                    a = addr + i
                    if not any(lo <= a < hi for lo, hi in spans):
                        dev.write(a, 1, value >> (8 * i))
                for lo, hi in spans:
                    self.core.poke(lo, value.to_bytes(8, "little")[lo - addr:hi - addr])
                return
            data = bytearray(dev.read(addr, size).to_bytes(size, "little"))
            for lo, hi in spans:
                data[lo - addr:hi - addr] = self.core.peek(lo, hi - lo)
            return int.from_bytes(data, "little")
        if dev is None:
            return False
        return dev.write(off, size, value) if write else dev.read(off, size)

    def _flat_dma(self, addr, size, write):
        _, writable, target = self._find(addr, size)
        if target is not None or (write and not writable):
            raise ValueError("DMA requires accessible flat memory")

    def _dma(self, addr, size, write):
        off, writable, dev = self._find(addr, size)
        if dev is None:
            if write and not writable:
                raise ValueError("DMA destination is read-only")
            return [(addr, size)]

        # Resolve every span before changing memory. Translations must be
        # side-effect free and cannot recurse through another device.
        if size > 1 << 20:
            raise ValueError("translated DMA exceeds 1 MiB")
        spans = []
        while size:
            physical, count = dev.dma_span(off, size, write)
            if not 0 < _unsigned(count, 32) <= size:
                raise ValueError("invalid DMA span")
            self._flat_dma(physical, count, write)
            spans.append((physical, count))
            off += count
            size -= count
        return spans

    def dma_read(self, addr, size):
        return b"".join(self.core.peek(a, n) for a, n in self._dma(addr, size, False))

    def dma_write(self, addr, data):
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("expected DMA bytes")
        offset = 0
        for a, n in self._dma(addr, len(data), True):
            self.core.poke(a, data[offset:offset + n])
            offset += n

    def set_irq(self, index, level):
        self.core.irq_line(index, bool(level))

    def _events(self, devices=None):
        future = []
        fired = False
        for dev in (self._devices if devices is None else devices):
            when = dev.next_event()
            if when is not None and _unsigned(when, 64) <= self.now:
                dev.tick()
                fired = True
                when = dev.next_event()
                if when is not None and _unsigned(when, 64) <= self.now:
                    raise ValueError("device did not advance its deadline")
            if when is not None:
                future.append(when)
        if fired and devices is not None:
            # A tick may also move a previously visited device's deadline.
            event = self._next_event()
            if event is not None and event <= self.now:
                raise ValueError("cross-device deadline must be in the future")
            return event
        return min(future, default=None)

    def _next_event(self):
        return min((_unsigned(t, 64) for d in self._devices
                    if (t := d.next_event()) is not None), default=None)

    def event_changed(self):
        """Notify the scheduler of a new or earlier deadline during execution."""
        if self._batching:
            event = self._next_event()
            if event is not None:
                # Zero disables a Core limit. A callback cannot interrupt its
                # own instruction, even when it schedules work immediately.
                limit = max(1, event - self._skipped)
                if not self.core._deadline or limit < self.core._deadline:
                    self.core._deadline = limit
                    self.core._apply_limit()

    @_scheduler
    def run_batches(self, budget, *, until=None, trace=False):
        """Run a cooperating profile with Core.run resume and idle semantics."""
        if self._sleeping:
            raise ValueError("cannot batch a sleeping machine")
        _unsigned(budget, 64)
        end = _unsigned(until, 64) if until is not None else 2**64 - 1
        rows = [] if trace else None
        core = self.core
        start = core.steps
        devices = sorted(self._devices, key=lambda d: d.base)
        reason = "budget"
        while core.steps - start < budget:
            if self.now >= end:
                reason = "time"
                break
            event = self._events(devices)
            boundary = min(end, event) if event is not None else end
            n = min(budget - (core.steps - start), boundary - self.now)
            self._batching = True
            try:
                if trace:
                    done, batch = core.run(n, trace=True)
                    rows.extend(batch)
                else:
                    done = core.run(n)
            finally:
                self._batching = False
                if core._deadline:
                    core._deadline = 0
                    core._apply_limit()

            status = core.status
            if status == IDLE:
                event = self._next_event()
                if event is None and until is None:
                    reason = "idle"
                    break
                wake = min(end, event) if event is not None else end
                self._skipped += max(0, wake - self.now)
                core.set_skipped(self._skipped)
                if event is None or event > end:
                    reason = "time"
                    break
            elif status in (BREAK, FAULT, STOPPED) or not done:
                reason = {BREAK: "break", FAULT: "fault", STOPPED: "stop"}.get(status, "limit")
                break
        return RunResult(reason, core.steps - start, self.now, core.pc, rows)

    def step(self, **kwargs):
        return self.run(1, **kwargs)

    @_scheduler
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

    @_scheduler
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

    def config(self):
        """Fixed profile options for compatible state transfer."""
        return ()

    def _signature(self):
        devices = []
        for dev in self._devices:
            region = None if dev is self._fallback else (dev.base, self._regions[dev.base][0])
            devices.append((region, _component(dev)))
        return _digest(_data((_model_build(), _component(self), devices)))

    @_scheduler
    def export_state(self):
        """Return detached data for a trusted, compatible Machine."""
        signature = self._signature()
        cpu = self.core.save()
        states = _data(tuple(d.save() for d in self._devices))
        fields = self._skipped, self._sleeping, states
        # Core already binds its payload and host configuration to this digest.
        checksum = _digest((_STATE_VERSION, signature, cpu[:32], *fields))
        return _STATE_VERSION, signature, cpu, *fields, checksum

    @_scheduler
    def import_state(self, state):
        """Restore a trusted local export. Call only between runs."""
        if type(state) is not tuple or len(state) != 7:
            raise ValueError("invalid machine state")
        version, signature, cpu, skipped, sleeping, states, checksum = state
        if (type(version) is not int or version != _STATE_VERSION or
                type(signature) is not bytes or signature != self._signature() or
                type(cpu) is not bytes or type(checksum) is not bytes or
                type(skipped) is not int or not 0 <= skipped < 2**64 or
                type(sleeping) is not bool or type(states) is not tuple or
                len(states) != len(self._devices)):
            raise ValueError("incompatible machine state")
        states = _data(states)
        if _digest((version, signature, cpu[:32], skipped, sleeping, states)) != checksum:
            raise ValueError("damaged machine state")
        payload = self.core._validate_state(cpu)

        # Load devices first so rejection leaves CPU and host controls intact.
        # Their contract requires accepting their own saved state silently.
        undo = []
        try:
            for dev, saved in zip(self._devices, states, strict=True):
                undo.append((dev, _data(dev.save())))
                dev.load(saved)
        except BaseException:
            for dev, prior in reversed(undo):
                dev.load(prior)
            raise
        self.core._load_payload(payload)
        self._skipped, self._sleeping = skipped, sleeping
        self.core.set_skipped(skipped)
