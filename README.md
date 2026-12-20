# pi32v2-emu

Run small JieLi pi32v2 programs from Python. The interpreter currently models the CPU. Peripherals and a board model are future work.

## Try it

Use little-endian Linux, Python 3.11 or newer, GNU make and GCC with libc and libm. Generation and CPU tests work offline using the included table and the Python standard library.

```sh
make build
make check
make demo-cpu
```

[The demo](examples/cpu.py) runs three hand-encoded instructions twice, restoring the same initial state before each run. Both runs end at PC 0x1006 after three steps with r0 equal to 12.

For use outside this checkout, run `python3 -m pip install .` in a virtual environment. For an offline install with setuptools (65+) and wheel already available, add `--no-build-isolation --no-index`. The package ships source. The first Core construction builds a shared library in `~/.cache/pi32v2_emu`. Set `PI32V2_EMU_BUILD` before import to choose another trusted, writable cache. The build key covers sources, compiler version, CC, CFLAGS, Python version and architecture. Use a fresh cache after system library changes.

## Test a routine

[The routine demo](examples/routine.py) builds a tiny program using the bundled encoder. It adds two words, writes the result through a pointer in r2 and returns it in r0. Run `make demo-routine` to see both calls and two expected errors.

```text
sum(5, 7) expected=12 actual=12 mem[0x2000]=12 pc=0x4000 steps=3
0x1000(4294967295, 2) expected=1 actual=1 mem[0x2000]=1 pc=0x4000 steps=3
spin: timeout at pc=0x1006 after 5 steps
missing: unknown symbol at pc=0x1000 after 0 steps
```

To check the failure path, change `add.rrr` to `sub.rrr` in a scratch copy of the demo. The first comparison exits unsuccessfully with the guest PC at the return trap.

```text
sum(5, 7) expected=12 actual=4294967294 mem[0x2000]=4294967294 pc=0x4000 steps=3
```

### Use your build

Export a contiguous flat image from your linked program. Use the runtime address of its first byte as `base`. Copy absolute routine addresses from the link map, keeping only functions in that image. For example, a function at byte offset 0x20 from base 0x1000 goes at 0x1020. Supply a name-to-integer mapping or use `parse_symbols` with one ASCII identifier and one 0x-prefixed address per line. Blank lines and # comments are allowed. Duplicate names in text fail. Entry and targets must be even and in the image. Check instruction boundaries yourself.

```python
from pathlib import Path
from pi32v2_emu import Program, parse_symbols

p = Program(Path("code.bin").read_bytes(), base=0x1000, entry=0x1020,
            ram=[(0x8000, 0x1000)], stack=(0x8800, 0x800), sentinel=0x4000,
            symbols=parse_symbols("sum 0x1020"))
start = p.core.snapshot()
assert p.call("sum", 5, 7, 0x8000, budget=100) == 12
assert p.core.peek(0x8000, 4) == bytes.fromhex("0c 00 00 00")
p.core.restore(start)
assert p.call(None, -1, 2, 0x8000) == 1
```

- Program owns a fresh Core with PC at entry, read-only image bytes and zeroed writable RAM. Each RAM pair is (base, byte count). Initialise required data with `core.poke`. Resolve relocations, startup dependencies and external calls yourself. Use plain flat memory with interrupts disabled and keep the layout fixed.
- This tests a limited integer convention. Call a symbol, absolute address or the entry (None). Up to four Python integers go into r0–r3 modulo 2³². The result is unsigned r0. SP starts at base plus byte count of the downward-growing stack, a word-aligned subrange of one RAM region. Stack bounds are checked at setup only. Provide enough space for guest pushes.
- Each call sets PC, SP, RETS and supplied registers. Other registers, guest control state and memory persist. Restore a known snapshot between independent cases, especially after interrupted routines. Host limits, pending stop requests and breakpoints can affect execution.
- RETS holds an unmapped even sentinel from 0 to 0x07fffffe. Any transfer there counts as return, including a direct jump or the last permitted step. The runner borrows an existing breakpoint there or temporarily adds one. A breakpoint on the target blocks entry. Other host breakpoints remain active.
- The default budget is 10,000 steps. Catch `CallError` and inspect `target`, `pc`, `steps` and `reason` for unknown symbols (current PC), breakpoints, faults, idle, stop requests, an early absolute step limit or timeout. Exhausting the budget elsewhere counts as timeout even if another stop would trigger before the next instruction. Invalid layouts, numeric targets and arguments raise ValueError or TypeError.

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
- A memory callback receives address, width in bytes, a write flag and the written value (None on reads). Return an integer on read, None after a write, or False to fault. Exceptions and malformed read results fault the access and set `mmio_error`. The next run (including step or raw trace), reset or successful restore clears that exception.
- `set_reg("r1", value)` writes a 32-bit register. `r` returns a copy of r0 through r15. `run(n)` returns completed steps, with a parallel pair counting as one. `steps` is cumulative. Use small bounds, especially with `trace=True`, which allocates for the whole budget and returns a count and pre-step rows.
- Check `status` for OK, BREAK, FAULT, IDLE or STOPPED. Inspect `pc` and `error` before the next run. A breakpoint at the starting PC is bypassed to allow resuming. Inspect `breakpoints` and remove with `del_breakpoint(address)`.
- Interrupts start disabled. Use `irq_setup(vector_base, swi_base)`, `irq_config(index, enable, priority)` and `irq_line(index, level)`. See [entry and gate rules](pi32v2_emu/emu.h) and [synthetic handlers](tests/test_core.py).
- `snapshot()` and `restore(data)` (also `save` and `load`) cover CPU state and writable memory. Python verifies the build key, ordered layout, read-only image, configuration and payload checksum before calling the size-checked C restore. Writable code reverts with RAM. Breakpoints, host limits, external time and callback state stay with the host. The bytes are local to a compatible build. Use trusted inputs only and one thread per core.

## Coverage and limits

`forms()` lists all 1,165 table forms with flags and translation diagnostics. Tests decode and re-encode 6,093 examples. The generator handles 554 forms. Of the 611 flagged opaque, the interpreter also handles stm.pre1 and ldm.pre1 and treats trigger as a no-op. The other 608 fault with a form ID and address. These counts describe dispatch coverage. They do not establish hardware accuracy. Interrupt behaviour is inferred, several cache operations are no-ops and timing is measured in steps.

The C API retains optional register, interrupt mask, P33 and timer hooks, off by default. Device integration and loop acceleration are outside this CPU package. There is no sandbox or hardware access.

See [licensing and table provenance](NOTICE.md).

## Host configuration limits

Python rejects invalid configuration before changing the core. Boolean switches accept 0 or 1. Addresses and region sizes are unsigned 32-bit integers and each range must fit without wrapping.

- Register indices span 0–38. Register values wrap modulo 2³². Step counts, absolute limits, skipped steps and tick timestamps are unsigned 64-bit values. A zero limit disables the absolute stop.
- Both code alias ranges must fit. Zero size disables translation. The interrupt table spans 256 bytes. IRQ indices span 0–63, priorities 0–7 and the base of the four software IRQs 0–60.
- MMU page shifts span 0–31. The valid bit and page mask are 16-bit fields. The virtual window, two-byte entries for all covered pages and all selectable physical pages must fit. A zero table address disables translation.
- The optional P33 window spans 256 bytes with register indices 0–1023. The tick window spans 12 bytes with three unsigned 32-bit registers. IPMASK selects the word containing its address and stores seven backing bytes packed into an unsigned 56-bit value.
