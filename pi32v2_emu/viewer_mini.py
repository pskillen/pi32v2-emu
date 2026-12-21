"""Interactive GPIO sampling and SPI LCD DMA with an original synthetic guest."""
import argparse

from .ac695n import P33
from .encoding import enc
from .mini import GPIO, PORT_R, SPI1, Mini
from .viewer import Advance, Controller, Frame, Key

BASE = 0x400000
COLUMN = 4


def guest(*, repeat=False):
    code = []

    def emit(name, **args):
        code.append(enc(name, **args))

    def store(base, offset, value):
        emit("li.u8" if value < 256 else "li.u32", r=0, n=value)
        emit("st.w", b=base, n=offset // 4, d=0)

    def dc(data):
        store(4, 8, 0)
        store(4, 8, 1)
        for byte in (0, PORT_R, 2 if data else 0):
            store(4, 12, byte)
            store(4, 8, 17)
        store(4, 8, 0)

    # R1..R5 point to ports A/B/C, P33 and SPI1.
    store(1, 0, 0x388)  # PA6 low, other rows and external flash select high
    store(3, 8, 0x3C)
    emit("ld.w", b=3, n=1, d=6)
    # PC4 low selects RAM 0, high selects RAM 8192.
    for operation, operand in (("lsr.rr", COLUMN), ("and.rr", 1), ("lsl.rr", 13)):
        emit("li.u8", r=0, n=operand)
        emit(operation, d=6, s=0)
    store(2, 0, 0)
    for command, params in ((0x2A, (0, 64, 0, 127)), (0x2B, (0, 32, 0, 95)), (0x2C, ())):
        dc(False)
        store(5, 8, command)
        dc(True)
        for byte in params:
            store(5, 8, byte)
    emit("st.w", b=5, n=3, d=6)
    store(5, 16, 8192)
    store(2, 0, 32)
    if repeat:
        # goto.s uses a signed halfword offset from the next instruction.
        displacement = -(sum(map(len, code)) // 2 + 1)
        if displacement < -1024:
            raise ValueError("sample loop too long")
        emit("goto.s", n=displacement & 0x7ff)
    else:
        emit("idle")
    return b"".join(code), len(code)


class MiniSession:
    name = "Mini · Hold UP to turn the square green"
    skin = rate = None
    keys = ((Key("EXIT", "Exit", "Escape"), Key("DOWN", "Down", "Down"),
             Key("UP", "Up", "Up"), Key("MENU", "Menu", "m")),)

    def __init__(self):
        image, self.quantum = guest(repeat=True)
        self.board = m = Mini(image, base=BASE)
        for i, addr in enumerate((GPIO, GPIO + 64, GPIO + 128, P33, SPI1), 1):
            m.core.set_reg(i, addr)
        m.dma_write(0, b"\x07\xe0" * 4096 + b"\x00\x1f" * 4096)
        self._initial = m.snapshot()

    def set_key(self, key, down):
        self.board.set_key(key, down)

    def advance(self, max_steps, max_counts):
        start = self.board.now
        result = self.board.run_batches(max_steps, until=min(2**64 - 1, start + max_counts))
        return Advance(result.steps, result.now - start, result.reason)

    def reset(self):
        self.board.restore(self._initial)

    def frame(self):
        lcd = self.board.lcd
        return Frame(lcd.W, lcd.H, b"".join(lcd.rgb()))


def check():
    session = MiniSession()
    control = Controller(session)
    control.resume(0)
    for key, colour in ((None, 31), ("UP", 2016), (None, 31), ("DOWN", 31)):
        if key:
            control.down(1, key)
        else:
            control.up(1)
        control.tick(0)
        centre = 64*128 + 64
        if (control.reason or session.board.lcd.frame[centre] != colour
                or control.frame().pixels[3*centre:3*centre+3] != (b"\0\xff\0" if colour == 2016 else b"\0\0\xff")):
            raise RuntimeError(f"unexpected frame for {key}: {control.reason}")
    control.reset()
    if control.held or any(control.frame().pixels):
        raise RuntimeError("reset failed")
    print("Mini viewer check passed: released, UP, released, DOWN, reset")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="exercise the session without GTK")
    if parser.parse_args().check:
        check()
    else:
        from .viewer_gtk import show
        show(MiniSession())


if __name__ == "__main__":
    main()
