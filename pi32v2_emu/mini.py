"""In-memory Mini board wiring and scripted inputs."""
from collections import deque

from .ac695n import AC695N
from .buses import JlGpio, JlSpi, Lcd, SpiNor, _policy_id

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
    def __init__(self, gpio, *, rows=ROW_PINS, cols=COL_PINS, keys=KEYS):
        self.rows, self.cols = tuple(rows), tuple(cols)
        pins = [p for p in self.rows if p is not None] + list(self.cols)
        for pin in pins:
            _check(pin, 16 * len(gpio.regs) - 1)
        if len(set(pins)) != len(pins) or any(p in gpio.sources for p in self.cols):
            raise ValueError("conflicting keypad pins")
        self.keys = {}
        for key, (r, c) in keys.items():
            if type(key) is not str:
                raise ValueError("expected key name")
            self.keys[key] = _check(r, len(self.rows) - 1), _check(c, len(self.cols) - 1)
        self.gpio = gpio
        self.pressed = set()
        gpio.parts.append(self)
        for c, pin in enumerate(self.cols):
            gpio.sources[pin] = lambda c=c: self._col(c)

    def _col(self, c):
        for key in self.pressed:
            r, kc = self.keys[key]
            if kc != c:
                continue
            if self.rows[r] is None or self.gpio.level(self.rows[r]) == 0:
                return 0
        return None

    def set(self, key, pressed):
        if not isinstance(key, str) or key not in self.keys or type(pressed) is not bool:
            raise ValueError("expected a matrix key and boolean level")
        with self.gpio.changes():
            (self.pressed.add if pressed else self.pressed.discard)(key)

    def down(self, key):
        self.set(key, True)

    def up(self, key=None):
        if key is None:
            with self.gpio.changes():
                self.pressed.clear()
        else:
            self.set(key, False)

    def config(self):
        return self.rows, self.cols, sorted(self.keys.items())

    def save(self):
        return sorted(self.pressed)

    def load(self, state):
        self.pressed = set(state)


class RfChip:
    def __init__(self, gpio, *, idle=None, read_policy=None, policy_id=None):
        self.read_policy = read_policy
        self.policy_id = _policy_id(read_policy, policy_id)
        self.idle = {} if idle is None else {_check(k, 127): _check(v, 65535) for k, v in idle.items()}
        self.gpio = gpio
        self.regs = {}
        self.rssi = self.status = 0
        self.writes = []
        self.reads = 0
        self.tx_writes = 0
        self.selected = False
        self.bits = []
        self.out = None
        # Part indices are stable across instances. Tuple roles cannot
        # collide with the strings supplied by callers of watch().
        index = len(gpio.parts)
        gpio.parts.append(self)
        gpio._watch(PIN_CS, self.cs, (index, "cs"))
        gpio._watch(PIN_CLK, self.clk, (index, "clk"))

    def value(self, reg):
        if reg == REG_RSSI:
            value = (self.regs.get(reg, 0) & ~0x1FF) | self.rssi
        elif reg == REG_STATUS:
            value = self.status
        else:
            value = self.regs.get(reg, self.idle.get(reg, 0))
        if self.read_policy is not None:
            value = _check(self.read_policy(self, reg, value), 65535)
        return value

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
        return sorted(self.idle.items()), _policy_id(self.read_policy, self.policy_id)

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
        self.gpio.watch(CS_INT, self.int_flash.cs, role="int_flash.cs")
        self.gpio.watch(CS_EXT, self.ext_flash.cs, role="ext_flash.cs")
        self.gpio.watch(CS_LCD, self.lcd.cs, role="lcd.cs")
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
