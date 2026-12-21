"""Build in a user-owned cache or verify a native library staged by the packager."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
NATIVE = HERE / "_native"
INPUTS = ("_build.py", "emu.c", "emu.h", "gen_c.py", "gen_sleigh.py", "pi32v2.toml")
LIBRARY = "libpi32v2emu.so"
# Keep the source cache relative to the import-time working directory.
# Staged packages never resolve a user-controlled compiler cache.
BUILD = None if os.path.lexists(NATIVE) else Path(
    os.environ.get("PI32V2_EMU_BUILD", Path.home() / ".cache/pi32v2_emu")).resolve()


def _compile(cache, quiet):
    cc = shlex.split(os.environ.get("CC", "cc"))
    flags = shlex.split(os.environ.get("CFLAGS", "-O2 -Wall -Wno-unused-variable -Wno-unused-but-set-variable"))
    version = subprocess.check_output([*cc, "--version"])
    key = hashlib.sha256(repr((cc, flags, version, sys.version, os.uname().machine)).encode())
    for name in INPUTS:
        key.update(hashlib.sha256((HERE / name).read_bytes()).digest())
    out = cache / key.hexdigest()
    out.mkdir(parents=True, exist_ok=True)
    lib = out / LIBRARY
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


def _metadata(binary):
    sources = {}
    for name in INPUTS:
        path = HERE / name
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("invalid installed native source")
        sources[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    record = {"format": 1, "machine": os.uname().machine, "sources": sources,
              "library": hashlib.sha256(binary).hexdigest()}
    return (json.dumps(record, sort_keys=True) + "\n").encode()


def _directory(metadata):
    # Core snapshots bind the leaf directory name. Never take a path from
    # the manifest, even when a damaged package has invalid JSON.
    return NATIVE / ("installed-" + hashlib.sha256(metadata).hexdigest())


def _check(path, kind):
    info = path.lstat()
    if (not kind(info.st_mode) or info.st_uid != HERE.stat().st_uid
            or info.st_mode & 0o022 or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
        raise ValueError("unsafe installed native path")


def _installed():
    _check(NATIVE, stat.S_ISDIR)
    manifest = NATIVE / "manifest.json"
    _check(manifest, stat.S_ISREG)
    with manifest.open("rb") as stream:
        metadata = stream.read(8193)
    if len(metadata) > 8192:
        raise ValueError("oversized installed native manifest")
    directory = _directory(metadata)
    _check(directory, stat.S_ISDIR)
    lib = directory / LIBRARY
    _check(lib, stat.S_ISREG)
    if _metadata(lib.read_bytes()) != metadata:
        raise ValueError("installed native build mismatch")
    return lib


def build(quiet=True, *, require_installed=False):
    """Return the package library if staged. Only plain source may compile."""
    try:
        NATIVE.lstat()
    except FileNotFoundError:
        if require_installed or BUILD is None:
            raise ValueError("missing installed native build") from None
        return _compile(BUILD, quiet)
    try:
        return _installed()
    except OSError as error:
        raise ValueError("incomplete installed native build") from error


def stage():
    """Compile from scratch inside a disposable package copy, before installation."""
    if os.path.lexists(NATIVE):
        raise ValueError("expected a fresh package without an installed native build")
    with tempfile.TemporaryDirectory() as cache:
        binary = _compile(Path(cache), True).read_bytes()
    metadata = _metadata(binary)
    directory = _directory(metadata)
    NATIVE.mkdir(mode=0o755)
    directory.mkdir(mode=0o755)
    for path, data in ((directory / LIBRARY, binary), (NATIVE / "manifest.json", metadata)):
        with path.open("xb") as stream:
            stream.write(data)
        path.chmod(0o644)
    return build(require_installed=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", action="store_true", help="stage native files in a fresh package copy")
    print(stage() if parser.parse_args().stage else build(quiet=False))
