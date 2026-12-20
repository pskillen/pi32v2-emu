"""Build once per input set in a user-owned cache, including from installed source."""
import fcntl
import hashlib
import os
from pathlib import Path
import shlex
import subprocess
import sys

HERE = Path(__file__).resolve().parent
BUILD = Path(os.environ.get("PI32V2_EMU_BUILD", Path.home() / ".cache/pi32v2_emu")).resolve()


def build(quiet=True):
    cc = shlex.split(os.environ.get("CC", "cc"))
    flags = shlex.split(os.environ.get("CFLAGS", "-O2 -Wall -Wno-unused-variable -Wno-unused-but-set-variable"))
    version = subprocess.check_output([*cc, "--version"])
    key = hashlib.sha256(repr((cc, flags, version, sys.version, os.uname().machine)).encode())
    for name in ("_build.py", "emu.c", "emu.h", "gen_c.py", "gen_sleigh.py", "pi32v2.toml"):
        key.update(hashlib.sha256((HERE / name).read_bytes()).digest())
    out = BUILD / key.hexdigest()
    out.mkdir(parents=True, exist_ok=True)
    lib = out / "libpi32v2emu.so"
    with (out / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not lib.exists():
            subprocess.run([sys.executable, "-I", "-B", HERE / "gen_c.py", out / "pi32v2_gen.c"],
                           check=True, stdout=subprocess.DEVNULL if quiet else None)
            tmp = out / "library.tmp"
            subprocess.run([*cc, *flags, "-fPIC", "-shared", "-I", out, "-o", tmp, HERE / "emu.c", "-lm"],
                           check=True)
            tmp.replace(lib)
    return lib


if __name__ == "__main__":
    print(build(quiet=False))
