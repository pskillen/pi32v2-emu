# pi32v2-emu

Run small JieLi pi32v2 programs from Python. The interpreter currently models the CPU. A routine runner, peripherals and a board model are future work.

## Try it

Use little-endian Linux, Python 3.11 or newer, GNU make and GCC with libc and libm. Generation and CPU tests work offline using the included table and the Python standard library.

```sh
make build
make check
make demo-cpu
```

[The demo](examples/cpu.py) runs three hand-encoded instructions twice, restoring the same initial state before each run. Both runs end at PC 0x1006 after three steps with r0 equal to 12.

For use outside this checkout, run `python3 -m pip install .` in a virtual environment. For an offline install with setuptools (65+) and wheel already available, add `--no-build-isolation --no-index`. The package ships source. The first Core construction builds a shared library in `~/.cache/pi32v2_emu`. Set `PI32V2_EMU_BUILD` before import to choose another trusted, writable cache. The build key covers sources, compiler version, CC, CFLAGS, Python version and architecture. Use a fresh cache after system library changes.

## CPU interface

```python
from pi32v2_emu import BREAK, Core

cpu = Core()
cpu.map(0x1000, 0x100, writable=False)
cpu.poke(0x1000, bytes.fromhex("41 25 42 27 90 1c"))
cpu.pc = 0x1000
cpu.add_breakpoint(0x1004)
assert cpu.run(10) == 2 and cpu.status == BREAK
assert cpu.decode(cpu.pc) == ("add.rrr", 2)
assert cpu.step() == 1 and cpu.get_reg("r0") == 12
```

- Use disjoint, even-aligned 32-bit regions of positive even size. Host `poke` can initialise read-only regions. `peek(address, size)` returns bytes. Guest unmapped accesses and read-only writes fault unless handled by a callback registered with `set_mmio`.
- `set_reg("r1", value)` writes a 32-bit register. `r` returns a copy of r0 through r15. `run(n)` returns completed steps, with a parallel pair counting as one. `steps` is cumulative. Use small bounds, especially with `trace=True`, which allocates for the whole budget and returns a count and pre-step rows.
- Check `status` for OK, BREAK, FAULT, IDLE or STOPPED. Inspect `pc` and `error` before the next run. A breakpoint at the starting PC is bypassed to allow resuming. Inspect `breakpoints` and remove with `del_breakpoint(address)`.
- Interrupts start disabled. Use `irq_setup(vector_base, swi_base)`, `irq_config(index, enable, priority)` and `irq_line(index, level)`. See [entry and gate rules](pi32v2_emu/emu.h) and [synthetic handlers](tests/test_core.py).
- `snapshot()` and `restore(data)` (also `save` and `load`) cover CPU state and writable memory. Python verifies the build key, ordered layout, read-only image, configuration and payload checksum before calling the size-checked C restore. Writable code reverts with RAM. Breakpoints, host limits, external time and callback state stay with the host. The bytes are local to a compatible build. Use trusted inputs only and one thread per core.

## Coverage and limits

`forms()` lists all 1,165 table forms with flags and translation diagnostics. Tests decode and re-encode 6,093 examples. The generator handles 554 forms. Of the 611 flagged opaque, the interpreter also handles stm.pre1 and ldm.pre1 and treats trigger as a no-op. The other 608 fault with a form ID and address. These counts describe dispatch coverage. They do not establish hardware accuracy. Interrupt behaviour is inferred, several cache operations are no-ops and timing is measured in steps.

The C API retains optional register, interrupt mask, P33 and timer hooks, off by default. Device integration and loop acceleration are outside this CPU package. There is no sandbox or hardware access.

See [licensing and table provenance](NOTICE.md).
