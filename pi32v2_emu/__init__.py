"""Bounded execution of pi32v2 machine code."""
from ._build import build
from .machine import Device, Machine, Plain, RunResult
from .ac695n import AC695N
from .emu import BREAK, FAULT, IDLE, OK, STOPPED, Core, forms
from .routine import CallError, Program, parse_symbols

__all__ = ["Mini", "AC695N", "Device", "Machine", "Plain", "RunResult",
           "BREAK", "FAULT", "IDLE", "OK", "STOPPED", "Core", "build", "forms",
           "CallError", "Program", "parse_symbols"]


def __getattr__(name):
    if name == "Mini":
        from .mini import Mini
        return Mini
    raise AttributeError(name)
