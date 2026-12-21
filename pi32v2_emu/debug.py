"""Compare completed pre-step rows from Program, Core or Machine."""
from itertools import zip_longest
from typing import NamedTuple


class Difference(NamedTuple):
    index: int
    left_pc: int | None
    right_pc: int | None
    changes: dict[str, tuple[int, int]]


def first_difference(left, right) -> Difference | None:
    """Return the first differing row, or None for equal traces.

    A missing row has no PC and contributes no field comparisons.
    """
    names = ("pc", *(f"r{i}" for i in range(16)), "sp", "rets", "psr")
    for index, (a, b) in enumerate(zip_longest(left, right)):
        if a is None or b is None:
            return Difference(index, a[0] if a else None, b[0] if b else None, {})
        if a != b:
            av = (a[0], *a[1], *a[2:])
            bv = (b[0], *b[1], *b[2:])
            changes = {key: (x, y) for key, x, y in zip(names, av, bv, strict=True) if x != y}
            return Difference(index, a[0], b[0], changes)
    return None
