import concurrent.futures
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from pi32v2_emu.encoding import TABLE, enc

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "pi32v2_emu"


class Generation(unittest.TestCase):
    def test_pin(self):
        self.assertEqual(hashlib.sha256((PACKAGE / "pi32v2.toml").read_bytes()).hexdigest(),
                         "1062df54d83fa39b2c5c2d0fac191e2a81e1aa5374bc1f5e972bb16e8d02954d")
        self.assertEqual(len(TABLE), 1165)

    def test_generator_is_deterministic(self):
        outputs = []
        for _ in range(2):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "generated.c"
                subprocess.run([sys.executable, "-I", PACKAGE / "gen_c.py", path], cwd=directory, check=True)
                outputs.append(path.read_bytes())
        self.assertEqual(*outputs)

    def test_literal_and_edges(self):
        self.assertEqual(enc("li.u8", r=1, n=5), bytes.fromhex("41 25"))
        self.assertEqual(enc("li.u8", r=7, n=255), bytes.fromhex("7f 3f"))
        self.assertEqual(enc("add.rrr", d=0, a=1, b=2), bytes.fromhex("90 1c"))
        with self.assertRaises(KeyError):
            enc("missing")
        with self.assertRaises(KeyError):
            enc("li.u8", i=1)
        for n in (-1, 256):
            with self.assertRaisesRegex(ValueError, "8 unsigned bits"):
                enc("li.u8", n=n)

    def test_reencode_examples(self):
        for name, form in TABLE.items():
            for example in form.get("example", []):
                data = bytes.fromhex(example["bytes"])
                words = [int.from_bytes(data[i:i+2], "little") for i in range(0, len(data), 2)]
                raw = {}
                for field, spec in form.get("fields", {}).items():
                    letters = spec.get("letters", field) if isinstance(spec, dict) else field
                    value = 0
                    for letter in letters:
                        for word, mask in zip(words, form["encoding"]):
                            for index, ch in enumerate(mask):
                                if letter == ch:
                                    value = (value << 1) | ((word >> (15 - index)) & 1)
                    raw[field] = value
                self.assertEqual(enc(name, **raw), data, name)


class ConcurrentBuild(unittest.TestCase):
    def test_parallel_builds_from_scratch_do_not_race(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "pi32v2_emu"
            shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
            code = """
import sys, pathlib
sys.path.insert(0, sys.argv[1])
import pi32v2_emu as api
cpu = api.Core()
cpu.map(0, 2)
cpu.poke(0, bytes.fromhex("4125"))
assert cpu.step() == 1 and cpu.r[1] == 5
print(api.__file__)
print(cpu.L._name)
"""
            def worker(cache):
                result = subprocess.run([sys.executable, "-I", "-c", code, directory], check=True,
                                        env=dict(os.environ, PI32V2_EMU_BUILD=str(cache)),
                                        text=True, stdout=subprocess.PIPE)
                module, library = map(Path, result.stdout.splitlines())
                self.assertEqual(module, package / "__init__.py")
                self.assertEqual(library.parent.parent, cache)
                self.assertTrue(library.is_file())
                return library

            cache = root / "one"
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                paths = list(pool.map(worker, [cache] * 4))
            self.assertEqual(len(set(paths)), 1)
            self.assertEqual(worker(root / "two").parent.name, paths[0].parent.name)
            with (package / "emu.c").open("a") as stream:
                stream.write("\n/* changed input */\n")
            self.assertNotEqual(worker(cache), paths[0])
