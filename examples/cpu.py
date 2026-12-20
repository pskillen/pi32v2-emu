"""Run a hand-encoded addition twice from the same starting point."""
import sys
from pathlib import Path

if "--installed" not in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pi32v2_emu import Core, OK

cpu = Core()
cpu.map(0x1000, 6, writable=False)
# li r1, 5 / li r2, 7 / add r0, r1, r2
cpu.poke(0x1000, bytes.fromhex("41 25 42 27 90 1c"))
cpu.pc = 0x1000
start = cpu.snapshot()
for trial in (1, 2):
    cpu.restore(start)
    count = cpu.run(3)
    print(f"Run {trial}  pc={cpu.pc:#x}  steps={cpu.steps}  r0={cpu.r[0]}  status={cpu.status}")
    if (cpu.pc, cpu.r[0], count, cpu.steps, cpu.status) != (0x1006, 12, 3, 3, OK):
        raise SystemExit(cpu.error or "unexpected guest state")
