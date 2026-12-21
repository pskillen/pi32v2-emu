"""Run from an isolated Python process. Required modules and skipped tests fail closed."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import pi32v2_emu

if Path(pi32v2_emu.__file__).resolve().parent != ROOT / "pi32v2_emu":
    raise SystemExit("wrong package loaded")
names = sys.argv[1:] or ["test_compiled", "test_core", "test_generation", "test_installed", "test_routine", "test_machine", "test_soc", "test_buses", "test_viewer"]
suite = unittest.defaultTestLoader.loadTestsFromNames(names)
result = unittest.TextTestRunner(verbosity=2).run(suite)
if result.skipped or not result.testsRun or not result.wasSuccessful():
    raise SystemExit(1)
