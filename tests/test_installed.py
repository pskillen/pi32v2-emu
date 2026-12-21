"""Build a private package copy. No compiler or cache is available at runtime."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

PACKAGE = Path(__file__).resolve().parents[1] / "pi32v2_emu"
PYTHON = [sys.executable, "-I", "-B"]
SMOKE = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import pi32v2_emu as api
path = api.build(require_installed=True)
cpu = api.Core()
assert path == Path(cpu.L._name)
cpu.map(0, 2)
cpu.poke(0, bytes.fromhex("4125"))
initial = cpu.save()
assert cpu.step() == 1 and cpu.r[1] == 5
cpu.load(initial)
assert cpu.r[1] == 0
snapshot = Path(sys.argv[2])
if not snapshot.exists():
    snapshot.write_bytes(initial)
elif snapshot.read_bytes() != initial:
    try:
        cpu.load(snapshot.read_bytes())
    except ValueError:
        pass
    else:
        raise AssertionError("accepted snapshot from another native build")
    print("incompatible")
print(path)
"""


class Installed(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.package = self.root / "package Δ" / PACKAGE.name
        shutil.copytree(PACKAGE, self.package, ignore=shutil.ignore_patterns("__pycache__"))
        self.native = self.package / "_native"
        self.trap = self.root / "cc"
        self.trap.write_text("#!/bin/sh\necho called > compiler-called\nexit 1\n")
        self.trap.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.root), CC="cc", PI32V2_EMU_BUILD="/proc/forbidden")

    def stage(self, flags):
        subprocess.run([*PYTHON, self.package / "_build.py", "--stage"], check=True,
                       env=dict(os.environ, CFLAGS=flags), stdout=subprocess.PIPE)
        self.assertTrue(self.native.is_dir())
        return next(self.native.glob("*/libpi32v2emu.so"))

    def check(self, code=SMOKE, success=True):
        result = subprocess.run([*PYTHON, "-c", code, self.package.parent, self.root / "state"],
                                cwd=self.root, env=self.env, text=True, capture_output=True)
        self.assertFalse((self.root / "compiler-called").exists())
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("installed", result.stderr)
        return result.stdout.splitlines()

    def test_core_and_identity(self):
        self.check(success=False)
        first = self.stage("-O0")
        self.assertEqual(self.check(), [str(first)])
        self.env["PATH"] = "/proc/forbidden"
        self.assertEqual(self.check(), [str(first)])
        self.native.rename(self.root / "_native")
        self.check(success=False)  # No cwd fallback.
        second = self.stage("-O2")
        self.assertNotEqual(first.parent.name, second.parent.name)
        self.assertEqual(self.check(), ["incompatible", str(second)])

    def test_damaged_install(self):
        lib = self.stage("-O0")
        manifest = self.native / "manifest.json"
        code = SMOKE.split("path =")[0] + "api.Core()"
        self.assertEqual(self.check(code), [])
        for path in (lib, lib.parent, manifest, self.native):
            with self.subTest(link=path):
                moved = self.root / "outside"
                path.rename(moved)
                if path != self.native:
                    self.check(code, success=False)
                path.symlink_to(moved)
                self.check(code, success=False)
                path.unlink()
                moved.rename(path)
        original = manifest.read_bytes()
        metadata = json.loads(original)
        metadata["machine"] = "other"
        wrong = (json.dumps(metadata, sort_keys=True) + "\n").encode()
        redirected = self.native / ("installed-" + sha256(wrong).hexdigest())
        lib.parent.rename(redirected)
        manifest.write_bytes(wrong)
        self.check(code, success=False)
        redirected.rename(lib.parent)
        for data in (b"{}", b"../../outside", b"x" * 8193):
            manifest.write_bytes(data)
            self.check(code, success=False)
        manifest.write_bytes(original)
        alias = self.root / "alias"
        alias.hardlink_to(lib)
        self.check(code, success=False)
        alias.unlink()
        lib.chmod(0o666)
        self.check(code, success=False)
        lib.chmod(0o644)
        for path in (lib, self.package / "emu.c", self.package / "gen_c.py"):
            data = path.read_bytes()
            path.write_bytes(data + b" ")
            self.check(code, success=False)
            path.write_bytes(data)
        self.assertEqual(self.check(code), [])
