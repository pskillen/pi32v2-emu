"""Compare two replays and find where a changed instruction becomes visible."""
from pathlib import Path
import sys

if "--installed" not in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pi32v2_emu import Program
from pi32v2_emu.debug import first_difference
from pi32v2_emu.encoding import enc


def routine(op):
    image = (enc(op, d=0, a=0, b=1) + enc("st.w", d=0, b=2, n=0) + enc("rts"))
    return Program(image, base=0x1000, entry=0x1000, ram=[(0x2000, 256)],
                   stack=(0x2080, 128), sentinel=0x4000)


def replay(program, start, expected):
    cpu = program.core
    cpu.restore(start)
    rows = []
    result = program.call(None, 7, 5, 0x2000, budget=8, trace=rows)
    stored = int.from_bytes(cpu.peek(0x2000, 4), "little")
    print(f"result={result} stored={stored} pc={cpu.pc:#x} status={cpu.status} error={cpu.error!r}")
    if (result, stored, cpu.pc) != (expected, expected, 0x4000):
        raise SystemExit("unexpected terminal state")
    return rows


add = routine("add.rrr")
start = add.core.snapshot()
left = replay(add, start, 12)
if first_difference(left, replay(add, start, 12)) is not None:
    raise SystemExit("replay diverged")

sub = routine("sub.rrr")
diff = first_difference(left, replay(sub, sub.core.snapshot(), 2))
if diff is None or diff.index != 1 or diff.changes.get("r0") != (12, 2):
    raise SystemExit("missing arithmetic difference")
print(f"first difference at row {diff.index}, pc={diff.left_pc:#x}, changes={diff.changes}")
