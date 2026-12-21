"""Low-level pi32v2 CPU binding."""
import ctypes
import hashlib
import operator
import threading
from pathlib import Path

from ._build import build

SR = ["reti", "rete", "retx", "rets", "sr4", "psr", "cnum", "uspn", "sspn", "icfgn", "icfgs", "icfg", "usp", "ssp",
      "sp", "pc"]
REG = {f"r{i}": i for i in range(16)}
REG.update({n: 16 + i for i, n in enumerate(SR)})
REG.update({"pc": 32, "mult_addr": 33, "rep_count": 34, "cres": 35, "swi_pending": 36, "ipmask": 37,
            "irq_entries": 38})
TRACE_WORDS = 20            # pc, r0..r15, sp, rets, psr
OK, FAULT, STOPPED, IDLE, BREAK = 0, 1, 2, 3, 4
MAX_BREAKPOINTS = 32
MAX_COUNTED_LOOPS = 8
F_PAIR, F_OPAQUE, F_BLOCK, F_REP, F_PCODE_C, F_RULE = 1, 2, 4, 8, 16, 32

MMIO_FN = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int,
                           ctypes.POINTER(ctypes.c_uint64))



_lib = None
_init_lock = threading.Lock()


def lib():
    global _lib
    if _lib is None:
        L = ctypes.CDLL(str(build()))
        p, u32, u64, i = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint64, ctypes.c_int
        sig = {
            "emu_new": (p, []), "emu_free": (None, [p]), "emu_reset": (None, [p]),
            "emu_map_data": (i, [p, u32, u32]),
            "emu_map": (i, [p, u32, u32, i]), "emu_alias": (i, [p, u32, u32]),
            "emu_poke": (i, [p, u32, ctypes.c_char_p, u32]), "emu_peek": (i, [p, u32, ctypes.c_char_p, u32]),
            "emu_set_mmio": (None, [p, MMIO_FN, p]),
            "emu_get": (u32, [p, i]), "emu_set": (None, [p, i, u32]),
            "emu_add_counted_loop": (i, [p, u32]), "emu_del_counted_loop": (i, [p, u32]),
            "emu_clear_counted_loops": (None, [p]), "emu_accelerated_steps": (u64, [p]),
            "emu_machine_step": (u64, [p, i, ctypes.POINTER(u32)]),
            "emu_run": (u64, [p, u64, ctypes.POINTER(u32)]), "emu_request_stop": (None, [p]),
            "emu_status": (i, [p]), "emu_error": (ctypes.c_char_p, [p]), "emu_steps": (u64, [p]),
            "emu_decode": (i, [p, u32, ctypes.POINTER(i)]), "emu_form_count": (i, []),
            "emu_form_id": (ctypes.c_char_p, [i]), "emu_form_flags": (i, [i]),
            "emu_form_opaque_reason": (ctypes.c_char_p, [i]),
            "emu_add_breakpoint": (i, [p, u32]), "emu_del_breakpoint": (i, [p, u32]),
            "emu_state_size": (u64, [p]), "emu_save": (i, [p, ctypes.c_char_p, u64]),
            "emu_load": (i, [p, ctypes.c_char_p, u64]),
            "emu_irq_setup": (None, [p, i, u32, i]), "emu_irq_line": (None, [p, i, i]),
            "emu_irq_config": (None, [p, i, i, i]), "emu_set_limit": (None, [p, u64]),
            "emu_mmu": (None, [p, u32, u32, u32, i, u32, u32, u32]), "emu_code_alias": (None, [p, u32, u32, u32]),
            "emu_native_ipmask": (None, [p, u32, i]), "emu_native_p33": (None, [p, u32, i]),
            "emu_ipmask_plain_get": (u64, [p]), "emu_ipmask_plain_set": (None, [p, u64]),
            "emu_native_p33_notify": (None, [p, i, i]), "emu_native_p33_reg": (i, [p, i]),
            "emu_native_tick": (None, [p, u32, i]), "emu_tick_get": (None, [p, ctypes.POINTER(u64)]),
            "emu_tick_set": (None, [p, ctypes.POINTER(u64)]), "emu_set_skipped": (None, [p, u64]),
        }
        for name, (res, args) in sig.items():
            fn = getattr(L, name)
            fn.restype, fn.argtypes = res, args
        _lib = L
    return _lib


def _unsigned(value, bits):
    if not isinstance(value, int) or not 0 <= value < 1 << bits:
        raise ValueError(f"expected an unsigned {bits}-bit integer, got {value!r}")
    return value


def _register(name):
    if isinstance(name, str):
        return REG[name]
    if not isinstance(name, int) or not 0 <= name <= REG["irq_entries"]:
        raise ValueError("register index must be 0..38")
    return name


def _range(addr, size=1):
    if type(addr) is int and type(size) is int and 0 <= addr < 2**32 and 0 <= size < 2**32 and addr + size <= 2**32:
        return
    _unsigned(addr, 32)
    _unsigned(size, 32)
    if addr + size > 2**32:
        raise ValueError("outside the 32-bit address space")


class Core:
    def __init__(self):
        # The first emu_new builds the process-wide instruction index.
        with _init_lock:
            self.L = lib()
            self.c = self.L.emu_new()
        self._breakpoints = set()
        self._limit = 0
        self._deadline = 0
        if not self.c:
            raise MemoryError()
        self._layout = []
        self._options = {}
        self._mmio = None
        self.mmio_error = None
        self.notify = None          # fn(reg, packed): a native device's notification (emu.h, write = 2)
        self.native_ipmask_addr = None

    def __del__(self):
        if getattr(self, "c", None):
            self.L.emu_free(self.c)
            self.c = None

    # memory
    def map(self, base, size, writable=True):
        _range(base, size)
        _unsigned(writable, 1)
        if self.L.emu_map(self.c, base, size, int(bool(writable))):
            raise ValueError(f"cannot map {base:#x}+{size:#x}")
        self._layout.append((base, size, bool(writable)))

    def _map_data(self, base, size):
        _range(base, size)
        if self.L.emu_map_data(self.c, base, size):
            raise ValueError(f"cannot map data {base:#x}+{size:#x}")
        self._layout.append((base, size, "data"))

    def alias(self, base, target_base):
        _range(base)
        _range(target_base)
        if self.L.emu_alias(self.c, base, target_base):
            raise ValueError(f"no region at {target_base:#x} to alias")
        self._layout.append((base, 0, target_base))

    def poke(self, addr, data):
        data = bytes(data)
        _range(addr, len(data))
        if self.L.emu_poke(self.c, addr, data, len(data)):
            raise ValueError(f"{addr:#x}+{len(data):#x} is not inside one flat region")

    def peek(self, addr, n):
        _range(addr, n)
        buf = ctypes.create_string_buffer(n)
        if self.L.emu_peek(self.c, addr, buf, n):
            raise ValueError(f"{addr:#x}+{n:#x} is not inside one flat region")
        return buf.raw

    def set_mmio(self, fn):
        """fn(addr, size, write, value) -> value read (int) or None for a write; raise or return False to fault."""
        if fn is None:
            self._mmio = None
            self.L.emu_set_mmio(self.c, MMIO_FN(), None)
            return

        def cb(_ctx, addr, size, write, value):
            try:
                if write == 2:
                    self.notify(addr, value[0])
                    return 0
                got = fn(addr, size, bool(write), value[0] if write else None)
                if got is False:
                    return 1
                if not write:
                    value[0] = operator.index(got) & 0xFFFFFFFFFFFFFFFF
                return 0
            except BaseException as ex:  # No Python exception can unwind through a ctypes callback.
                self.mmio_error = ex
                return 1

        self._mmio = MMIO_FN(cb)
        self.L.emu_set_mmio(self.c, self._mmio, None)

    # native devices (emu.h): served in the core, no memory callback
    def native_ipmask(self, addr, on=True):
        """The word at addr reads and writes the core's ipmask."""
        _range(addr)
        _unsigned(on, 1)
        self._options["native_ipmask"] = (addr, on)
        self.L.emu_native_ipmask(self.c, addr, int(on))
        self.native_ipmask_addr = addr & ~3 if on else None

    def ipmask_plain_get(self):
        return self.L.emu_ipmask_plain_get(self.c)

    def ipmask_plain_set(self, value):
        _unsigned(value, 56)
        self.L.emu_ipmask_plain_set(self.c, value)

    def native_p33(self, base, on=True):
        """P33 link and register file at base, in the core (notifications go to self.notify)."""
        _range(base, 256)
        _unsigned(on, 1)
        self._options["native_p33"] = (base, on)
        self.L.emu_native_p33(self.c, base, int(on))

    def native_p33_notify(self, reg, on=True):
        _unsigned(reg, 10)
        _unsigned(on, 1)
        self._options[f"notify{reg}"] = on
        self.L.emu_native_p33_notify(self.c, reg, int(on))

    def native_p33_reg(self, reg):
        _unsigned(reg, 10)
        return self.L.emu_native_p33_reg(self.c, reg)

    def native_tick(self, con_addr, on=True):
        """Tick-timer reads at con_addr served in the core (emu.h emu_native_tick)."""
        _range(con_addr, 12)
        _unsigned(on, 1)
        self._options["native_tick"] = (con_addr, on)
        self.L.emu_native_tick(self.c, con_addr, int(on))

    def tick_get(self):
        """The native tick timer's (con, cnt, prd, t0)."""
        buf = (ctypes.c_uint64 * 4)()
        self.L.emu_tick_get(self.c, buf)
        return tuple(buf)

    def tick_set(self, con, cnt, prd, t0):
        for value in (con, cnt, prd):
            _unsigned(value, 32)
        _unsigned(t0, 64)
        self.L.emu_tick_set(self.c, (ctypes.c_uint64 * 4)(con, cnt, prd, t0))

    def set_skipped(self, n):
        """The harness's idle-skipped time, which the native tick timer adds to the step count."""
        _unsigned(n, 64)
        self.L.emu_set_skipped(self.c, n)

    # registers
    def get_reg(self, name):
        return self.L.emu_get(self.c, _register(name))

    def set_reg(self, name, value):
        self.L.emu_set(self.c, _register(name), value & 0xFFFFFFFF)

    @property
    def pc(self):
        return self.get_reg("pc")

    @pc.setter
    def pc(self, v):
        self.set_reg("pc", v)

    @property
    def r(self):
        return [self.L.emu_get(self.c, i) for i in range(16)]

    def reset(self):
        self.mmio_error = None
        self.L.emu_reset(self.c)

    # interrupts (emu.h: off until irq_setup)
    def irq_setup(self, vector_base, swi_base, on=True):
        _range(vector_base, 256)
        _unsigned(on, 1)
        if not isinstance(swi_base, int) or not 0 <= swi_base <= 60:
            raise ValueError("four software interrupt lines must fit in 0..63")
        self._options["irq_setup"] = (vector_base, swi_base, on)
        self.L.emu_irq_setup(self.c, int(on), vector_base, swi_base)

    def code_alias(self, base, size, to):
        """Steps starting in [base, base + size) run from to + offset (emu.h emu_code_alias)."""
        _range(base, size)
        _range(to, size)
        self._options["code_alias"] = (base, size, to)
        self.L.emu_code_alias(self.c, base, size, to)

    def mmu(self, vbase, vsize, tlb, page_shift, valid_bit, page_mask, pbase=0):
        """A virtual data window through a TLB of 16-bit entries in flat memory (emu.h emu_mmu); tlb 0 is off."""
        _range(vbase, vsize)
        _range(tlb)
        _range(pbase)
        _unsigned(page_shift, 5)
        _unsigned(valid_bit, 16)
        _unsigned(page_mask, 16)
        if tlb and vsize:
            pages = ((vsize - 1) >> page_shift) + 1
            _range(tlb, 2 * pages)
            if pbase + ((page_mask + 1) << page_shift) > 2**32:
                raise ValueError("physical page range wraps")
        self._options["mmu"] = (vbase, vsize, tlb, page_shift, valid_bit, page_mask, pbase)
        self.L.emu_mmu(self.c, vbase, vsize, tlb, page_shift, valid_bit, page_mask, pbase)

    def _guest_tlb(self, base, size, tlb):
        self.L.emu_mmu(self.c, base, size, tlb, 7, 0x2000, 0x1fff, 0)

    def irq_line(self, idx, level):
        _unsigned(idx, 6)
        _unsigned(level, 1)
        self.L.emu_irq_line(self.c, idx, int(bool(level)))

    def irq_config(self, idx, enable, prio):
        _unsigned(idx, 6)
        _unsigned(enable, 1)
        _unsigned(prio, 3)
        self.L.emu_irq_config(self.c, idx, int(bool(enable)), prio)

    @property
    def counted_loops(self):
        return self._options.get("counted_loops", ())

    def add_counted_loop(self, head):
        """Register a flat nop/decrement/bnez loop, rechecked on every visit."""
        _range(head, 6)
        if self.L.emu_add_counted_loop(self.c, head):
            raise ValueError(f"invalid counted loop at {head:#x} or more than {MAX_COUNTED_LOOPS} heads")
        self._options["counted_loops"] = tuple(sorted(set(self.counted_loops) | {int(head)}))

    def del_counted_loop(self, head):
        _range(head)
        if self.L.emu_del_counted_loop(self.c, head):
            return False
        remaining = tuple(h for h in self.counted_loops if h != head)
        if remaining:
            self._options["counted_loops"] = remaining
        else:
            del self._options["counted_loops"]
        return True

    def clear_counted_loops(self):
        self.L.emu_clear_counted_loops(self.c)
        self._options.pop("counted_loops", None)

    @property
    def accelerated_steps(self):
        """Cumulative instructions elided, including across reset and restore."""
        return self.L.emu_accelerated_steps(self.c)

    # breakpoints and snapshots
    def add_breakpoint(self, addr):
        _range(addr)
        if self.L.emu_add_breakpoint(self.c, addr):
            raise ValueError(f"more than {MAX_BREAKPOINTS} breakpoints")
        self._breakpoints.add(addr)

    @property
    def breakpoints(self):
        return frozenset(self._breakpoints)

    def del_breakpoint(self, addr):
        _range(addr)
        if self.L.emu_del_breakpoint(self.c, addr):
            return False
        self._breakpoints.discard(addr)
        return True

    def state_size(self):
        """The length of save()'s bytes for this core's memory map."""
        return 32 + self.L.emu_state_size(self.c)

    def _digest(self, payload):
        # Writable bytes are state. Only immutable images constrain compatibility.
        config = (Path(self.L._name).parent.name, self._layout, sorted(self._options.items()),
                  self._mmio is not None)
        digest = hashlib.sha256(repr(config).encode())
        for base, size, writable in self._layout:
            if size and not writable:
                digest.update(self.peek(base, size))
        digest.update(payload)
        return digest.digest()

    def save(self):
        """The CPU state and every writable region the core owns, as bytes (read-only regions are not saved)."""
        n = self.L.emu_state_size(self.c)
        buf = ctypes.create_string_buffer(n)
        if self.L.emu_save(self.c, buf, n):
            raise RuntimeError("emu_save: size mismatch")
        payload = buf.raw
        return self._digest(payload) + payload

    def _validate_state(self, state):
        if len(state) != self.state_size():
            raise ValueError("snapshot does not fit this core")
        payload = state[32:]
        if self._digest(payload) != state[:32]:
            raise ValueError("invalid snapshot or incompatible build, layout, image or options")
        return payload

    def load(self, state):
        self._load_payload(self._validate_state(state))

    def _load_payload(self, state):
        self.mmio_error = None
        if self.L.emu_load(self.c, state, len(state)):
            raise ValueError("snapshot does not fit this core's memory map")

    snapshot = save
    restore = load

    def step(self):
        return self.run(1)

    # running
    def run(self, n, trace=False):
        """Run up to n steps. Returns the steps run, or (steps, trace rows) with trace=True; each row is
        (pc, [r0..r15], sp, rets, psr), the state before that step."""
        _unsigned(n, 64)
        buf = (ctypes.c_uint32 * (TRACE_WORDS * n))() if trace else None
        self.mmio_error = None
        done = self.L.emu_run(self.c, n, buf)
        if not trace:
            return done
        rows = []
        for k in range(done):
            w = buf[TRACE_WORDS * k:TRACE_WORDS * (k + 1)]
            rows.append((w[0], list(w[1:17]), w[17], w[18], w[19]))
        return done, rows

    def _machine_step(self, sleeping, rows):
        buf = (ctypes.c_uint32 * TRACE_WORDS)() if rows is not None else None
        self.mmio_error = None
        done = self.L.emu_machine_step(self.c, sleeping, buf)
        if done and rows is not None:
            rows.append((buf[0], buf[1:17], buf[17], buf[18], buf[19]))
        return done

    def run_raw_trace(self, n):
        """Run with the trace left as a flat ctypes array (fast path for long lockstep runs)."""
        _unsigned(n, 64)
        buf = (ctypes.c_uint32 * (TRACE_WORDS * n))()
        self.mmio_error = None
        done = self.L.emu_run(self.c, n, buf)
        return done, buf

    def set_limit(self, steps):
        """A run ends (status OK) once the step count reaches steps; 0 clears it."""
        _unsigned(steps, 64)
        self._limit = steps
        self._apply_limit()

    def _apply_limit(self):
        a, b = self._limit, self._deadline
        self.L.emu_set_limit(self.c, min(a, b) if a and b else a or b)

    def request_stop(self):
        self.L.emu_request_stop(self.c)

    @property
    def status(self):
        return self.L.emu_status(self.c)

    @property
    def error(self):
        return self.L.emu_error(self.c).decode()

    @property
    def steps(self):
        return self.L.emu_steps(self.c)

    # decode
    def decode(self, addr):
        """(form id, length in bytes) of the instruction at addr, or (None, 0)."""
        _range(addr)
        n = ctypes.c_int(0)
        f = self.L.emu_decode(self.c, addr, ctypes.byref(n))
        return (None, 0) if f < 0 else (self.L.emu_form_id(f).decode(), n.value)


def forms():
    """[(id, flags, opaque reason)] for every form, in table order."""
    L = lib()
    return [(L.emu_form_id(i).decode(), L.emu_form_flags(i), L.emu_form_opaque_reason(i).decode())
            for i in range(L.emu_form_count())]
