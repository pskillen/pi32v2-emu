# pi32v2-emu

Run small JieLi pi32v2 programs from Python. Use the CPU alone or wire devices to a deterministic machine. The AC695N model includes timers and selected peripherals.

## Try it

Use little-endian Linux, Python 3.11 or newer, GNU make and GCC with libc and libm. Generation and CPU tests work offline using the included table and the Python standard library.

```sh
make build
make check
make demo-cpu
make demo-machine
```

[The demo](examples/cpu.py) runs three hand-encoded instructions twice, restoring the same initial state before each run. Both runs end at PC 0x1006 after three steps with r0 equal to 12.

For use outside this checkout, run `python3 -m pip install .` in a virtual environment. For an offline install with setuptools (65+) and wheel already available, add `--no-build-isolation --no-index`. The package ships source. The first Core construction builds a shared library in `~/.cache/pi32v2_emu`. Set `PI32V2_EMU_BUILD` before import to choose another trusted, writable cache. The build key covers sources, compiler version, CC, CFLAGS, Python version and architecture. Use a fresh cache after system library changes.

## Open the interactive Mini

Run `make viewer` in this checkout or `python3 -m pi32v2_emu.viewer_mini`
after installation. The desktop window needs a graphical session and a
Python interpreter with GTK 4 and GdkPixbuf introspection, PyGObject and
Cairo integration. On Ubuntu these are provided by `gir1.2-gtk-4.0`,
`gir1.2-gdkpixbuf-2.0`, `python3-gi` and `python3-gi-cairo`. A virtual
environment may lack access to system bindings. No GUI libraries are needed
for the emulator or `python3 -m pi32v2_emu.viewer_mini --check`.

Hold the Up arrow or the **Up** button. The guest turns its blue square
green on the next scan. The other buttons demonstrate key levels. Tab to a
key and hold Space to operate it without a mouse. Losing window focus
releases all keys. After focus loss or reset, held keyboard shortcuts stay
disarmed until the window sees a key-up. If you let go elsewhere, press and
release the indicated key once to rearm it. Space and Return operate the
focused keypad button first, then fall back to any assigned shortcut.

Pause freezes execution but still accepts key changes.
Step requests one instruction. Reset releases keys and leaves the display
blank and paused until you run the guest again. The demo runs one scan per
tick without a real-time target.

Try `python3 -I examples/panel.py` for a different [session](#viewer-sessions)
with a 96×40 display. Hold the arrows on the picture or the keyboard to
move the bar at a target of 60 positions per second. The viewer reads
local in-memory pixels and sends key levels only to the session.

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

### Compile and link the example

With a trusted pi32v2 LLVM installation, run this optional check from the source tree.

```sh
make check-compiled PI32V2_LLVM=/absolute/path/to/bin
```

Tested with [pi32v2-llvm 23.1.5-5](https://github.com/jvitkauskas/pi32v2-llvm/releases/tag/pi32v2-23.1.5-5)
for Linux x64 (archive SHA-256 `a20e257b840eb6b212761bfa93a7f3804502940d0035d62790da3d42fefa31e3`).
Supply clang, ld.lld, llvm-readobj, llvm-objcopy and llvm-objdump from that toolchain.
The target downloads nothing and fails if tools are missing. Ordinary tests and CI use synthetic
inputs to check the driver and require only the usual host build tools.

[The driver](examples/compiled.py) compiles [sum.c](examples/sum.c) for r3 at -Oz and links
with [sum.ld](examples/sum.ld) in two fresh directories. It checks the ELF entry, functions,
section layout and link map, extracts the flat image and compares bytes and symbols across builds.
The checks assume this specific linker layout and LLVM output format. Inspect the printed
disassembly for a call to sum followed by an increment and a return. The tested build puts
sum at 0x1000 and increment_sum at 0x1006.

For 5 and 7, both routines store 12 through r2. The caller returns 13. The check restores
a snapshot for each case, tests wraparound, checks neighboring memory and SP, breaks inside
the nested call and exercises a one-step timeout. Expect “12 calls passed”. In a scratch
copy, change the caller's increment to 2 and rerun to see the return-value check fail.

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

- Program owns a fresh Core with PC at entry, read-only image bytes and zeroed writable RAM. Each RAM pair is (base, byte count). Initialise required data with `core.poke`. Resolve relocations, startup dependencies and external calls yourself. Use plain flat memory with interrupts disabled and keep the layout fixed. Changing Core mappings, adding MMIO callbacks or enabling address translation after construction can invalidate Program’s stack, image and return checks.
- This tests a limited integer convention. Call a symbol, absolute address or the entry (None). Up to four Python integers go into r0–r3 modulo 2³². The result is unsigned r0. SP starts at base plus byte count of the downward-growing stack, a word-aligned subrange of one RAM region. Stack bounds are checked at setup only. Provide enough space for guest pushes.
- Each call sets PC, SP, RETS and supplied registers. Other registers, guest control state and memory persist. Restore a known snapshot between independent cases, especially after interrupted routines. Host limits, pending stop requests and breakpoints can affect execution.
- RETS holds an unmapped even sentinel from 0 to 0x07fffffe. Any transfer there counts as return, including a direct jump or the last permitted step. The runner borrows an existing breakpoint there or temporarily adds one. A breakpoint on the target blocks entry. Other host breakpoints remain active.
- The default budget is 10,000 steps. Catch `CallError` and inspect `target`, `pc`, `steps` and `reason` for unknown symbols (current PC), breakpoints, faults, idle, stop requests, an early absolute step limit or timeout. Exhausting the budget elsewhere counts as timeout even if another stop would trigger before the next instruction. Invalid layouts, numeric targets and arguments raise ValueError or TypeError.

### Find the first difference

Run `make demo-trace` to replay the same call twice and compare it with a subtraction.
The first difference appears at row 1, PC 0x1002. The arithmetic at 0x1000 has already
run, so r0 now holds 12 in one run and 2 in the other. Both calls finish at the
expected return breakpoint. The [example](examples/trace.py) also checks the stored word.

```python
from pi32v2_emu.debug import first_difference

left, right = [], []
p.core.restore(start)
p.call("sum", 5, 7, 0x8000, budget=100, trace=left)
p.core.restore(start)
p.call("sum", 6, 7, 0x8000, budget=100, trace=right)
assert first_difference(left, right).changes["r0"] == (5, 6)
```

Use the Program and snapshot from “Use your build”. Pass a fresh empty list and an explicit
budget of 1–4096. The ordinary 10,000-step default exceeds the trace cap. Calls still
return r0 or raise CallError. On failure the list contains the completed steps before
the stop. A faulting instruction has no row. Capture the exception, CPU status, error,
final PC and relevant memory before another run. Equal traces can have different final effects.

Each row is `(pc, [r0, …, r15], sp, rets, psr)` before one instruction or parallel pair.
`first_difference` also accepts Core and Machine trace lists. It returns None for equal rows
or a Difference with zero-based index, left_pc, right_pc and changes mapping field names
to value pairs. A missing row has PC None and an empty changes mapping. Rows contain
no instruction bytes. Decode against the original fixed image when explaining earlier PCs.
Machine idle jumps add time without rows. See `make demo-mini` for separate chip-select
edges from board.events with model clocks alongside the final run time.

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

### Optional counted loops

For a known loop in flat memory, call `cpu.add_counted_loop(head)` after loading its code. No heads are enabled by default. The exact sequence is three 16-bit instructions, using the same register from r0 to r7 throughout.

```python
from pi32v2_emu import Core
from pi32v2_emu.encoding import enc

cpu = Core()
cpu.map(0, 6)
cpu.poke(0, enc("nop") + enc("add.ri.neg7", r=3, n=127) + enc("bnez", r=3, n=253))
cpu.add_counted_loop(0)
cpu.set_reg("r3", 100)
assert cpu.run(300) == 300 and cpu.pc == 6
assert cpu.accelerated_steps > 0
```

The addition decrements the counter modulo 2³². The branch returns six bytes from its end when the result is nonzero. An initial zero therefore takes 2³² trips to exit. Supply a bounded budget as usual. Registration accepts up to eight distinct even heads, including zero. All six bytes must fit one executable flat region and the fall-through address must fit 32 bits. Invalid code, addresses and capacity overflow raise ValueError. Re-registering a valid head is harmless. Inspect `counted_loops`, use `del_counted_loop(head)` (False if absent) or `clear_counted_loops()`. The set survives reset and must match for Python snapshot restore.

At each registered head, `Core.run` checks live bytes again, so modified code runs normally unless it still matches a supported loop. It only batches whole trips within the remaining budget and absolute limit. The last trip in each batch runs normally to set flags and PC. Tracing, breakpoints inside the loop, code redirection within it, repeat and conditional contexts, enabled pending IRQs and active handlers prevent batching. `Machine.run` keeps its single-instruction scheduling. The opt-in `run_batches` method can use counted loops. For an external scheduler, bound each call by the next event.

The host diagnostic `accelerated_steps` counts instructions elided over the Core's lifetime, including across reset and restore. Guest steps and time still include them. A pending stop is checked before a batch. A stop arriving during one can wait up to 3,072 guest instructions for the next poll, possibly in the next run. Only the stop request can be sent concurrently. Keep other operations on one thread.

## Coverage and limits

`forms()` lists all 1,165 table forms with flags and translation diagnostics. Tests decode and re-encode 6,093 examples. The generator handles 554 forms. Of the 611 flagged opaque, the interpreter also handles stm.pre1 and ldm.pre1 and treats trigger as a no-op. The other 608 fault with a form ID and address. These counts describe dispatch coverage. They do not establish hardware accuracy. Interrupt behaviour is inferred, several cache operations are no-ops and timing is measured in steps.

The C API retains optional register, interrupt mask, P33 and timer hooks, off by default. AC695N selects individual hooks explicitly. There is no sandbox or hardware access.

See [licensing and table provenance](NOTICE.md).

## Host configuration limits

Python rejects invalid configuration before changing the core. Boolean switches accept 0 or 1. Addresses and region sizes are unsigned 32-bit integers and each range must fit without wrapping.

- Register indices span 0–38. Register values wrap modulo 2³². Step counts, absolute limits, skipped steps and tick timestamps are unsigned 64-bit values. A zero limit disables the absolute stop.
- Both code alias ranges must fit. Zero size disables translation. The interrupt table spans 256 bytes. IRQ indices span 0–63, priorities 0–7 and the base of the four software IRQs 0–60.
- MMU page shifts span 0–31. The valid bit and page mask are 16-bit fields. The virtual window, two-byte entries for all covered pages and all selectable physical pages must fit. A zero table address disables translation.
- The optional P33 window spans 256 bytes with register indices 0–1023. The tick window spans 12 bytes with three unsigned 32-bit registers. IPMASK selects the word containing its address and stores seven backing bytes packed into an unsigned 56-bit value.

## Machines

[Run the timer guest](examples/machine.py) with `make demo-machine`. It programs TIMER1 and sleeps. The timer starts at clock 1 with a period of 10. At clock 11 the IRQ is pending. Two instructions acknowledge the timer and return at clock 13. Only five instructions ran.

`Machine()` owns a fresh Core. Use `map_ram(base, size)`, `map_rom(base, image_bytes)` and `alias(base, target_base)` to create disjoint flat regions. Aliases share the whole target and its permissions. Use `core.poke` for initialization, including ROM. By default, device DMA through `dma_read(address, size)` and `dma_write(address, bytes)` must fit one flat region, with positive length and write permission for writes. Guest writes to ROM, gaps and refused accesses fault. Inspect `core.error` and `core.mmio_error` before continuing.

Use `run(budget, until=None, trace=False, idle_jumps=10000)` or `step()` for one instruction. The result has reason, steps completed in this call, absolute now, pc and optional Core-format trace rows. Model time counts one clock per instruction or pair plus idle jumps. Device events run in registration order at each boundary, including the final one. A sleeping CPU advances to the next event or absolute deadline. Only a deliverable IRQ wakes it. Stops include

- `time` at the deadline, then `budget` when no steps remain. Zero budget still processes due events.
- `idle` when asleep without another event or deadline, and `idle_limit` when the jump allowance runs out.
- `limit` for the Core absolute step limit, `stop` for a pending request, `break` before an instruction including the initial PC or IRQ handler, and `fault` on guest failure. Remove a breakpoint to continue.

Set registers and host controls through `machine.core`. Leave execution, layout, MMIO dispatch, native configuration and restore to Machine. Keep runs small and single-threaded. There is no built-in mask ROM. To model a known call, set a breakpoint on its address, check the stop PC, perform a bounded host operation using DMA and set PC to the guest return address. Host operations cost zero clocks. Bound the total number of such calls separately.

### Opt-in scheduling for cooperating devices

Use `machine.run_batches(budget, until=None, trace=False)` only when all devices report stable absolute deadlines. Whenever a callback creates or advances a deadline, call `self.h.event_changed()` before returning. The current instruction completes first. The temporary limit only shortens the current slice and leaves the host step limit in place. Use ordinary `run` for arbitrary devices. A machine still sleeping from `run` must wake there first.

This method returns the same result type with different scheduling rules.

- Check the budget, then the absolute time bound, then service due devices in ascending base-address order. Events exactly at a stopping boundary wait for a subsequent call with remaining time and budget. Tick callbacks may schedule other devices strictly in the future.
- Execute a `Core.run` slice up to the nearest bound. Each slice resumes through a breakpoint at its starting PC. Breakpoints reached inside the slice or on interrupt entry still stop execution. Handle stops outside the method and bound any retries. Trace uses the same slice boundaries with counted-loop acceleration disabled. Keep traced budgets small because Core allocates a buffer for the requested slice.
- Idle advances immediately to the next event even on the last instruction. With no event or an earlier time bound, it returns `time` at the supplied bound, or `idle` if neither exists. Execution can resume without an IRQ. Each jump consumes an idle instruction from the budget.

### Opt-in data windows

`machine.set_fallback(Plain())` attaches one device at offset zero for otherwise unmapped data. With this option the device covering the first address handles the whole MMIO transfer, including a crossing into another device or gap. The fallback gets absolute addresses. Flat overlaps, address overflow and instruction fetches from devices or gaps still fault. The fallback participates in events and snapshots.

To expose a translated DMA window, override `Device.dma_span(off, size, write)`. Return a flat address and the positive number of bytes covered from this offset, up to the remaining size. Translation must be deterministic and side-effect free. A request must fit a single device and at most 1 MiB. Machine checks all spans and write permissions before copying in order. Spans cannot point to devices. Gaps and fallback storage are inaccessible to DMA.

### Add a device

```python
from pi32v2_emu import Device, Machine

class Alarm(Device):
    deadline = None

    def write(self, off, size, value):
        if off or size != 4:
            return False
        self.h.set_irq(7, False)
        self.deadline = self.h.now + value if value else None

    def next_event(self):
        return self.deadline

    def tick(self):
        self.deadline = None
        self.h.set_irq(7, True)

    def save(self):
        return self.deadline

    def load(self, state):
        self.deadline = state

machine = Machine()
alarm = machine.add_device(0x1000, 4, Alarm())
```

Register each Device instance once. `attach` sets h and base. Reads take a byte offset and width and return an integer. Writes also take a value and return None. Return False to refuse either operation. `Plain()` is little-endian read-back storage. Use one producer per interrupt line. Return an absolute unsigned 64-bit deadline or None from `next_event`. A tick must clear or advance its own deadline beyond now. Keep callbacks bounded and schedule other devices strictly in the future. During execution, nested calls to the same machine’s `run`, `step` or `run_batches` raise ValueError. An uncaught exception in an MMIO callback faults the access. Never run the underlying Core directly from a callback.

`snapshot()` returns an opaque handle valid only on its originating machine. Keep it alive for repeated `restore(handle)`. Handles hold CPU, writable memory, IRQ state, skipped time, sleep and device data. A foreign or malformed handle, changed device schema or configuration, changed image, Core layout, build or options fails before loading. There is no file format. Store all mutable state including deadlines in deepcopy-safe values from `save`. Supply fixed configuration through `config()` and bump `schema` when changing the state format. Trusted devices must accept their own saved state in `load` without raising, triggering callbacks or changing other devices. Host limits, breakpoints and observers stay attached. Restore clears stop requests. Host output already observed stays visible and can repeat on replay. UART history belongs to device state.

### Reusing state in another local machine

Use `export_state()` and `import_state(data)` between runs for a trusted local cache. For example, to resume the same guest in a new instance:

```python
from pi32v2_emu import Mini
from pi32v2_emu.encoding import enc

image = enc("idle")
first = Mini(image, base=0x400000, history=8)
first.set_key("UP", True)
first.run(5, until=10)
data = first.export_state()
second = Mini(image, base=0x400000, history=8)
second.import_state(data)
assert second.now == 10 and second.keypad.pressed == {"UP"}
```

The version 1 export is an opaque tuple of detached data. A trusted caller can store it and supply it in another process with the same build. Preserve exact types, dictionary order and contents. Never decode untrusted cache data. The checksum detects accidental corruption and provides no authentication. Keep the package sources fixed while running.

- Compatibility checks include the source bytes of the CPU binding, Machine, AC695N, buses and Mini, plus Core's existing build key, ordered mapping, read-only image and options including registered loop heads and native notifications. Machine and ordered devices bind module and qualified class names, schema, fixed configuration, address ranges and fallback role. Nested parts, SPI slaves and event history capacity must match. Recreate equivalent wiring and observers locally. Callback objects stay on the recipient.
- State includes writable memory, CPU and device state, skipped clocks and sleep. Restore retains the recipient's limits and breakpoints, clears stop requests and Core diagnostics, and preserves its live snapshot handles. Repeated imports do not share mutable state. Import, export and token restore reject calls during execution.
- Custom profiles and devices should return fixed options from `config()` and change `schema` on incompatible changes. Include all relevant external wiring and model versions in the caller's cache key. Custom implementations are identified by name and declared contract. Use stable importable names across processes. For transfer, config and saved data must be acyclic trees of exact built-in None, bool, int, str, bytes, list, tuple and dict values. Use bytes for buffers. Avoid shared object identity and keep dictionary order deterministic.
- A mismatched or damaged export raises ValueError before device loading. Trusted devices must save without side effects, load silently without relying on peer or CPU state, and always accept their own saved values. If a load raises, Machine reloads the affected devices' previous values in reverse order before propagating the exception. Discard the target if a device violates this contract. Recreate stale caches from a fresh boot.

### AC695N coverage

`AC695N(image_bytes, base=..., entry=..., adc_values={3: 420}, efuse=None, native=())` maps a read-only program at a caller-selected address, defaulting entry to base. The caller sets up registers, stack, vectors and IRQ enables. These inferred conventions support synthetic tests, with no boot or cycle-accuracy guarantee.

- RAM occupies 0 through 0x2ffff. Instruction fetches use its alias at 0x2000000. The vector table starts at 0x2bf00, software IRQs at 60. At CORE + 0x100 each four-bit IRQ field holds enable in bit 0 and priority above it. IPMASK lives at +0x1a8.
- Model clock 48 MHz. TIMER0 polls, TIMER1 signals IRQ 5 at PRD. Clock source 2 halves the rate and the divider codes are 1, 4, 16, 64, 2, 8, 32 and 128. CON bit 14 clears pending. Core tick at +0xec signals IRQ 3 after PRD + 1 counts.
- MMU_REGS + 4 selects a RAM table of 16-bit entries for 128-byte virtual pages. Bit 13 means valid and the low 13 bits select a flat page. Zero disables the table. Invalid accesses fault.
- ADC completes immediately on IRQ 23 with synthetic channel values, default 512. UARTs 0–2 transmit immediately on IRQs 18–20 and keep the last 4096 bytes. P33 models three-byte serial frames, register watches, a reset counter and optional synthetic eFuse read bytes. No external I/O.
- See [register addresses](pi32v2_emu/ac695n.py). Use aligned word transfers for control registers. Optional `native` names are `tick`, `ipmask`, `mmu` and `p33`. Native MMU reserves the low MiB for flat targets. Native P33 excludes eFuse and requires guest transfers for link access. Register watchers before taking snapshots. Native hooks also run during instruction tracing. Use the default Python models for observing MMIO. Plain storage uses Python unless you explicitly map native register storage.

### Composing register banks and timed input

Import these optional models from `pi32v2_emu.ac695n` and attach them to a `Machine` at the required addresses with `add_device(base, size, device)`. The default AC695N mappings and transmit-only UARTs are unchanged.

- `Bits(forced, cleared=...)` takes dictionaries of byte offsets to byte masks. Reads apply forced bits first, then clear bits. Writes retain the original bytes.
- `JlDebug(toggle)` stores bytes with a status byte at offset 4. Writes starting there with the selected low byte toggle status between zero and one. This model does not enforce protection windows.
- `JlCrc()` uses CRC-16/XMODEM. Set or read the 16-bit accumulator at +4. Each write at +0 feeds its low byte.
- `JlUartRx(irq=None, clock=48_000_000)` extends the transmit bank. Map at least 44 bytes. Set `on_send` to a bounded local function taking transmitted bytes and the calculated baud rate. It may enqueue a response during execution. Do not reenter the scheduler. Exceptions fault guest transfers after the transmitted bytes have been recorded. A stop requested inside MMIO follows the Core callback fault and pending-stop rules.

For example, inject two bytes at 9600 baud with a 500-count receive timeout:

```python
from pi32v2_emu import Machine
from pi32v2_emu.ac695n import JlUartRx
from pi32v2_emu.encoding import enc

m = Machine()
m.map_rom(0, enc("idle"))
m.map_ram(0x100, 16)
u = m.add_device(0x1000, 48, JlUartRx())
for offset, value in [(8, 1249), (0x10, 500), (0x1c, 0x100), (0x24, 16), (0, 1)]:
    u.write(offset, 4, value)
u.receive(b"hi", 9600)
m.run(2, until=100500)
assert m.dma_read(0x100, 2) == b"hi"
```

`receive(data, baud, delay=0)` accepts nonempty bytes or bytearray, positive integer baud and nonnegative integer delay in model clocks. Each group becomes due after delay plus ten bit times per character (rounded down per character, at least one clock) plus the timeout at +0x10. Transfers complete as groups in submission order. Queue limits are 4096 groups and 1 MiB total. New deadlines notify the batch scheduler. A failed DMA raises at the event boundary and leaves the group queued for retry.

The modeled baud divisor is four times (+8 register value plus one), plus bits 5–4 of +4. When control bit 0 is clear or baud differs by more than 3% of the injected rate, bytes are lost. The DMA buffer starts at +0x1c and uses the length at +0x24. The end register is stored only. Excess bytes increment `lost`. A start-address write or control bit 7 resets the pointer, preserving the last count at +0x28. Full and timeout flags are control bits 14 and 11, enabled for IRQ by bits 3 and 5 and cleared by bits 12 and 10. Pending input, pointer, counters and TX history travel with state. Recreate the observer and any peer state locally.

### Native register storage and translated DMA

After `set_fallback(Plain())`, use `map_plain(base, size)` for an unused, disjoint, even-aligned and even-sized read-back range. The native `emu_map_data` mapping and its aliases support data access and snapshots but reject instruction fetch, decode and counted-loop registration. Guest data transfers between the original native range and fallback bytes retain first-address MMIO semantics. Crossings into RAM, ROM or aliases fault. DMA requires a single flat range here. Use Machine DMA to inspect the mapped bytes directly.

Pass `mmu_dma=True` to AC695N to enable DMA through its virtual pages. For a custom machine, attach a `JlMmuRegs(native)` bank of at least eight bytes, then one `JlMmu(regs, dma=True)` window aligned and sized in 128-byte pages. Provide a flat table in the low 192 KiB. With native translation keep the low MiB reserved for flat targets. Optionally call `regs.map_word()` on an attached native bank to keep its first four bytes in non-executable storage. Translated DMA checks each page span against flat physical memory before copying and refuses writes to read-only destinations. Ordinary MMIO registers remain outside DMA.

## Run the Mini example

From the checkout, run `make demo-mini`. To save the last frame locally, run
`python3 -I examples/mini.py --png up.png`. No board, image download or display server is required.

The [guest](examples/mini.py) sets the row outputs and samples PC4 once. A low bit picks
a green pixel buffer in RAM, a high bit picks blue. The program drives PB5 and P33 port R,
sends the column and row windows and starts an 8,192-byte SPI1 DMA. The LCD model interprets
those bytes. The host checks every pixel after restoring the same blank snapshot for released,
UP, DOWN and UP again. Expect a 64 by 64 square at (32,32), black elsewhere, and an ordered
low/high select pulse. Both runs reach idle after 149 instructions.

For a program of your own, supply its bytes and mapped address. This small example exercises
timed input while an idle guest sleeps.

```python
from pi32v2_emu import Mini
from pi32v2_emu.encoding import enc

board = Mini(enc("idle"), base=0x400000, battery=512, history=64)
board.receive(rssi=177, status=2)
start = board.snapshot()
board.set_key("UP", True)
board.run(10)
board.restore(start)
result = board.press("DOWN", 48000)
assert result.now == 48000 and not board.keypad.pressed
```

* `set_key(name, bool)` changes the level without executing instructions. Use it before
  a one-shot scan. `press(name, counts)` advances by up to a positive integer number of model
  clocks, releasing even on early stop. See [KEYS](pi32v2_emu/mini.py) for case-sensitive names.
  PA6–9 drive rows and PC2–5 sense active-low columns. Four keys connect directly to ground.
  There is no PTT input, debounce or ghosting.
* `gpio.watch(pin, fn)` and `p33.watch(register, fn)` call observers synchronously on changes.
  Pin numbers are 16 times the port index plus bit, starting with A at zero.
  `board.events` retains the last `history` GPIO changes as (clock, pin, level), disabled by
  default. Restore rewinds that buffer and all modeled state, including pending bus bytes.
  Callbacks stay attached and receive no restore edges. External logs remain caller-owned.
* `board.lcd.frame` holds 128 × 128 row-major RGB565 integers. `pixel(x, y)` and
  `region(x, y, width, height)` use top-left coordinates and return a word and a flat tuple
  respectively. `png()` returns bytes. The fixed orientation assumes a 32-column controller
  offset, inclusive windows (2A/2B hex), memory write (2C), high byte first, x increasing first.
  Other display commands are counted only. PB5 selects the panel, P33 register 0x99 bit 1
  selects data when high.
* `set_battery(0..1023)` sets raw ADC channel 6. `receive` supplies raw 9-bit RSSI
  (register 0x67) and 16-bit status (0x0C). The inferred serial model samples PC0 on rising
  PA10 while PC1 is low, MSB first, one address byte (bit 7 for read) then 16 bits.
  `rf.writes` retains recent register writes and `rf.tx_writes` counts two recognized
  state values. There is no physical RF, tuning, signal processing or safety guarantee.

### Bus assumptions

GPIO starts at 0x1E5000 with a 64-byte port stride. Use word accesses at offsets 0, 4, 8,
16 and 20 for output, input, direction (1 for input), pull-up and pull-down. Undriven
inputs default high unless pulled down alone. Selects start high, other outputs low.
SPI0 and SPI1 at 0x1E1C00 and 0x1E1D00 use control, baud, byte buffer, DMA address and
byte count at offsets 0, 4, 8, 12 and 16. Control bits 12/14/15 mean receive, clear done
and done. Transfers complete immediately without IRQ. Mini DMA requires one flat span up to
1 MiB. Unselected reads return 0xff. Simultaneous responses combine by bitwise AND.

PD3 selects the erased 1 MiB SPI0 NOR, PA3 the erased 2 MiB SPI1 NOR. Both have synthetic IDs
and independent storage from the executable image. Inspect `int_flash.writes` and
`ext_flash.writes` for (opcode, start, exclusive end). Enable writes (06 hex) before
page program (02), erase (81/20/52/D8) or chip erase (60/C7). Deselect commits the
operation. Programs clear bits and wrap within 256-byte pages. Reads (03/0B), ID (9F),
status (05), write disable (04) and ID response (AB) are modeled. Protection, busy timing
and power states are omitted. Bound guest execution and transaction sizes for trusted
inputs, as open transactions and write histories can grow.

The demo compares reference peripherals with explicit `native=("tick", "ipmask", "p33", "mmu")`.
Only P33 is actively exercised among those accelerators by the square program. GPIO,
SPI and pin devices use the same Python callbacks in both modes. These inferred models
support deterministic tests without claiming electrical or cycle accuracy.

### Compose a custom bus

The components in [buses.py](pi32v2_emu/buses.py) and [mini.py](pi32v2_emu/mini.py)
also work on a plain Machine. Choose the following options when wiring the devices.
Mini keeps the defaults described above.

* By default GPIO checks all watched pins in registration order, including indirect
  changes from other ports and key presses. With `JlGpio(port_edges=True)`, a register
  write checks only its port in ascending pin order. Callbacks on each pin run in
  registration order. Input reads always sample current levels. `watch(pin, fn, role="select")`
  includes that pin and role in the ordered state compatibility check. Use a
  unique role per handler on the pin. Built-in RF clock and select handlers and
  Mini chip selects participate automatically. Leave the role out for passive
  observers. In global mode the first registration establishes pin order, so add
  passive observers after wiring to keep stateful pins in the same order.
  If a callback raises, GPIO completes the remaining notifications for the
  accepted write before propagating the first error.
* `Keypad(gpio, rows=(4, None), cols=(18,), keys={"X": (0, 0), "Y": (1, 0)})`
  connects X via pin 4 and Y directly to ground. Use `down(key)`, `up(key)` or
  `up()` to release all keys. Rows and columns must use distinct pins.
* `RfChip(gpio, idle={7: 3}, read_policy=sample, policy_id="script-v1")` supplies
  defaults for unwritten ordinary registers. The optional `sample(chip, register, value)`
  returns a 16-bit integer. A serial read latches it once after the address byte.
  Use this to script signal strength and status while keeping the pin protocol.
* `JlSpi(slaves, bulk=True)` permits one selected slave to accept TX DMA through
  `xfer_many(data)`. Only offer this method when it reproduces byte transfers
  with stable selection and no per-byte observers. Multiple selected slaves,
  byte I/O and RX always clock individually. `Lcd` supports block writes, including
  fragments that split a pixel. `Lcd(first_col=0)` starts the initial window at
  controller column zero, keeping the visible offset.
* `JlSpi(slaves, rx_transform=convert, transform_id="format-v1")` passes a nonempty
  RX DMA block to `convert` after clocking. Return exact `bytes` of equal length.
  Invalid destinations fail before clocks, including across translated DMA pages.
  If conversion fails, memory stays untouched and DONE stays as it was. Count,
  slave activity and clocks remain observable. Zero length sets DONE without a call.
* `SpiNor(data, jedec, streaming=True)` clears bits as each program byte arrives.
  Erases, write reports and WEL clearing still occur on deselection. A fresh
  controller over the same bytearray retains those bits and drops the open command.
  In this mode 01/31/35/50/B9 hex are recognized no-ops. Supply
  `on_write=report, guard_id="ranges-v1"` for a required local callback. It gets
  `(opcode, start, exclusive_end)` after recording the range and before clearing
  WEL. It cannot veto the write. The command closes and the chip deselects
  even if the callback raises. Wrapping programs report the whole page.
  Assigning `nor.on_write` separately remains available for optional logging.

Policy IDs are nonempty strings identifying behavior and fixed configuration.
Change them when the contract changes. State transfer checks IDs and options,
leaves functions attached locally and never calls them during restore. Save any
mutable external policy state separately or register its owner as a Device.
Callbacks should avoid reentry, changes to the memory map and external side effects.
See [the bus tests](tests/test_buses.py) for partial transaction replay.

## Reproduce the source preview

This developer preview has a provisional API. CI checks Python 3.11 through 3.14 on Linux with GCC. The optional compiled example covers two small integer functions. Test your own programs before relying on instruction coverage or device behaviour. The demonstrations check synthetic instruction streams and inferred device behaviour. They cannot establish physical timing, display or radio accuracy.

Use a trusted, stationary checkout at the repository root with the offline install prerequisites above, pip and a writable, executable /tmp. Have cc on PATH. After provisioning, these commands need no network.

```sh
make dist
sha256sum dist/pi32v2-emu.tar.gz
tar tzf dist/pi32v2-emu.tar.gz
make check-dist
```

Both targets rebuild the same local archive and print its SHA-256. Record the printed source commit separately. [preview.py](preview.py) lists each file and writes sorted regular files with fixed ownership, mode and epoch timestamps using USTAR and gzip level 9. Compare bytes with the same Python and zlib versions. Git checkouts require the listed contents to match HEAD and reject inventory drift in HEAD or the index. Only the workflow and ignore rules stay checkout-only. Commit reviewed changes before exporting. Ignored build products and untracked files are never selected. In a fresh unpack the same targets work without Git, checking required files and round-trip consistency. Verify the expected hash separately before using received source.

The check validates exact archive bytes, member types, paths and contents before writing into a fresh directory. It re-exports there, runs the tests and five demos, installs offline into a separate directory and repeats with isolated Python and a second empty build cache. Compare the two generated C hashes and look for two successful test summaries. Expected rejection messages come from disposable negative tests. A missing table or test fails with “missing required regular file”, a new tracked path with “review tracked paths”, and a missing compiler with a file lookup error for cc.

### Write a mandatory test

Use unittest in tests, following [test_routine.py](tests/test_routine.py). Encode an original short guest, set an explicit execution budget and check both the return value and observable side effects. Include a failing input and check its precise stop reason. For example, the routine demo checks overflow in memory and times out a self-loop. Add each new module to the required list in tests/run.py and its path to FILES in preview.py. Run make check before committing and make check-dist afterward. Skips fail the suite.

Contribute original project code under GPL-3.0-only. Include a small reproducible test with bug reports and fixes. Keep tests and examples source-only. Use invented input bytes and synthetic device state. Keep dumps, firmware, keys, personal data, proprietary tools and generated artefacts out of the tree. See [NOTICE.md](NOTICE.md) for GPLv3 project provenance and the pinned CC0 instruction table.

## Viewer sessions

`pi32v2_emu.viewer.Session` describes a trusted local adapter. Supply a name,
rows of labelled keys with optional GTK shortcuts, and a fixed-size RGB888
`Frame` of packed, immutable bytes. Convert panel orientation and colours
inside the adapter. An optional `Skin` pairs an RGB image with an LCD aperture
and non-overlapping key rectangles. Edges run from 0 to 1 relative to the
image. Left and top edges are inclusive.

Keep all calls on one thread. `set_key` changes one level. `reset` returns
to the initial released state. `advance(max_steps, max_counts)` must respect
both limits and return an `Advance` with elapsed steps, elapsed model counts
(including idle time) and a reason. Use `budget` or `time` to continue.
Other reasons and zero progress stop until reset. Choose a small `quantum`
that bounds callback work. With a positive `rate` in counts per second,
the controller paces against monotonic time and drops excess host delay.
With `rate=None` each tick requests one full quantum.

Use `python3 -m pi32v2_emu.viewer_mini --check` for a finite headless replay.
The looping sample shares its guest with `make demo-mini`. It scans the
Exit/Down/Up/Menu row once per iteration and selects a green tile while UP
is held, blue otherwise. The guest writes a 64×64 square via SPI DMA.
The one-shot demo still ends with IDLE.
