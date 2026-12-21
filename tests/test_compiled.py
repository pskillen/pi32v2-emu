"""Exercise the optional example's checks offline with invented inputs."""
from copy import deepcopy
from pathlib import Path
import unittest

from examples.compiled import build, exercise, validate
from pi32v2_emu.encoding import enc


def function(name, address, size):
    return {"Symbol": {"Type": {"Name": "Function"}, "Binding": {"Name": "Global"},
                       "Name": {"Name": name}, "Section": {"Value": 1}, "Value": address, "Size": size}}


IMAGE = (enc("push.rets_rl", l=4) + enc("call.s", n=2) + enc("add.ri.u5", r=0, n=1)
         + enc("pop.pc_rl", l=4) + enc("add.rrr", d=0, a=0, b=1)
         + enc("st.w", d=0, b=2, n=0) + enc("rts"))
MAP = """1000 1000 e 4 .text
1000 1000 8 1 increment_sum
1008 1008 6 1 sum
"""
INFO = {
    "FileSummary": {"Format": "elf32-pi32v2"},
    "ElfHeader": {"Ident": {"DataEncoding": {"Value": 1}}, "Type": "Executable (0x2)", "Entry": 0x1000},
    "Relocations": [],
    "Sections": [{"Section": {"Flags": {"Value": 6}, "Name": {"Name": ".text"}, "Index": 1,
                              "Type": {"Name": "SHT_PROGBITS"}, "Address": 0x1000, "Offset": 2, "Size": 14}}],
    "Symbols": [function("increment_sum", 0x1000, 8), function("sum", 0x1008, 6)],
}
ELF = b"xx" + IMAGE


class Compiled(unittest.TestCase):
    def test_calls_and_wrong_answer(self):
        symbols = validate(INFO, MAP, ELF, IMAGE)
        exercise(IMAGE, symbols)
        damaged = IMAGE[:4] + enc("add.ri.u5", r=0, n=2) + IMAGE[6:]
        with self.assertRaisesRegex(ValueError, "expected 13, got 14"):
            exercise(damaged, symbols)

    def test_map_and_image(self):
        for listing in [MAP.replace("1008", "100a"), MAP + MAP, MAP.splitlines()[0],
                        MAP.replace("1000 1000", "1000 1002")]:
            with self.subTest(listing=listing), self.assertRaises(ValueError):
                validate(INFO, listing, ELF, IMAGE)
        for image in [IMAGE[:-2], IMAGE[::-1]]:
            with self.assertRaisesRegex(ValueError, "flat image"):
                validate(INFO, MAP, ELF, image)

    def test_link_errors(self):
        for path, value in [
            (("ElfHeader", "Entry"), 0x1008),
            (("Relocations",), [1]),
            (("Sections",), INFO["Sections"] * 2),
            (("Sections", 0, "Section", "Address"), 0x2000),
            (("Symbols", 0, "Symbol", "Section", "Value"), 0),
            (("Symbols", 1, "Symbol", "Value"), 0x100a),
        ]:
            info = deepcopy(INFO)
            target = info
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate(info, MAP, ELF, IMAGE)

    def test_missing_compiler(self):
        with self.assertRaises(FileNotFoundError):
            build(Path(__file__).resolve().parent / "missing-tools")
