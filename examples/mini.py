"""One-shot GPIO sample and LCD DMA, entirely synthetic."""
import argparse
from pathlib import Path
import sys

if "--installed" not in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pi32v2_emu import Mini, IDLE
from pi32v2_emu.ac695n import P33
from pi32v2_emu.mini import GPIO, SPI1, CS_LCD, PORT_R
from pi32v2_emu.viewer_mini import BASE, guest

NATIVE = ("tick", "ipmask", "p33", "mmu")


def demo(native=()):
    image, steps = guest()
    m = Mini(image, base=BASE, native=native, history=32)
    for i, addr in enumerate((GPIO, GPIO + 64, GPIO + 128, P33, SPI1), 1):
        m.core.set_reg(i, addr)
    m.dma_write(0, b"\x07\xe0" * 4096 + b"\x00\x1f" * 4096)
    m.receive(rssi=177, status=2)
    pulse, dc = [], []
    m.gpio.watch(CS_LCD, pulse.append)
    m.p33.watch(PORT_R, dc.append)
    initial = m.snapshot()
    for key, colour in ((None, 31), ("UP", 2016), ("DOWN", 31), ("UP", 2016)):
        m.restore(initial)
        if any(m.lcd.frame):
            raise AssertionError("expected blank display")
        pulse.clear()
        dc.clear()
        if key:
            m.set_key(key, True)
        result = m.run(steps + 1)
        if ((result.reason, result.steps, result.now, result.pc, m.core.status)
                != ("idle", steps, steps, BASE + len(image), IDLE)):
            raise AssertionError(result)
        for i, pixel in enumerate(m.lcd.frame):
            y, x = divmod(i, 128)
            expected = colour if 32 <= x < 96 and 32 <= y < 96 else 0
            if pixel != expected:
                raise AssertionError(f"{key} pixel {x},{y} got {pixel:#06x}, expected {expected:#06x}")
        if len(m.lcd.frame) != 16384 or m.lcd.pixels != 4096 or m.spi1.bytes != 8203:
            raise AssertionError("wrong panel or transfer size")
        if pulse != [0, 1] or dc != [2, 0, 2, 0, 2]:
            raise AssertionError((pulse, dc))
        if m.int_flash.writes or m.ext_flash.writes or m.rf.tx_writes or m.rf.writes:
            raise AssertionError("unexpected device write")
        edges = [(clock, level) for clock, pin, level in m.events if pin == CS_LCD]
        print(f"{native or 'reference'} {key or 'released'} {result.reason} at {result.now}, "
              f"4096 × {colour:#06x}, CS (clock, level) {edges}, RSSI {m.rf.value(0x67)}, no NOR or RF writes")
    return m


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--installed", action="store_true")
    parser.add_argument("--png", type=Path)
    args = parser.parse_args()
    demo()
    board = demo(NATIVE)
    if args.png:
        args.png.write_bytes(board.lcd.png())
