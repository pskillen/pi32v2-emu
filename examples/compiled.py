"""Build and check the two functions in sum.c with an external pi32v2 LLVM."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parent))

from pi32v2_emu import CallError, Program, parse_symbols

BASE = 0x1000
ENTRY = "increment_sum"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate(info, link_map, elf, image):
    """Check the specific LLVM JSON and LLD layout used in this example."""
    header = info["ElfHeader"]
    require(info["FileSummary"]["Format"] == "elf32-pi32v2"
            and header["Ident"]["DataEncoding"]["Value"] == 1
            and header["Type"] == "Executable (0x2)", "expected little-endian pi32v2 executable")
    require(not info["Relocations"], "remaining relocations")
    sections = [s["Section"] for s in info["Sections"]]
    text, = [s for s in sections if s["Flags"]["Value"] & 2]
    require(text["Name"]["Name"] == ".text" and text["Flags"]["Value"] == 6
            and text["Type"]["Name"] == "SHT_PROGBITS" and text["Address"] == BASE,
            "expected executable .text at 0x1000")
    offset = text["Offset"]
    require(image and len(image) == text["Size"] and image == elf[offset:offset + len(image)],
            "flat image differs from .text")

    spans = {}
    for record in info["Symbols"]:
        sym = record["Symbol"]
        name = sym["Name"]["Name"]
        require(not name or sym["Section"]["Value"], f"undefined symbol {name}")
        if sym["Type"]["Name"] == "Function":
            require(name in ("sum", ENTRY) and name not in spans
                    and sym["Section"]["Value"] == text["Index"]
                    and sym["Binding"]["Name"] == "Global", f"unexpected function {name}")
            spans[name] = (sym["Value"], sym["Size"])
    require(set(spans) == {"sum", ENTRY} and header["Entry"] == spans[ENTRY][0], "wrong entry or symbols")
    end = BASE
    for address, size in sorted(spans.values()):
        require(address == end and size > 0 and size % 2 == 0, "invalid function span")
        end += size
    require(end == BASE + len(image), "functions must fill .text")

    expected = {".text": (BASE, len(image)), **spans}
    for line in link_map.splitlines():
        fields = line.split()
        if fields and fields[-1] in (".text", "sum", ENTRY):
            vma, lma, size, align, name = fields
            require(int(vma, 16) == int(lma, 16)
                    and expected.pop(name, None) == (int(vma, 16), int(size, 16)),
                    f"bad map row for {name}")
    require(not expected, "missing map row")
    return parse_symbols("\n".join(f"{name} {address:#x}" for name, (address, _) in spans.items()))


def build(tools):
    with TemporaryDirectory() as folder:
        def run(tool, *args):
            return subprocess.check_output([tools / tool, *args], cwd=folder, text=True)

        print(run("clang", "--version").splitlines()[0])
        run("clang", "--target=pi32v2", "-mcpu=r3", "-Oz", "-ffreestanding", "-fno-pic",
            "-fno-jump-tables", "-c", HERE / "sum.c", "-o", "sum.o")
        run("ld.lld", "-T", HERE / "sum.ld", "-Map=sum.map", "sum.o", "-o", "sum.elf")
        run("llvm-objcopy", "-O", "binary", "--only-section=.text", "sum.elf", "sum.bin")
        info, = json.loads(run("llvm-readobj", "--elf-output-style=JSON", "-h", "-S", "-r", "-s", "sum.elf"))
        root = Path(folder)
        image = (root / "sum.bin").read_bytes()
        symbols = validate(info, (root / "sum.map").read_text(), (root / "sum.elf").read_bytes(), image)
        print(run("llvm-objdump", "-d", "sum.elf"))
        return image, symbols


def exercise(image, symbols):
    program = Program(image, base=BASE, entry=symbols[ENTRY], symbols=symbols,
                      ram=[(0x2000, 256)], stack=(0x2080, 128), sentinel=0x4000)
    cpu = program.core
    pc = BASE
    starts = set()
    while pc < BASE + len(image):
        starts.add(pc)
        form, width = cpu.decode(pc)
        require(form and width, f"cannot decode {pc:#x}")
        pc += width
    require(pc == BASE + len(image) and set(symbols.values()) <= starts, "bad instruction boundary")

    cpu.poke(0x2000, b"!" * 12)
    start = cpu.snapshot()
    cpu.add_breakpoint(symbols["sum"])
    try:
        program.call(None, 5, 7, 0x2004, budget=32)
    except CallError as exc:
        require(exc.reason == "breakpoint" and exc.pc == symbols["sum"]
                and cpu.get_reg("rets") in starts and cpu.get_reg("rets") > symbols[ENTRY],
                "expected nested call")
    else:
        raise ValueError("entry did not call sum")
    finally:
        cpu.del_breakpoint(symbols["sum"])

    for target in ("sum", None, symbols[ENTRY]):
        for a, b in [(5, 7), (0, 0), (0xffffffff, 2), (0x80000000, 0x7fffffff)]:
            cpu.restore(start)
            result = program.call(target, a, b, 0x2004, budget=32)
            total = (a + b) & 0xffffffff
            expected = (total + (target != "sum")) & 0xffffffff
            require(result == expected and cpu.peek(0x2000, 12) == b"!!!!" + total.to_bytes(4, "little") + b"!!!!"
                    and cpu.pc == 0x4000 and cpu.get_reg("sp") == 0x2100,
                    f"{target}({a}, {b}) expected {expected}, got {result}, pc={cpu.pc:#x}")
    cpu.restore(start)
    try:
        program.call(None, 5, 7, 0x2004, budget=1)
    except CallError as exc:
        require(exc.reason == "timeout" and exc.steps == 1, "expected one-step timeout")
    else:
        raise ValueError("expected timeout")


if __name__ == "__main__":
    tools = Path(os.environ.get("PI32V2_LLVM", ""))
    if not tools.is_absolute():
        raise SystemExit("Set PI32V2_LLVM to the absolute path of the toolchain bin directory")
    image, symbols = build(tools)
    require(build(tools) == (image, symbols), "inconsistent rebuild")
    print(f".text sha256={sha256(image).hexdigest()} {symbols}")
    exercise(image, symbols)
    print("12 calls passed, including wraparound. Nested breakpoint and timeout confirmed.")
