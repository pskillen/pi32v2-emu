"""Test integer routines in a caller-supplied flat image."""
import re
from collections.abc import Mapping

from .emu import BREAK, FAULT, IDLE, OK, STOPPED, Core


def _name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
        raise ValueError(f"invalid symbol name {name!r}")


def _address(value, label):
    if type(value) is not int or not 0 <= value < 2**32 or value % 2:
        raise ValueError(f"{label} must be an even 32-bit address, got {value!r}")


def parse_symbols(text: str) -> dict[str, int]:
    """Read NAME 0xADDRESS lines with optional # comments."""
    symbols = {}
    for i, line in enumerate(text.splitlines(), 1):
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        if len(fields) != 2 or not re.fullmatch(r"0x[0-9a-fA-F]{1,8}", fields[1]):
            raise ValueError(f"line {i}: expected NAME 0xADDRESS")
        name, literal = fields
        _name(name)
        if name in symbols:
            raise ValueError(f"line {i}: duplicate symbol {name}")
        address = int(literal, 16)
        _address(address, name)
        symbols[name] = address
    return symbols


def _span(base, size):
    _address(base, "region base")
    if type(size) is not int or not 0 < size < 2**32 or size % 2 or base + size > 2**32:
        raise ValueError(f"invalid region size {size!r} at {base:#x}")
    return base, base + size


class CallError(RuntimeError):
    """A guest call failed to reach the return trap."""

    def __init__(self, target, reason, pc, steps, detail=""):
        self.target, self.reason, self.pc, self.steps = target, reason, pc, steps
        label = hex(target) if isinstance(target, int) else target
        super().__init__(f"{label}: {reason} at pc={pc:#x} after {steps} steps"
                         + (f" ({detail})" if detail else ""))


class Program:
    """A read-only image with writable RAM and a downward-growing stack."""

    def __init__(self, image: bytes, *, base: int, entry: int, ram, stack, sentinel: int,
                 symbols: Mapping[str, int] | None = None):
        if not isinstance(image, bytes):
            raise TypeError("image must be bytes")
        self._base, self._end = _span(base, len(image))
        self._entry = self._target(entry, "entry")
        if symbols is not None and not isinstance(symbols, Mapping):
            raise TypeError("symbols must be a mapping")
        self._symbols = {}
        for name, addr in (symbols or {}).items():
            _name(name)
            self._symbols[name] = self._target(addr, name)

        memory = [_span(start, size) for start, size in ram]
        low, top = _span(*stack)
        if low % 4 or top % 4 or top >= 2**32 or not any(
                start <= low and top <= end for start, end in memory):
            raise ValueError("stack must be word-aligned with a 32-bit top inside one RAM region")
        self._top = top
        _address(sentinel, "sentinel")
        if sentinel > 0x07fffffe:
            raise ValueError("sentinel exceeds RETS range")
        self._sentinel = sentinel
        previous_end = 0
        for start, end in sorted([*memory, (base, self._end)]):
            if start < previous_end:
                raise ValueError(f"overlapping regions at {start:#x}")
            if start <= sentinel < end:
                raise ValueError(f"sentinel {sentinel:#x} must be unmapped")
            previous_end = end

        self.core = Core()
        self.core.map(base, len(image), writable=False)
        self.core.poke(base, image)
        for start, end in memory:
            self.core.map(start, end - start)
        self.core.pc = entry

    def _target(self, address, label):
        _address(address, label)
        if not self._base <= address < self._end:
            raise ValueError(f"{label} {address:#x} outside image [{self._base:#x}, {self._end:#x})")
        return address

    def call(self, target=None, *args: int, budget: int = 10000, trace: list | None = None) -> int:
        """Call entry, symbol or absolute address. Leave guest side effects visible.

        Supply an empty list and budget <= 4096 for completed pre-step rows,
        including those before a CallError.
        """
        cpu = self.core
        if target is None:
            target = self._entry
        if isinstance(target, str):
            if target not in self._symbols:
                raise CallError(target, "unknown symbol", cpu.pc, 0)
            address = self._symbols[target]
        else:
            address = self._target(target, "target")
        if len(args) > 4 or any(type(a) is not int for a in args):
            raise ValueError("expected zero to four integer arguments")
        if type(budget) is not int or not 1 <= budget < 2**64:
            raise ValueError("budget must be a positive 64-bit step count")
        if trace is not None:
            if type(trace) is not list or trace:
                raise ValueError("trace must be an empty list")
            if budget > 4096:
                raise ValueError("trace budget must be at most 4096 steps")
        if address in cpu.breakpoints:
            # Core.run would bypass a breakpoint on its first instruction.
            raise CallError(target, "breakpoint", address, 0)
        owned = self._sentinel not in cpu.breakpoints
        if owned:
            cpu.add_breakpoint(self._sentinel)
        try:
            cpu.pc = address
            cpu.set_reg("sp", self._top)
            cpu.set_reg("rets", self._sentinel)
            for index, value in enumerate(args):
                cpu.set_reg(index, value & 0xffffffff)
            if trace is None:
                steps = cpu.run(budget)
            else:
                steps, rows = cpu.run(budget, trace=True)
                trace.extend(rows)
            # The last step may land on the trap before Core checks breakpoints.
            if steps and cpu.pc == self._sentinel and cpu.status in (BREAK, OK):
                return cpu.get_reg("r0")
            reasons = {BREAK: "breakpoint", FAULT: "fault", IDLE: "idle", STOPPED: "stopped",
                       OK: "timeout" if steps == budget else "step limit"}
            raise CallError(target, reasons[cpu.status], cpu.pc, steps, cpu.error)
        finally:
            if owned:
                cpu.del_breakpoint(self._sentinel)
