"""Add two words, store the result and return it in r0."""
import sys
from pathlib import Path

if "--installed" not in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pi32v2_emu import CallError, Program, parse_symbols
from pi32v2_emu.encoding import enc

code = (enc("add.rrr", d=0, a=0, b=1)
        + enc("st.w", d=0, b=2, n=0)
        + enc("rts")
        + enc("goto.s", n=0x7ff))
program = Program(code, base=0x1000, entry=0x1000, ram=[(0x2000, 256)],
                  stack=(0x2080, 128), sentinel=0x4000,
                  symbols=parse_symbols("sum 0x1000\nspin 0x1006"))
cpu = program.core
start = cpu.snapshot()
for target, a, b, expected in [("sum", 5, 7, 12), (0x1000, 0xffffffff, 2, 1)]:
    cpu.restore(start)
    actual = program.call(target, a, b, 0x2000, budget=3)
    stored = int.from_bytes(cpu.peek(0x2000, 4), "little")
    label = target if isinstance(target, str) else hex(target)
    message = (f"{label}({a}, {b}) expected={expected} actual={actual} "
               f"mem[0x2000]={stored} pc={cpu.pc:#x} steps={cpu.steps}")
    if actual != expected or stored != expected:
        raise SystemExit(message)
    print(message)

for name, reason in [("spin", "timeout"), ("missing", "unknown symbol")]:
    cpu.restore(start)
    try:
        program.call(name, budget=5)
    except CallError as error:
        if error.reason != reason:
            raise
        print(error)
    else:
        raise SystemExit(f"{name}: expected {reason}")
