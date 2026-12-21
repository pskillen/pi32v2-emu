"""Build and exercise the reviewed source preview from trusted, stationary inputs."""
import argparse
import gzip
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent
ARCHIVE = "pi32v2-emu.tar.gz"
CHECKOUT = {".gitignore", ".github/workflows/test.yml"}
FILES = """
LICENSE
Makefile
NOTICE.md
README.md
examples/compiled.py
examples/sum.c
examples/sum.ld
examples/cpu.py
examples/machine.py
examples/mini.py
examples/panel.py
examples/routine.py
examples/trace.py
pi32v2_emu/CC0-1.0.txt
pi32v2_emu/__init__.py
pi32v2_emu/_build.py
pi32v2_emu/ac695n.py
pi32v2_emu/buses.py
pi32v2_emu/debug.py
pi32v2_emu/emu.c
pi32v2_emu/emu.h
pi32v2_emu/emu.py
pi32v2_emu/encoding.py
pi32v2_emu/gen_c.py
pi32v2_emu/gen_sleigh.py
pi32v2_emu/machine.py
pi32v2_emu/mini.py
pi32v2_emu/pi32v2.toml
pi32v2_emu/routine.py
pi32v2_emu/viewer.py
pi32v2_emu/viewer_gtk.py
pi32v2_emu/viewer_mini.py
pyproject.toml
tests/run.py
tests/test_buses.py
tests/test_compiled.py
tests/test_core.py
tests/test_generation.py
tests/test_machine.py
tests/test_mini.py
tests/test_routine.py
tests/test_soc.py
tests/test_viewer.py
preview.py
""".split()
PYTHON = [sys.executable, "-I"]


def sources(root):
    result = {}
    for name in sorted(FILES):
        path = root
        for component in Path(name).parts:
            path /= component
            if path.is_symlink():
                raise ValueError(f"symlink: {path}")
        if not path.is_file():
            raise ValueError(f"missing required regular file: {name}")
        result[name] = path.read_bytes()
    return result


def check_git(root, files):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    expected = set(files) | CHECKOUT
    tracked = set(git("ls-files", "-z").decode().split("\0")[:-1])
    committed = set(git("ls-tree", "-rz", "--name-only", "HEAD").decode().split("\0")[:-1])
    for inventory in (tracked, committed):
        if inventory != expected:
            raise ValueError(f"review tracked paths: {sorted(inventory ^ expected)}")
    for name, data in files.items():
        if git("cat-file", "blob", "HEAD:" + name) != data:
            raise ValueError(f"source differs from HEAD: {name}")
    print("source", git("rev-parse", "HEAD").decode().strip())


def pack(files):
    output = io.BytesIO()
    with gzip.GzipFile(fileobj=output, mode="wb", mtime=0, compresslevel=9) as stream:
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name in sorted(files):
                member = tarfile.TarInfo(name)
                member.size = len(files[name])
                archive.addfile(member, io.BytesIO(files[name]))
    return output.getvalue()


def unpack(data, files, dest):
    # Reject even extra headers or trailing bytes before decoding anything.
    if data != pack(files):
        raise ValueError("archive differs from canonical source")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        if archive.getnames() != sorted(FILES):
            raise ValueError("unexpected inventory")
        dest.mkdir()
        for member in archive:
            if member.type != tarfile.REGTYPE:
                raise ValueError(f"unexpected type: {member.name}")
            content = archive.extractfile(member).read()
            if content != files[member.name]:
                raise ValueError(f"wrong contents: {member.name}")
            path = dest / member.name
            path.parent.mkdir(exist_ok=True, parents=True)
            with path.open("xb") as stream:
                stream.write(content)


def controls(root, files, tmp):
    def rejects(function, *args):
        try:
            function(*args)
        except ValueError as error:
            print("expected rejection:", error)
        else:
            raise RuntimeError(f"unexpected success: {function.__name__}")

    (root / "dummy.bin").write_bytes(b"excluded")
    if sources(root) != files:
        raise RuntimeError("unexpected export")
    for name in ("tests/test_core.py", "pi32v2_emu/pi32v2.toml", "pi32v2_emu/emu.c", "examples"):
        path = root / name
        saved = tmp / "saved"
        path.rename(saved)
        rejects(sources, root)
        path.symlink_to(saved)
        rejects(sources, root)
        path.unlink()
        saved.rename(path)
    for name in ("dummy.bin", "../outside", "/absolute"):
        rejects(unpack, pack({**files, name: b""}), files, tmp / "bad")


IDENTITY = """
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import pi32v2_emu as api
library = pathlib.Path(api.Core().L._name)
print(api.__file__, library)
if pathlib.Path(api.__file__) != pathlib.Path(sys.argv[1]) / 'pi32v2_emu/__init__.py':
    raise SystemExit('wrong module')
if library.parent.parent != pathlib.Path(sys.argv[2]):
    raise SystemExit('wrong cache')
"""


def exercise(tmp, root):
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp), LC_ALL="C.UTF-8")
    target = tmp / "installed"
    for tree in (root, target):
        cache = tmp / (tree.name + "-cache")
        env["PI32V2_EMU_BUILD"] = str(cache)

        def run(*args, cwd=tmp):
            subprocess.run(args, cwd=cwd, env=env, check=True)

        if tree == root:
            run("make", "PYTHON=" + sys.executable, "check", "demo-cpu", "demo-routine",
                "demo-machine", "demo-mini", "demo-trace", cwd=root)
        else:
            run(*PYTHON, "-m", "pip", "--isolated", "install", "--no-index", "--no-deps",
                "--no-cache-dir", "--no-build-isolation", "--target", target, root)
            for folder in ("examples", "tests"):
                shutil.copytree(root / folder, target / folder, ignore=shutil.ignore_patterns("__pycache__"))
            run(*PYTHON, target / "tests/run.py")
            for name in ("cpu", "routine", "machine", "mini", "trace"):
                run(*PYTHON, "-c", "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
                    "runpy.run_path(sys.argv.pop(1), run_name='__main__')",
                    target, root / f"examples/{name}.py", "--installed")
        run(*PYTHON, "-c", IDENTITY, tree, cache)
        run(*PYTHON, "-c", "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
            "runpy.run_module('pi32v2_emu.viewer_mini', run_name='__main__'); "
            "sys.exit('unexpected GTK import' if 'gi' in sys.modules else 0)", tree, "--check")
        generated, = cache.glob("*/pi32v2_gen.c")
        digest = hashlib.sha256(generated.read_bytes()).hexdigest()
        print("generated", digest)
        if tree == root:
            original = digest
        elif original != digest:
            raise RuntimeError("installed generation differs")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    files = sources(ROOT)
    if (ROOT / ".git").exists():
        check_git(ROOT, files)
    data = pack(files)
    out = ROOT / "dist"
    if out.is_symlink() or (out / ARCHIVE).is_symlink():
        raise ValueError("symlink in output path")
    out.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out, delete=False) as stream:
        stream.write(data)
    Path(stream.name).replace(out / ARCHIVE)
    print(hashlib.sha256(data).hexdigest(), out / ARCHIVE, len(files), "files")
    if args.check:
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            tmp = Path(directory)
            root = tmp / "source"
            unpack((out / ARCHIVE).read_bytes(), files, root)
            controls(root, files, tmp)
            subprocess.run([*PYTHON, root / "preview.py"], cwd=tmp, check=True)
            if (root / "dist" / ARCHIVE).read_bytes() != data:
                raise RuntimeError("re-export differs")
            exercise(tmp, root)


if __name__ == "__main__":
    main()
