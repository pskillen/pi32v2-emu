"""A synthetic timer interrupt, including the handler and return."""
from pathlib import Path
import sys

if "--installed" not in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pi32v2_emu import AC695N
from pi32v2_emu.ac695n import TIMER1, VECTORS
from pi32v2_emu.encoding import enc

BASE = 0x400000


def timer_guest():
    # PRD at time 0, start at 1, idle at 2. First pending edge at 1 + 10.
    main = (enc("st.w", b=0, d=1, n=2) + enc("st.w", b=0, d=2, n=0)
            + enc("idle") + enc("goto.s", n=0x7ff))
    handler = enc("st.w", b=0, d=3, n=0) + enc("rti")
    m = AC695N(main + handler, base=BASE)
    for i, value in enumerate([TIMER1, 10, 1, 0x4000]):
        m.core.set_reg(i, value)
    m.core.set_reg("icfg", 0x300)
    m.core.set_reg("ssp", 0x9000)
    m.core_regs.write(0x100, 4, 7 << 20)
    m.dma_write(VECTORS + 4 * 5, (BASE + len(main)).to_bytes(4, "little"))
    return m


if __name__ == "__main__":
    machine = timer_guest()
    edge = machine.run(10, until=11)
    if edge.now != 11 or edge.steps != 3 or not machine.timer1.con & 0x8000:
        raise SystemExit(f"unexpected timer edge {edge}")
    result = machine.run(2)
    entries = machine.core.get_reg("irq_entries")
    if entries != 1 or result.pc != edge.pc or result.now != 13 or machine.timer1.con:
        raise SystemExit(f"unexpected handler return {result}")
    print(f"AC695N reference timer at {edge.now}, IRQ entries {entries}, "
          f"returned to {result.pc:#x} at {result.now} after {machine.core.steps} instructions")
