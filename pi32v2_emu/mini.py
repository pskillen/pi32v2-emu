"""In-memory Mini board wiring and scripted inputs."""
from collections import deque

from .ac695n import AC695N
from .buses import JlGpio, JlSpi, Lcd, SpiNor

GPIO, SPI0, SPI1 = 0x1E5000, 0x1E1C00, 0x1E1D00
CS_INT, CS_EXT, CS_LCD = 0x33, 3, 0x15
PORT_R = 0x99
ROW_PINS = (None, 6, 7, 8, 9)          # row 0: direct to ground
COL_PINS = (0x22, 0x23, 0x24, 0x25)

KEYS = {
    "SK1": (0, 0), "A/B": (0, 1), "SK2": (0, 2), "V/M": (0, 3),
    "EXIT": (1, 0), "DOWN": (1, 1), "UP": (1, 2), "MENU": (1, 3),
    "#": (2, 0), "9": (2, 1), "8": (2, 2), "7": (2, 3),
    "0": (3, 0), "6": (3, 1), "5": (3, 2), "4": (3, 3),
    "*": (4, 0), "3": (4, 1), "2": (4, 2), "1": (4, 3),
}

PIN_DATA, PIN_CS, PIN_CLK = 0x20, 0x21, 0x0A
REG_STATUS, REG_RSSI, REG_STATE = 0x0C, 0x67, 0x30
TX_STATES = (0xC1FE, 0xC3FA)
MAX_WRITES = 4096


def _check(value, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"expected an integer in 0..{maximum}")
    return value


class Keypad:
    def __init__(self, gpio):
        self.gpio = gpio
        self.pressed = set()
        gpio.parts.append(self)
        for c, pin in enumerate(COL_PINS):
            gpio.sources[pin] = lambda c=c: self._col(c)

    def _col(self, c):
        for key in self.pressed:
            r, kc = KEYS[key]
            if kc != c:
                continue
            if r == 0 or self.gpio.level(ROW_PINS[r]) == 0:
                return 0
        return None

    def set(self, key, pressed):
        if not isinstance(key, str) or key not in KEYS or type(pressed) is not bool:
            raise ValueError("expected a matrix key and boolean level")
        with self.gpio.changes():
            (self.pressed.add if pressed else self.pressed.discard)(key)

    def config(self):
        return ()

    def save(self):
        return sorted(self.pressed)

    def load(self, state):
        self.pressed = set(state)


class RfChip:
    def __init__(self, gpio):
        self.gpio = gpio
        self.regs = {}
        self.rssi = self.status = 0
        self.writes = []
        self.reads = 0
        self.tx_writes = 0
        self.selected = False
        self.bits = []
        self.out = None
        gpio.parts.append(self)                          # saved and restored with the GPIO block
        gpio.watch(PIN_CS, self.cs)
        gpio.watch(PIN_CLK, self.clk)

    def value(self, reg):
        if reg == REG_RSSI:
            return (self.regs.get(reg, 0) & ~0x1FF) | self.rssi
        if reg == REG_STATUS:
            return self.status
        return self.regs.get(reg, 0)

    def cs(self, level):
        self.selected = not level
        self.bits, self.out = [], None
        if level:
            self.gpio.inputs.pop(PIN_DATA, None)

    def clk(self, level):
        if not (level and self.selected):
            return
        n = len(self.bits)
        if n >= 24:
            return
        if n >= 8 and self.bits[0]:                      # read: drive the next data bit
            k = n - 8
            if k < 16:
                self.gpio.inputs[PIN_DATA] = (self.out >> (15 - k)) & 1
                self.bits.append(0)
            return
        self.bits.append(self.gpio.level(PIN_DATA))
        n += 1
        if n == 8 and self.bits[0]:
            reg = sum(b << (7 - i) for i, b in enumerate(self.bits)) & 0x7F
            self.out = self.value(reg)
            self.reads += 1
        elif n == 24:
            reg = sum(b << (7 - i) for i, b in enumerate(self.bits[:8])) & 0x7F
            val = sum(b << (15 - i) for i, b in enumerate(self.bits[8:]))
            self.regs[reg] = val
            self.writes.append((reg, val))
            if len(self.writes) > MAX_WRITES:
                del self.writes[:MAX_WRITES // 2]
            if reg == REG_STATE and val in TX_STATES:
                self.tx_writes += 1

    def config(self):
        return ()

    def save(self):
        return (self.regs.copy(), self.rssi, self.status, self.writes[:], self.reads,
                self.tx_writes, self.selected, self.bits[:], self.out)

    def load(self, state):
        (self.regs, self.rssi, self.status, self.writes, self.reads,
         self.tx_writes, self.selected, self.bits, self.out) = state


class Mini(AC695N):
    def __init__(self, image, *, base, entry=None, native=(), battery=512, history=0):
        _check(history, 1 << 20)
        super().__init__(image, base=base, entry=entry, native=native,
                         adc_values={6: _check(battery, 1023)})
        self.gpio = self.add_device(GPIO, 256, JlGpio())
        self.events = deque(maxlen=history)
        # All four active-low selects start released.
        for pin in (CS_INT, CS_EXT, CS_LCD, PIN_CS):
            self.gpio.write((pin >> 4) * 64, 4, 1 << (pin & 15))
        self.keypad = Keypad(self.gpio)
        self.rf = RfChip(self.gpio)
        self.int_flash = SpiNor(bytearray(b"\xff") * (1 << 20), 0xFA0001)
        self.ext_flash = SpiNor(bytearray(b"\xff") * (2 << 20), 0xFA0002)
        self.lcd = Lcd()
        self.lcd.dc(0)
        self.p33.watch(PORT_R, lambda v: self.lcd.dc(v & 2))
        self.spi0 = self.add_device(SPI0, 32, JlSpi([self.int_flash]))
        self.spi1 = self.add_device(SPI1, 32, JlSpi([self.ext_flash, self.lcd]))
        self.gpio.watch(CS_INT, self.int_flash.cs)
        self.gpio.watch(CS_EXT, self.ext_flash.cs)
        self.gpio.watch(CS_LCD, self.lcd.cs)
        if history:
            for pin in range(64):
                self.gpio.watch(pin, lambda v, p=pin: self.events.append((self.now, p, v)))
        self.gpio.events = self.events

    def set_key(self, key, pressed):
        self.keypad.set(key, pressed)

    def press(self, key, counts):
        """Run with a key held, releasing on deadline or early stop."""
        if not _check(counts, (1 << 64) - 1 - self.now):
            raise ValueError("expected positive model counts")
        self.set_key(key, True)
        try:
            return self.run(counts, until=self.now + counts)
        finally:
            self.set_key(key, False)

    def receive(self, *, rssi, status):
        self.rf.rssi, self.rf.status = _check(rssi, 511), _check(status, 65535)

    def set_battery(self, reading):
        self.adc.values[6] = _check(reading, 1023)
