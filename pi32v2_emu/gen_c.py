"""Generate the pi32v2 CPU core's decode and execute C from the pinned instruction table (pi32v2.toml).

usage: python3 -I gen_c.py <out.c> [--table FILE]

One source of semantics: each form's body is the p-code that gen_sleigh.py writes for the SLEIGH spec (same rules,
same operands), translated here into C. So the C core implements exactly the forms the SLEIGH spec implements, and
Ghidra's p-code emulator on that spec is a like-for-like oracle. Forms the SLEIGH spec leaves opaque (CALLOTHER,
UnknownCondition, non-constant flows) get an exec function that stops the core with the form id.

Hand-written here, not generated from p-code: rep and rep.i (they set the framework's loop state), the operand-less
control forms cli, sti and csync, and the forms in HAND (cache, barrier and interrupt-control forms, testset.b,
shl3), which the p-code leaves opaque. Condition flags N, Z and V (the p-code writes only C) come from the table's
per-form notes (flag_rule). The framework itself (registers, memory, decode cache, if-blocks, rep loop-back,
parallel pairs, faults) is emu.c.

The output is deterministic and is build output (build/), not committed.
"""
import re
import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gen_sleigh as gs  # noqa: E402

MASK = {1: "0xffull", 2: "0xffffull", 4: "0xffffffffull"}
SRIDX = {n: i for i, n in enumerate(gs.SR)}
FUNCS = {"sext", "zext", "carry", "nan", "lzcount", "int2float", "trunc"}
CONTROL = {"op_csync": "", "op_cli": "c->sr[11] &= ~0x200u;", "op_sti": "c->sr[11] |= 0x200u;"}
RET_MASK = 0x07FFFFFE


class Opaque(Exception):
    pass


def m(code, size):
    return code if size == 8 else f"(({code}) & {MASK[size]})"


# ----------------------------------------------------------------------------------------------------------------
# P-code expression parser (the subset gen_sleigh.py writes)

TOKEN = re.compile(r"\s*(?:(0x[0-9a-fA-F]+|\d+)|(\$\(C\))|([sf](?:>>|<=|>=|==|!=|<|>|/|\+|-|\*))|([A-Za-z_]\w*)"
                   r"|(<<|>>|<=|>=|==|!=|\|\||&&|[-+*/&|^~!<>()\[\],:;=]))")
BINP = {"||": 1, "&&": 2, "|": 3, "^": 4, "&": 5,
        "==": 6, "!=": 6, "f==": 6, "f!=": 6,
        "<": 7, "<=": 7, ">": 7, ">=": 7, "s<": 7, "s<=": 7, "s>": 7, "s>=": 7, "f<": 7, "f<=": 7, "f>": 7, "f>=": 7,
        "<<": 8, ">>": 8, "s>>": 8, "+": 9, "-": 9, "f+": 9, "f-": 9, "*": 10, "/": 10, "s/": 10, "f*": 10, "f/": 10}


def tokenize(text):
    out, i = [], 0
    while i < len(text):
        if text[i:].strip() == "":
            break
        mt = TOKEN.match(text, i)
        if not mt:
            raise ValueError(f"cannot tokenize {text[i:]!r}")
        num, cflag, sop, ident, op = mt.groups()
        prev_val = out and (out[-1][0] in ("num", "id") or out[-1][1] in (")", "]"))
        if sop and not prev_val:          # an identifier such as 'sp' or 'sext', not a signed/float operator
            mt2 = re.compile(r"\s*([A-Za-z_]\w*)").match(text, i)
            out.append(("id", mt2.group(1)))
            i = mt2.end()
            continue
        if num:
            out.append(("num", int(num, 0)))
        elif cflag:
            out.append(("id", "$(C)"))
        elif sop:
            out.append(("op", sop))
        elif ident:
            out.append(("id", ident))
        else:
            out.append(("op", op))
        i = mt.end()
    return out


class Parser:
    def __init__(self, text):
        self.t = tokenize(text)
        self.i = 0

    def peek(self, k=0):
        return self.t[self.i + k] if self.i + k < len(self.t) else (None, None)

    def take(self, want=None):
        tok = self.peek()
        if want is not None and tok[1] != want:
            raise ValueError(f"expected {want!r}, got {tok!r}")
        self.i += 1
        return tok

    def done(self):
        return self.i >= len(self.t)

    def expr(self, minp=1):
        lhs = self.unary()
        while True:
            kind, op = self.peek()
            if kind != "op" or op not in BINP or BINP[op] < minp:
                return lhs
            self.take()
            rhs = self.expr(BINP[op] + 1)
            lhs = ("bin", op, lhs, rhs)

    def unary(self):
        kind, v = self.peek()
        if kind == "op" and v == "*" and self.peek(1)[1] == ":":
            self.take()
            self.take(":")
            n = self.take()[1]
            return ("load", n, self.unary())
        if kind == "op" and v in ("~", "-", "!"):
            self.take()
            return ("un", v, self.unary())
        return self.postfix(self.primary())

    def primary(self):
        kind, v = self.take()
        if kind == "num":
            return ("num", v)
        if kind == "op" and v == "(":
            e = self.expr()
            self.take(")")
            return e
        if kind == "id":
            if self.peek()[1] == "(":
                if v in FUNCS:
                    self.take("(")
                    args = [self.expr()]
                    while self.peek()[1] == ",":
                        self.take()
                        args.append(self.expr())
                    self.take(")")
                    return ("call", v, args)
                if self.peek(1)[0] == "num" and self.peek(2)[1] == ")":
                    self.take("(")
                    k = self.take()[1]
                    self.take(")")
                    return ("sub", ("sym", v), k)
                raise Opaque(f"user op {v}")
            return ("sym", v)
        raise ValueError(f"unexpected {kind} {v!r}")

    def postfix(self, node):
        while self.peek()[1] == ":" and self.peek(1)[0] == "num":
            self.take()
            node = ("trunc", node, self.take()[1])
        return node


# ----------------------------------------------------------------------------------------------------------------
# C code for p-code expressions. Every value is a uint64_t holding the varnode zero-extended to 64 bits.

class Ctx:
    def __init__(self, syms):
        self.syms = syms        # name -> (read code, size or None for constants, write template or None)
        self.locals = {}        # name -> size

    def lookup(self, name):
        if name in self.locals:
            return name, self.locals[name], f"{name} = {{v}};"
        if name in self.syms:
            return self.syms[name]
        raise ValueError(f"unknown symbol {name}")

    def size(self, n):
        k = n[0]
        if k == "num":
            return None
        if k == "sym":
            return self.lookup(n[1])[1]
        if k == "load":
            return n[1]
        if k == "trunc":
            return n[2]
        if k == "sub":
            s = self.size(n[1]) or 4
            return s - n[2]
        if k == "un":
            return 1 if n[1] == "!" else self.size(n[2])
        if k == "call":
            return 1 if n[1] in ("carry", "nan") else None
        if k == "bin":
            op = n[1]
            if BINP[op] in (1, 2, 6, 7):
                return 1
            if op in ("<<", ">>", "s>>"):
                return self.size(n[2])
            sa, sb = self.size(n[2]), self.size(n[3])
            return max(x for x in (sa, sb, 0) if x is not None) or None
        raise ValueError(k)

    def gen(self, n, want=None):
        """C code for node n, sized `want` where the node itself has no size. Returns (code, size)."""
        k = n[0]
        if k == "num":
            s = want or 8
            return f"{n[1] & ((1 << (8 * s)) - 1):#x}ull", s
        if k == "sym":
            code, s, _ = self.lookup(n[1])
            if s is None:                     # decoded constant (int64_t)
                s = want or 8
                return m(f"(uint64_t){code}", s), s
            return code, s
        if k == "load":
            a, _ = self.gen(n[2], 4)
            return f"rd{n[1]}(c, (uint32_t)({a}))", n[1]
        if k == "trunc":
            x, xs = self.gen(n[1], self.size(n[1]) or 8)
            return m(x, n[2]), n[2]
        if k == "sub":
            x, xs = self.gen(n[1], self.size(n[1]) or 4)
            out = xs - n[2]
            return m(f"({x} >> {8 * n[2]})", out), out
        if k == "un":
            op = n[1]
            if op == "!":
                x, _ = self.gen(n[2])
                return f"(uint64_t)(({x}) == 0)", 1
            s = self.size(n[2]) or want or 4
            x, _ = self.gen(n[2], s)
            return m(f"{op}{x}", s), s
        if k == "call":
            return self.call(n[1], n[2], want)
        if k == "bin":
            return self.bin(n[1], n[2], n[3], want)
        raise ValueError(k)

    def call(self, f, args, want):
        if f in ("sext", "zext"):
            xs = self.size(args[0]) or 4
            x, _ = self.gen(args[0], xs)
            s = want or 4
            if f == "zext":
                return (x if xs <= s else m(x, s)), s
            return m(f"(uint64_t)sxt({x}, {xs})", s), s
        if f == "carry":
            s = self.size(args[0]) or self.size(args[1]) or 4
            a, _ = self.gen(args[0], s)
            b, _ = self.gen(args[1], s)
            return f"(uint64_t)({m(f'{a} + {b}', s)} < {a})", 1
        if f == "nan":
            s = self.size(args[0]) or 4
            x, _ = self.gen(args[0], s)
            return f"fnan({x}, {s})", 1
        if f == "lzcount":
            xs = self.size(args[0]) or 4
            x, _ = self.gen(args[0], xs)
            return f"clzn({x}, {xs})", want or 4
        if f == "int2float":
            xs = self.size(args[0]) or 4
            x, _ = self.gen(args[0], xs)
            s = want or 4
            return f"i2f(sxt({x}, {xs}), {s})", s
        if f == "trunc":
            xs = self.size(args[0]) or 4
            x, _ = self.gen(args[0], xs)
            s = want or 4
            return m(f"f2i({x}, {xs})", s), s
        raise ValueError(f)

    def bin(self, op, a, b, want):
        if op in ("||", "&&"):
            x, _ = self.gen(a)
            y, _ = self.gen(b)
            return f"(uint64_t)(({x}) != 0 {op} ({y}) != 0)", 1
        if op in ("<<", ">>", "s>>"):
            s = self.size(a) or want or 4
            x, _ = self.gen(a, s)
            y, _ = self.gen(b, self.size(b) or 4)
            fn = {"<<": "shl", ">>": "shr", "s>>": "sar"}[op]
            return f"{fn}({x}, {y}, {s})", s
        sa, sb = self.size(a), self.size(b)
        if BINP[op] in (6, 7):
            s = sa or sb or 4
            x, _ = self.gen(a, s)
            y, _ = self.gen(b, s)
            if op.startswith("f"):
                return f"fcmp_{ {'f==': 'eq', 'f!=': 'ne', 'f<': 'lt', 'f<=': 'le', 'f>': 'gt', 'f>=': 'ge'}[op]}({x}, {y}, {s})", 1
            if op.startswith("s"):
                return f"(uint64_t)(sxt({x}, {s}) {op[1:]} sxt({y}, {s}))", 1
            return f"(uint64_t)({x} {op} {y})", 1
        s = max(x for x in (sa, sb, 0) if x is not None) or want or 4
        x, _ = self.gen(a, s)
        y, _ = self.gen(b, s)
        if op in ("&", "|", "^"):
            return f"({x} {op} {y})", s
        if op in ("+", "-", "*"):
            return m(f"{x} {op} {y}", s), s
        if op == "/":
            return f"udiv(c, {x}, {y})", s
        if op == "s/":
            return f"sdiv(c, {x}, {y}, {s})", s
        if op in ("f+", "f-", "f*", "f/"):
            return f"fop_{ {'f+': 'add', 'f-': 'sub', 'f*': 'mul', 'f/': 'div'}[op]}({x}, {y}, {s})", s
        raise ValueError(op)


def split_assign(stmt):
    """Split 'lhs = rhs' at the top-level assignment '='."""
    depth = 0
    for i, ch in enumerate(stmt):
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == "=" and depth == 0 and stmt[i - 1] not in "=!<>" and stmt[i + 1:i + 2] != "=":
            return stmt[:i].strip(), stmt[i + 1:].strip()
    return None


def flow_target(ctx, t, brtgt):
    t = t.strip()
    if t == "brtgt":
        if brtgt is None:
            raise Opaque("branch target without a branch operand")
        return brtgt
    mt = re.fullmatch(r"\[(.*)\]", t)
    if mt:
        code, _ = ctx.gen(Parser(mt.group(1)).expr(), 4)
        return f"(uint32_t)({code})"
    raise Opaque(f"flow to {t}")


def translate(ctx, body, brtgt, builds):
    """C statements for a p-code body."""
    out = []
    for stmt in (s.strip() for s in body.split(";")):
        if not stmt:
            continue
        mt = re.fullmatch(r"local (\w+):(\d+) = (.*)", stmt)
        if mt:
            name, size = mt.group(1), int(mt.group(2))
            code, cs = ctx.gen(Parser(mt.group(3)).expr(), size)
            ctx.locals[name] = size
            out.append(f"uint64_t {name} = {m(code, size) if cs > size else code};")
            continue
        if stmt == "delayslot(1)":
            out.append("if (emu_slot(c, next)) return;")
            continue
        mt = re.fullmatch(r"build (\w+)", stmt)
        if mt:
            out += builds[mt.group(1)]
            continue
        mt = re.fullmatch(r"(goto|call|return) (.*)", stmt)
        if mt:
            out.append(f"c->npc = {flow_target(ctx, mt.group(2), brtgt)}; c->br = 1; return;")
            continue
        mt = re.fullmatch(r"if \((.*)\) goto (.*)", stmt)
        if mt:
            cond, _ = ctx.gen(Parser(mt.group(1)).expr())
            out.append(f"if ({cond}) {{ c->npc = {flow_target(ctx, mt.group(2), brtgt)}; c->br = 1; return; }}")
            continue
        mt = re.fullmatch(r"(op_\w+)\(\)", stmt)
        if mt:
            if mt.group(1) not in CONTROL:
                raise Opaque(mt.group(1))
            out.append(CONTROL[mt.group(1)])
            continue
        parts = split_assign(stmt)
        if parts is None:
            raise Opaque(f"statement {stmt!r}")
        lhs, rhs = parts
        mt = re.fullmatch(r"\*:(\d+) (.*)", lhs)
        if mt:
            size = int(mt.group(1))
            a, _ = ctx.gen(Parser(mt.group(2)).expr(), 4)
            v, vs = ctx.gen(Parser(rhs).expr(), size)
            out.append(f"wr{size}(c, (uint32_t)({a}), {m(v, size) if vs > size else v});")
            continue
        _, size, tmpl = ctx.lookup(lhs)
        if tmpl is None:
            raise Opaque(f"write to {lhs}")
        v, vs = ctx.gen(Parser(rhs).expr(), size)
        out.append(tmpl.format(v=m(v, size) if vs > size else v))
    return out


# ----------------------------------------------------------------------------------------------------------------
# Operands

def raw_expr(e, letters):
    """C expression (uint32_t) for a field's raw bits, and its width."""
    rs = gs.runs(e.positions(letters))
    width = sum(hi - lo + 1 for _, hi, lo in rs)
    parts, shift = [], width
    for w, hi, lo in rs:
        n = hi - lo + 1
        shift -= n
        p = f"((W{w} >> {lo}) & {(1 << n) - 1:#x}u)"
        parts.append(f"({p} << {shift})" if shift else p)
    return " | ".join(parts), width, rs


def named_syms():
    syms = {}
    for i in range(16):
        syms[f"r{i}"] = (f"(uint64_t)c->r[{i}]", 4, f"c->r[{i}] = (uint32_t)({{v}});")
    for name, i in SRIDX.items():
        # reti, rete, retx and rets keep bits 26..1 (table, pop.rets_rl and mov.sr_r notes)
        cut = f" & {RET_MASK:#x}u" if i < 4 else ""
        syms[name] = (f"(uint64_t)c->sr[{i}]", 4, f"c->sr[{i}] = (uint32_t)({{v}}){cut};")
    for i in range(8):
        syms[f"r{2 * i + 1}_r{2 * i}"] = (f"pair(c, {2 * i})", 8, f"setpair(c, {2 * i}, {{v}});")
    syms["mult_addr"] = ("(uint64_t)c->mult_addr", 4, "c->mult_addr = (uint32_t)({v});")
    syms["rep_count"] = ("(uint64_t)c->rep_count", 4, "c->rep_count = (uint32_t)({v});")
    syms["cres"] = ("(uint64_t)c->cres", 1, "c->cres = (uint8_t)({v});")
    syms["$(C)"] = ("(uint64_t)((c->sr[5] >> 1) & 1u)", 1, "c->sr[5] = (c->sr[5] & ~2u) | (uint32_t)((({v}) & 1u) << 1);")
    syms["inst_next"] = ("(uint64_t)next", 4, None)
    syms["inst_start"] = ("(uint64_t)pc", 4, None)
    return syms


def operands(e, ops):
    """(C declarations, symbol table additions, {letter: C value name}) for one entry."""
    decls, syms, val = [], {}, {}
    for L, spec in e.fields.items():
        kind = spec.get("kind", "")
        raw, width, rs = raw_expr(e, spec.get("letters", L))
        o = f"o_{L}"
        sym = ops.val.get(L)
        if kind in ("gpr", "gpr_lo", "gpr_hi", "pair", "sr"):
            idx = {"gpr": raw, "gpr_lo": raw, "gpr_hi": f"8u + ({raw})", "pair": f"2u * ({raw})", "sr": raw}[kind]
            decls.append(f"const uint32_t {o} = {idx};")
            if kind == "pair":
                syms[sym] = (f"pair(c, {o})", 8, f"setpair(c, {o}, {{v}});")
            elif kind == "sr":
                syms[sym] = (f"(uint64_t)c->sr[{o}]", 4, f"setsr(c, {o}, (uint32_t)({{v}}));")
            else:
                syms[sym] = (f"(uint64_t)c->r[{o}]", 4, f"c->r[{o}] = (uint32_t)({{v}});")
            val[L] = o
            continue
        if kind in ("rlist4", "rmask", "srmask"):
            decls.append(f"const uint32_t {o} = {raw};")
            val[L] = o
            continue
        signed = kind == "simm"
        sraw = f"sxw({raw}, {width})" if signed else f"(int64_t)({raw})"
        if kind == "modimm":
            v = f"(int64_t)modimm({raw}, {1 if spec.get('invert') else 0})"
        elif kind == "enum" or kind == "pair_regs":
            v = f"(int64_t)({raw})"
        elif kind in ("bit", "invbit"):
            v = f"(int64_t)(1ull << ({raw}))" + (" ^ 0xffffffffll" if kind == "invbit" else "")
        elif kind in ("uimm", "simm"):
            if spec.get("zero_as") is not None:
                z = spec["zero_as"]
                nz = f"(int64_t)({raw})" if len(rs) == 1 else sraw
                v = f"(({raw}) == 0 ? (int64_t){z} : {nz})"
            else:
                scale, add = spec.get("scale", 1), spec.get("add", 0)
                v = sraw + (f" * {scale}" if scale != 1 else "") + (f" + {add}" if add else "")
        else:
            raise ValueError(f"{e.id}: kind {kind}")
        decls.append(f"const int64_t {o} = {v};")
        if sym and sym != "brtgt":
            syms[sym] = (o, None, None)
        val[L] = o
    return decls, syms, val


def list_builds(e, ops, val, ctx_syms, list_mode):
    """C for each register-list operand's `build` (push/pop/ldm/stm sequences)."""
    out = {}
    for L, spec in e.fields.items():
        kind = spec.get("kind", "")
        if kind not in ("rlist4", "rmask", "srmask"):
            continue
        mode = list_mode or "push"
        lines = []
        if kind == "rlist4":
            lines.append(f"switch ({val[L]}) {{")
            for raw in range(16):
                hi_r, lo_r = (3, raw) if raw < 4 else (raw, 4)
                regs = [f"r{r}" for r in range(hi_r, lo_r - 1, -1)]
                lines.append(f"case {raw}: {{")
                lines += translate(Ctx(ctx_syms), gs.list_ops(regs, mode), None, {})
                lines.append("break; }")
            lines.append("}")
        else:
            names = gs.REGS if kind == "rmask" else gs.SR
            rs = gs.runs(e.positions(spec.get("letters", L)))
            n = rs[0][1] - rs[0][2] + 1
            order = list(range(n))
            if mode in ("push", "stmd"):
                order.reverse()
            for b in order:
                lines.append(f"if (({val[L]} >> {b}) & 1u) {{")
                lines += translate(Ctx(ctx_syms), gs.list_ops([names[b]], mode), None, {})
                lines.append("}")
        out[ops.val[L]] = lines
    return out


# ----------------------------------------------------------------------------------------------------------------
# Condition flags. psr bits 3..0 are N Z C V (table: mov.r_sr, testset.b). The p-code writes only C, and only for
# some forms; the table's notes say, per form, which flags it writes. A form gets a flag rule here when its notes
# (or its base form's, for a `#` twin) state one of these, and its syntax names the operands:
#
#   add / sub / addc / subc   "Writes N, Z, C and V" (or "Sets the carry flag", add.rrr and sub.rrr): N Z C V from
#                             the sum or difference, C = carry out (sub: 1 = no borrow), V = signed overflow
#   nz                        "N and Z follow the result" (C and V kept)
#   shift                     "C is the last bit shifted out": N Z from the result, C the last bit out (kept for a
#                             count of 0), V kept; a register count is its low 8 bits, above 32 acts as 32
#   pshift                    "only C is written": the 64-bit pair shifts, C only
#   mac                       "carry) becomes": madd/msub into a pair, C only (carry out of the 64-bit sum; msub:
#                             1 = no borrow)
#   nz (div)                  "bit 2 is quotient == 0": the 32-bit divides, N Z from the quotient
#
# The rule replaces the p-code's C. Forms whose notes say they write flags but that fit none of the rules keep the
# p-code's flags and are listed by the generator (FLAGS_OPEN).

ADDSUB = re.compile(r"\{(\w)\} = \{(\w)\} ([-+]) \{(\w)\}( \+ c| - !c)?")
ADDSUB_IN = re.compile(r"\{(\w)\} ([-+])= \{(\w)\}")
SHIFT = re.compile(r"\{(\w)\} = \{(\w)\} (<<<|<<|>>>|>>) \{(\w)\}")
SHIFT_IN = re.compile(r"\{(\w)\} (<<<|<<|>>>|>>)= \{(\w)\}")
SHIFT_KIND = {"<<": 0, ">>": 1, ">>>": 2, "<<<": 3}
FLAGS_OPEN = []
# lsl.rri's notes state no flag rule; it is taken as the other 32-bit shifts' (inferred, not hardware-tested)
FLAG_TEXT_EXTRA = {"lsl.rri": "C is the last bit shifted out"}


def flag_rule(e, text):
    """(kind, details) for a form's flag rule, or None."""
    syn = e.syntax.rstrip().removesuffix("#").strip()
    text = text + " " + FLAG_TEXT_EXTRA.get(e.id.removesuffix(".p"), "")
    if re.search(r"Writes N, Z, C and V|N, Z, C \([^)]*\) and V \([^)]*\) are all written|Sets the carry flag", text):
        mt = ADDSUB.fullmatch(syn)
        if mt:
            d, a, op, b, cin = mt.groups()
            kind = ("add" if op == "+" else "sub") + ("c" if cin else "")
            return kind, (d, a, b)
        mt = ADDSUB_IN.fullmatch(syn)
        if mt:
            d, op, b = mt.groups()
            return ("add" if op == "+" else "sub"), (d, d, b)
        return None
    if "only C is written" in text:
        mt = SHIFT_IN.fullmatch(syn)
        if mt:
            d, op, n = mt.groups()
            return "pshift", (d, d, n, SHIFT_KIND[op])
        return None
    if "C is the last bit shifted out" in text:
        mt = SHIFT.fullmatch(syn)
        if mt:
            d, s, op, n = mt.groups()
            return "shift", (d, s, n, SHIFT_KIND[op])
        mt = SHIFT_IN.fullmatch(syn)
        if mt:
            d, op, n = mt.groups()
            return "shift", (d, d, n, SHIFT_KIND[op])
        return None
    mt = re.fullmatch(r"\{(\w)\} ([-+])= \{(\w)\} \* \{(\w)\} \((u|s)\)", syn)
    if mt and "carry) becomes" in text:
        d, op, a, b, sign = mt.groups()
        return "mac", (d, a, b, op == "-", sign == "s")
    if ("N and Z follow the result" in text and not re.search(r"C is (the|a) ", text)) \
            or "bit 2 is quotient == 0" in text:
        mt = re.match(r"\{(\w)\} (?:[-+*&|^]?=|<=) ", syn)
        if mt:
            return "nz", (mt.group(1),)
    return None


def claims_flags(text):
    return bool(re.search(r"Writes N|writes N|Flags: (?!none)|[Ss]ets the carry|carry\) becomes|C is the", text))


def letter_read(e, val, L):
    """C (uint64_t) for an operand letter's value: a register's contents, a pair's 64 bits, an immediate."""
    kind = e.fields[L].get("kind", "")
    if kind in ("gpr", "gpr_lo", "gpr_hi"):
        return f"(uint64_t)c->r[{val[L]}]"
    if kind == "pair":
        return f"pair(c, {val[L]})"
    return f"((uint64_t){val[L]} & 0xffffffffull)"


def count_read(e, val, L):
    kind = e.fields[L].get("kind", "")
    if kind in ("gpr", "gpr_lo", "gpr_hi"):
        return f"(c->r[{val[L]}] & 0xffu)"           # a register count is its low 8 bits (table, shift notes)
    return f"(uint32_t){val[L]}"


def flag_code(e, val, rule):
    """(lines before the body, lines after it) for a flag rule."""
    kind, d = rule
    if kind in ("add", "sub", "addc", "subc"):
        dst, a, b = d
        cin = {"add": "0u", "sub": "1u"}.get(kind, "((c->sr[5] >> 1) & 1u)")
        pre = [f"const uint32_t fl_a = (uint32_t){letter_read(e, val, a)}, fl_b = (uint32_t){letter_read(e, val, b)}, "
               f"fl_c = {cin};"]
        fn = "flags_add" if kind.startswith("add") else "flags_sub"
        return pre, [f"{fn}(c, fl_a, fl_b, fl_c, (uint32_t){letter_read(e, val, dst)});"]
    if kind == "nz":
        return [], [f"flags_nz(c, (uint32_t){letter_read(e, val, d[0])});"]
    if kind == "mac":
        dst, a, b, sub, signed = d
        ext = "(uint64_t)(int64_t)(int32_t)" if signed else "(uint64_t)"
        pre = [f"const uint64_t fl_old = {letter_read(e, val, dst)}, "
               f"fl_p = {ext}(uint32_t){letter_read(e, val, a)} * {ext}(uint32_t){letter_read(e, val, b)};"]
        return pre, [f"flags_mac(c, fl_old, fl_p, {int(sub)});"]
    dst, src, n, sk = d
    pre = [f"const uint64_t fl_x = {letter_read(e, val, src)}; const uint32_t fl_n = {count_read(e, val, n)};"]
    # a register count: redo the result with the count's low 8 bits (the p-code shifts by the whole register)
    regcount = e.fields[n].get("kind", "") in ("gpr", "gpr_lo", "gpr_hi") and sk != 3
    if kind == "shift":
        post = [f"c->r[{val[dst]}] = shift32({sk}, (uint32_t)fl_x, fl_n);"] if regcount else []
        return pre, post + [f"flags_shift(c, {sk}, (uint32_t)fl_x, fl_n, (uint32_t){letter_read(e, val, dst)});"]
    post = [f"setpair(c, {val[dst]}, shift64({sk}, fl_x, fl_n));"] if regcount else []
    return pre, post + [f"flags_pshift(c, {sk}, fl_x, fl_n);"]


# Forms the p-code leaves opaque (CALLOTHER) whose semantics the framework supplies by hand, from the table's
# summary and hardware notes. Each has a unit test (tests/test_core.py).
HAND = {
    # cache and barrier forms: no architectural effect (hardware: registers, flags, sp, rets and memory unchanged)
    "pfetch": [], "flush": [], "iflush": [], "flushinv": [], "ssync": [],
    # btbclr is modelled as a branch-buffer clear.
    "btbclr": [],
    "cli.r": ["{ uint32_t old = c->sr[11]; c->sr[11] = old & ~0x200u; c->r[o_x] = old; }"],
    "sti.r": ["c->sr[11] = (c->sr[11] & ~0x200u) | (c->r[o_x] & 0x200u);"],
    "testset.b": ["{ uint32_t a = c->r[o_x]; uint64_t old = rd1(c, a); wr1(c, a, 0xffu);",
                  "  c->sr[5] = (c->sr[5] & ~0xfu) | (uint32_t)(old & 0xfu); }"],
    "swi": ["c->swi_pending |= 1u << ((uint32_t)o_n & 7u);"],
    "idle": ["c->idle = 1;"],
    "shl3.rri": ["c->r[o_d] = shl3(c->r[o_s], (uint32_t)o_n);"],
    "shl3.rr": ["c->r[o_d] = shl3(c->r[o_d], c->r[o_s] & 0xffu);"],
}

FLAG_PAIR, FLAG_OPAQUE, FLAG_BLOCK, FLAG_REP = 1, 2, 4, 8
FLAG_PCODE_C, FLAG_RULE = 16, 32     # the p-code writes C (or psr); a flag rule writes N Z C V (lockstep uses both)


def form(e, text=""):
    """(exec function body lines, flags, opaque reason) for one entry; text is its table summary and notes."""
    g = gs.Gen()
    ops = gs.Ops(g, e)
    list_mode, branch_letter = gs.operand_modes(e)
    gs.build_operands(g, e, ops, list_mode, branch_letter)
    decls, syms, val = operands(e, ops)
    allsyms = named_syms()
    allsyms.update(syms)
    brtgt = f"(uint32_t)(next + {val[branch_letter]})" if branch_letter else None
    flags = 0
    pre = [f"const uint32_t W{k} = w[{k}];" for k in range(len(e.words))] + decls
    pre.append("(void)pc; (void)next;" + "".join(f" (void){v};" for v in val.values())
               + "".join(f" (void)W{k};" for k in range(len(e.words))))
    if e.syntax.startswith("rep "):
        n = val[e.body or "n"]
        lines = [f"const uint32_t nb = (uint32_t){n};"]
        if e.id == "rep":
            r = val["r"]
            lines += [f"c->rep_count = c->r[{r}];",
                      f"if (c->r[{r}] == 0) {{ c->npc = next + nb; c->br = 1; return; }}",
                      f"c->r[{r}] = 0;"]
        else:
            lines.append(f"c->rep_count = (uint32_t){val['n']};")
        lines.append("c->rep_start = next; c->rep_end = next + nb; c->rep_active = 1;")
        return pre + lines, FLAG_REP, None
    rule = flag_rule(e, text)
    if e.id in HAND:
        lines = list(HAND[e.id])
    else:
        body, ok = gs.entry_body(g, e, ops)
        if "delayslot" in body:
            flags |= FLAG_PAIR
        try:
            builds = list_builds(e, ops, val, allsyms, list_mode)
            lines = translate(Ctx(allsyms), body, brtgt, builds)
        except Opaque as ex:
            return pre, flags | FLAG_OPAQUE, str(ex)
        if any("c->sr[5] =" in ln or "setsr(" in ln for ln in lines + sum(builds.values(), [])):
            flags |= FLAG_PCODE_C
    if rule:
        flags |= FLAG_RULE
        fpre, fpost = flag_code(e, val, rule)
        lines = fpre + lines + fpost
    elif claims_flags(text):
        FLAGS_OPEN.append(e.id)
    if e.block:
        flags |= FLAG_BLOCK
        lines.append(f"c->blk_mode = 1; c->blk_cnt = (uint8_t){val[e.block['then']]}; "
                     f"c->blk_else = (uint8_t){val[e.block['else']]};")
    return pre + lines, flags, None


def masks(e):
    out = []
    for word in e.words:
        mk = int("".join("1" if ch in "01" else "0" for ch in word), 2)
        vl = int("".join(ch if ch in "01" else "0" for ch in word), 2)
        out.append((mk, vl))
    while len(out) < 3:
        out.append((0, 0))
    return out


def cname(i, e):
    return f"ex_{i}_" + re.sub(r"\W", "_", e.id)


def main():
    table = gs.TABLE
    if "--table" in sys.argv:
        table = Path(sys.argv[sys.argv.index("--table") + 1])
    raw = tomllib.loads(table.read_text())
    entries = [gs.Entry(x) for x in raw["insn"]]
    text = {x["id"]: x.get("summary", "") + " " + x.get("notes", "") for x in raw["insn"]}
    out = ["/* pi32v2 decode and execute, GENERATED by gen_c.py from the pi32v2-isa instruction table",
           " * (jvitkauskas/pi32v2-isa, isa/pi32v2.toml, CC0-1.0). Do not edit: change the generator.",
           " * Included by emu.c; the helpers it calls (rdN, wrN, shl, sxt, emu_slot, ...) live there. */", ""]
    table_rows, stats = [], {"ok": 0, "opaque": 0}
    for i, e in enumerate(entries):
        base = e.id[:-2] if e.id.endswith(".p") and e.id[:-2] in text else e.id     # a `#` twin: its base's notes
        lines, flags, why = form(e, text[base])
        fn = cname(i, e)
        out.append(f"/* {e.id}: {e.syntax} */")
        out.append(f"static void {fn}(emu_t *c, const uint16_t *w, uint32_t pc, uint32_t next) {{")
        out += ["    " + ln for ln in lines]
        if flags & FLAG_OPAQUE:
            out.append(f"    emu_opaque(c, {i}, pc);")
            stats["opaque"] += 1
        else:
            stats["ok"] += 1
        out.append("}")
        mk = masks(e)
        reason = (why or "").replace("\\", "\\\\").replace('"', "'")
        table_rows.append(f'    {{"{e.id}", "{reason}", {len(e.words)}, {flags}, '
                          f'{{{mk[0][0]:#06x}, {mk[1][0]:#06x}, {mk[2][0]:#06x}}}, '
                          f'{{{mk[0][1]:#06x}, {mk[1][1]:#06x}, {mk[2][1]:#06x}}}, {fn}}},')
    out.append("")
    out.append(f"#define NFORMS {len(entries)}")
    out.append("static const form_t FORMS[NFORMS] = {")
    out += table_rows
    out.append("};")
    Path(sys.argv[1]).write_text("\n".join(out) + "\n")
    print(f"forms {len(entries)}, executable {stats['ok']}, opaque {stats['opaque']}")
    if "-v" in sys.argv:
        print("flag rule not modelled (p-code flags kept):", " ".join(FLAGS_OPEN))


if __name__ == "__main__":
    main()
