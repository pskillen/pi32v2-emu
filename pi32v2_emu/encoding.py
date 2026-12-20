"""Raw instruction encoding for synthetic programs. Unspecified fields default to zero."""
import struct
import tomllib
from pathlib import Path


TABLE = {e["id"]: e for e in tomllib.loads((Path(__file__).parent / "pi32v2.toml").read_text())["insn"]}


def enc(insn_id, **raw):
    """Bytes of a table form with the given raw field values (letters as in the table's encoding)."""
    e = TABLE[insn_id]
    words = "".join(e["encoding"])
    fields = e.get("fields", {})
    bits = list(words)
    for name, v in raw.items():
        if name not in fields:
            raise KeyError(f"{insn_id}: unknown field {name}")
        spec = fields[name]
        letters = (spec.get("letters") if isinstance(spec, dict) else None) or name
        pos = [i for L in letters for i, ch in enumerate(words) if ch == L]
        if not pos:
            raise ValueError(f"{insn_id}: missing bits for {name}")
        if not isinstance(v, int) or not 0 <= v < (1 << len(pos)):
            raise ValueError(f"{insn_id}: {name} must fit {len(pos)} unsigned bits")
        for k, i in enumerate(pos):
            bits[i] = str((v >> (len(pos) - 1 - k)) & 1)
    bits = ["0" if ch not in "01" else ch for ch in bits]
    out = b""
    for w in range(len(bits) // 16):
        out += struct.pack("<H", int("".join(bits[16 * w:16 * w + 16]), 2))
    return out
