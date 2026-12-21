import struct
import unittest

from pi32v2_emu import emu
from pi32v2_emu.encoding import TABLE, enc

BASE = 0x1000

def core_with(code, **regs):
    c = emu.Core()
    c.map(0, 0x10000)
    c.poke(BASE, code)
    for k, v in regs.items():
        c.set_reg(k, v)
    c.set_reg("sp", 0x8000)
    c.pc = BASE
    return c


class Decode(unittest.TestCase):
    def test_every_table_example_decodes_to_its_own_form(self):
        c = emu.Core()
        c.map(0, 0x100)
        bad = []
        n = 0
        for e in TABLE.values():
            for ex in e.get("example", []):
                b = bytes.fromhex(ex["bytes"])
                c.poke(0, b + bytes(8 - len(b)))
                got, ln = c.decode(0)
                n += 1
                if got != e["id"] or ln != len(b):
                    bad.append((e["id"], ex["bytes"], got, ln))
        self.assertEqual(n, 6093)
        self.assertEqual(bad, [])

    def test_form_counts(self):
        fs = emu.forms()
        self.assertEqual(len(fs), len(TABLE))
        opaque = [f for f in fs if f[1] & emu.F_OPAQUE]
        # every form gen_sleigh gives real p-code runs here (541), plus the 13 hand-written ones (gen_c.HAND)
        self.assertEqual(len(fs) - len(opaque), 554)
        for name in ("add.rrr", "rep", "rep.i", "if.eq.rr", "cli", "sti", "csync", "push.rets_rl", "pop.pc_rl",
                     "pfetch", "testset.b", "swi", "idle", "shl3.rri"):
            self.assertFalse(dict((f[0], f[1]) for f in fs)[name] & emu.F_OPAQUE, name)

class Execute(unittest.TestCase):
    def test_add_and_carry(self):
        code = enc("li.u8", r=1, n=5) + enc("li.u8", r=2, n=7) + enc("add.rrr", d=0, a=1, b=2) + enc("sub.rrr", d=3, a=1, b=2)
        c = core_with(code)
        self.assertEqual(c.run(4), 4)
        self.assertEqual(c.r[0], 12)
        self.assertEqual(c.r[3], (5 - 7) & 0xFFFFFFFF)
        self.assertEqual((c.get_reg("psr") >> 1) & 1, 0)          # 5 - 7 borrows: C clear
        c = core_with(enc("sub.rrr", d=3, a=2, b=1), r1=5, r2=7)
        c.run(1)
        self.assertEqual((c.get_reg("psr") >> 1) & 1, 1)

    def test_parallel_pair_reads_old_registers(self):
        # r1 = r2 #  r2 = r1 : one step, a swap
        c = core_with(enc("mov.rr.p", x=1, y=2) + enc("mov.rr", x=2, y=1), r1=1, r2=2)
        self.assertEqual(c.run(1), 1)
        self.assertEqual((c.r[1], c.r[2]), (2, 1))
        self.assertEqual(c.pc, BASE + 4)

    def test_rep_immediate(self):
        # rep 2 3 { r0 += r1 }
        c = core_with(enc("rep.i", b=0, n=2) + enc("add.rr", d=0, s=1) + enc("li.u8", r=4, n=9), r1=5)
        self.assertEqual(c.run(5), 5)
        self.assertEqual(c.r[0], 15)
        self.assertEqual(c.r[4], 9)
        self.assertEqual(c.pc, BASE + 6)

    def test_rep_register_and_zero_count(self):
        body = enc("add.rr", d=0, s=1)
        c = core_with(enc("rep", n=0, r=3) + body + enc("li.u8", r=4, n=1), r1=2, r3=4)
        c.run(6)
        self.assertEqual((c.r[0], c.r[3], c.r[4]), (8, 0, 1))
        c = core_with(enc("rep", n=0, r=3) + body + enc("li.u8", r=4, n=1), r1=2, r3=0)
        c.run(2)
        self.assertEqual((c.r[0], c.r[4]), (0, 1))                 # body skipped

    def test_if_block_then_and_else(self):
        # if (r1 == r2) { r3 = 1 } else { r3 = 2 }  r4 = 7
        code = (enc("if.eq.rr", r=1, s=2, t=0, e=1) + enc("li.u8", r=3, n=1) + enc("li.u8", r=3, n=2)
                + enc("li.u8", r=4, n=7))
        for (a, b), want in (((5, 5), 1), ((5, 6), 2)):
            c = core_with(code, r1=a, r2=b)
            self.assertEqual(c.run(4), 4)
            self.assertEqual((c.r[3], c.r[4]), (want, 7))

    def test_call_and_return(self):
        # call +2 (skips the li), li r5 = 1 ; target: rts ; ...
        code = enc("call.s", n=1) + enc("li.u8", r=5, n=1) + enc("rts")
        c = core_with(code)
        c.run(1)
        self.assertEqual(c.pc, BASE + 4)
        self.assertEqual(c.get_reg("rets"), BASE + 2)
        c.run(1)
        self.assertEqual(c.pc, BASE + 2)

    def test_backward_short_call(self):
        # The linked example calls ten bytes back from the following PC.
        # Also cover the most negative signed eight-bit halfword displacement.
        for raw, delta in [(251, -10), (128, -256)]:
            c = core_with(enc("call.s", n=raw), r0=17, rets=0x4000, psr=0xb)
            before = c.r, c.get_reg("sp"), c.get_reg("psr")
            self.assertEqual(c.step(), 1)
            self.assertEqual((c.pc, c.get_reg("rets")), (BASE + 2 + delta, BASE + 2))
            self.assertEqual((c.r, c.get_reg("sp"), c.get_reg("psr")), before)

    def test_save_rets_and_pop_directly_to_pc(self):
        c = core_with(enc("push.rets") + enc("pop.pc"), rets=0x07fffffe, r1=23, psr=0xd)
        c.poke(0x7ff8, b"!" * 12)
        before = c.r, c.get_reg("psr")
        self.assertEqual(c.step(), 1)
        self.assertEqual((c.get_reg("sp"), c.pc), (0x7ffc, BASE + 2))
        self.assertEqual(c.peek(0x7ff8, 12), b"!!!!" + bytes.fromhex("fe ff ff 07") + b"!!!!")
        self.assertEqual((c.r, c.get_reg("psr")), before)
        # A nested call replaces RETS. The pop must still use the saved word.
        c.set_reg("rets", 0x2000)
        self.assertEqual(c.step(), 1)
        self.assertEqual((c.get_reg("sp"), c.pc, c.get_reg("rets")), (0x8000, 0x07fffffe, 0x2000))
        self.assertEqual((c.r, c.get_reg("psr")), before)

    def test_push_pop_round_trip(self):
        code = enc("push.rets_rl", l=4) + enc("li.u8", r=4, n=0) + enc("pop.pc_rl", l=4)
        c = core_with(code, r4=0x1234, rets=0x2000)
        c.run(3)
        self.assertEqual((c.r[4], c.pc, c.get_reg("sp")), (0x1234, 0x2000, 0x8000))

    def test_opaque_form_faults_with_its_id(self):
        c = core_with(enc("sat16.s.rr", r=0, s=1))
        self.assertEqual(c.run(1), 0)
        self.assertEqual(c.status, emu.FAULT)
        self.assertIn("sat16.s.rr", c.error)
        self.assertEqual((c.pc, c.steps), (BASE, 0))
        self.assertIn("00001000", c.error)

    def test_memory_callback_and_unmapped_fault(self):
        c = core_with(enc("li.u32", r=1, n=0xABC000) + enc("mov.rr", x=2, y=1))
        c.run(2)
        self.assertEqual(c.r[2], 0xABC000)
        seen = []

        def mmio(addr, size, write, value):
            seen.append((addr, size, write, value))
            return 0xCAFEF00D if not write else None
        # a word load through r1 from the peripheral space
        ld = next(i for i, e in TABLE.items() if e["syntax"] == "{d} = [{b}+{n}]" and i.startswith("ld.w"))
        st = next(i for i, e in TABLE.items() if e["syntax"] == "[{b}+{n}] = {d}" and i.startswith("st.w"))
        c = core_with(enc(ld, d=2, b=1, n=0) + enc(st, d=2, b=1, n=1), r1=0xABC000)
        c.run(2)
        self.assertEqual(c.status, emu.FAULT)
        self.assertIn("00abc000", c.error)
        c = core_with(enc(ld, d=2, b=1, n=0) + enc(st, d=2, b=1, n=1), r1=0xABC000)
        c.set_mmio(mmio)
        self.assertEqual(c.run(2), 2)
        self.assertEqual(c.r[2], 0xCAFEF00D)
        self.assertEqual(seen[0][:3], (0xABC000, 4, False))
        self.assertTrue(seen[1][2])

    def test_self_modifying_store_invalidates_decode(self):
        # run li r3 = 1 (now in the decode cache), let the program store li r3 = 2 over it, run it again
        new = struct.unpack("<H", enc("li.u8", r=3, n=2))[0]
        st = next(i for i, e in TABLE.items() if e["syntax"] == "h[{b}+{n}] = {d}" and i.startswith("st.h"))
        c = core_with(enc("li.u8", r=3, n=1) + enc(st, d=4, b=5, n=0), r4=new, r5=BASE)
        c.run(2)
        self.assertEqual(c.r[3], 1)
        c.pc = BASE
        c.run(1)
        self.assertEqual(c.r[3], 2)


N, Z, C, V = 8, 4, 2, 1


def flags_after(code, n=1, psr=0, **regs):
    c = core_with(code, **regs)
    c.set_reg("psr", psr)
    c.run(n)
    return c, c.get_reg("psr") & 0xF


class Flags(unittest.TestCase):
    """N Z C V (psr bits 3..0) according to the instruction table."""

    def test_add_writes_all_four(self):
        add = enc("add.rrr", d=0, a=1, b=2)
        self.assertEqual(flags_after(add, r1=1, r2=2)[1], 0)
        self.assertEqual(flags_after(add, r1=0xFFFFFFFF, r2=1)[1], Z | C)
        self.assertEqual(flags_after(add, r1=0x7FFFFFFF, r2=1)[1], N | V)
        self.assertEqual(flags_after(add, r1=0x80000000, r2=0x80000000)[1], Z | C | V)

    def test_immediate_add_writes_flags_too(self):
        # the p-code sets no carry for the .ri forms; the table says N Z C V
        self.assertEqual(flags_after(enc("add.ri.u5", r=1, n=1), r1=0xFFFFFFFF)[1], Z | C)

    def test_sub_carry_is_no_borrow(self):
        sub = enc("sub.rrr", d=0, a=1, b=2)
        self.assertEqual(flags_after(sub, r1=5, r2=5)[1], Z | C)
        self.assertEqual(flags_after(sub, r1=5, r2=7)[1], N)
        self.assertEqual(flags_after(sub, r1=0x80000000, r2=1)[1], C | V)

    def test_addc_subc_use_and_set_carry(self):
        c, f = flags_after(enc("addc.rrr", r=0, s=1, t=2), psr=C, r1=0xFFFFFFFF, r2=0)
        self.assertEqual((c.r[0], f), (0, Z | C))
        c, f = flags_after(enc("subc.rrr", r=0, s=1, t=2), psr=0, r1=5, r2=4)
        self.assertEqual((c.r[0], f), (0, Z | C))

    def test_logic_sets_n_and_z_and_keeps_c_v(self):
        orr = enc("or.rr", d=1, s=2)
        self.assertEqual(flags_after(orr, psr=C | V, r1=0, r2=0)[1], Z | C | V)
        self.assertEqual(flags_after(orr, psr=0, r1=0x80000000, r2=0)[1], N)

    def test_shift_carry_is_the_last_bit_out(self):
        lsl = enc("lsl.rrr", r=0, s=1, t=2)
        self.assertEqual(flags_after(lsl, r1=0x80000001, r2=1)[1], C)
        self.assertEqual(flags_after(lsl, psr=C | V, r1=1, r2=0)[1], C | V)        # count 0 keeps C
        c, f = flags_after(lsl, psr=V, r1=0x40000000, r2=0x101)                   # count = low 8 bits
        self.assertEqual(f, N | V)
        pair = enc("lsl.pair.i", r=0, n=4)
        self.assertEqual(flags_after(pair, psr=N | Z, r0=0, r1=0x18000000)[1], N | Z | C)   # only C

    def test_divide_sets_n_z_and_a_zero_divisor_gives_zero(self):
        div = enc("div.u.rrr", r=0, s=1, t=2)
        c, f = flags_after(div, psr=C | V, r1=7, r2=0)
        self.assertEqual((c.status, c.r[0], f), (emu.OK, 0, Z | C | V))
        c, f = flags_after(div, psr=0, r1=0xFFFFFFFF, r2=1)
        self.assertEqual((c.r[0], f), (0xFFFFFFFF, N))

    def test_multiply_accumulate_writes_only_carry(self):
        madd = enc("madd.u.prr", r=0, s=2, t=3)
        c, f = flags_after(madd, psr=N | Z | V, r0=0xFFFFFFFF, r1=0xFFFFFFFF, r2=1, r3=1)
        self.assertEqual((c.r[0], c.r[1], f), (0, 0, N | Z | C | V))
        msub = enc("msub.u.prr", r=0, s=2, t=3)
        self.assertEqual(flags_after(msub, r0=1, r1=0, r2=2, r3=1)[1], 0)          # borrow: C clear
        self.assertEqual(flags_after(msub, r0=2, r1=0, r2=2, r3=1)[1], C)

    def test_moves_and_loads_leave_flags(self):
        self.assertEqual(flags_after(enc("li.u8", r=1, n=0), psr=0xF)[1], 0xF)

    def test_return_registers_keep_bits_26_to_1(self):
        c = core_with(enc("mov.sr_r", r=1, s=3), r1=0xFFFFFFFF)
        c.run(1)
        self.assertEqual(c.get_reg("rets"), 0x07FFFFFE)
        c = core_with(enc("call.s", n=1) + enc("nop") + enc("nop"))
        c.run(1)
        self.assertEqual(c.get_reg("rets"), BASE + 2)


class HandForms(unittest.TestCase):
    """Forms the p-code leaves opaque, supplied by the framework (gen_c.HAND)."""

    def test_cache_and_barrier_forms_change_nothing(self):
        for form in ("pfetch", "flush", "iflush", "flushinv"):
            c, f = flags_after(enc(form, x=1), psr=0xA, r1=0x1234)
            self.assertEqual((c.status, c.pc, c.r[1], f), (emu.OK, BASE + 2, 0x1234, 0xA), form)
        for form in ("ssync", "btbclr"):
            c, f = flags_after(enc(form), psr=0x5)
            self.assertEqual((c.status, c.pc, f), (emu.OK, BASE + 2, 0x5), form)

    def test_cli_r_returns_old_icfg_and_clears_bit_9(self):
        c = core_with(enc("cli.r", x=0))
        c.set_reg("icfg", 0x34560700)
        c.run(1)
        self.assertEqual((c.r[0], c.get_reg("icfg")), (0x34560700, 0x34560500))

    def test_sti_r_copies_bit_9_only(self):
        for src, want in ((0, 0x34560500), (0x200, 0x34560700), (0xFFFFFDFF, 0x34560500)):
            c = core_with(enc("sti.r", x=0), r0=src)
            c.set_reg("icfg", 0x34560700)
            c.run(1)
            self.assertEqual(c.get_reg("icfg"), want, hex(src))

    def test_testset_sets_the_byte_and_loads_flags(self):
        for old, want in ((0x00, 0), (0xFF, 0xF), (0x74, Z)):
            c = core_with(enc("testset.b", x=1), r1=0x2000)
            c.poke(0x2000, bytes([old]))
            c.set_reg("psr", 0xF if old == 0 else 0)
            c.run(1)
            self.assertEqual((c.peek(0x2000, 1)[0], c.get_reg("psr") & 0xF), (0xFF, want), hex(old))

    def test_swi_sets_a_pending_bit(self):
        c = core_with(enc("swi", n=5) + enc("swi", n=0))
        c.run(2)
        self.assertEqual((c.status, c.get_reg("swi_pending")), (emu.OK, 0x21))

    def test_idle_stops_the_run_after_the_instruction(self):
        c = core_with(enc("idle") + enc("li.u8", r=1, n=1))
        self.assertEqual(c.run(10), 1)
        self.assertEqual((c.status, c.pc), (emu.IDLE, BASE + 2))
        c.run(1)
        self.assertEqual(c.r[1], 1)

    def test_shl3_saturates(self):
        # (rs, n field (0 means 32), rd, flags): N Z from rd, C the last bit shifted out, V kept
        for x, n, want, f in ((1, 4, 16, 0), (0x40000000, 1, 0x7FFFFFFF, 0), (0xC0000000, 2, 0x80000000, N | C),
                              (0x7FFFFFFF, 0, 0x7FFFFFFF, C), (0xFFFFFFFF, 31, 0x80000000, N | C)):
            c, got = flags_after(enc("shl3.rri", d=0, s=1, n=n), r1=x)
            self.assertEqual((c.r[0], got), (want, f), (hex(x), n))
        c, f = flags_after(enc("shl3.rr", d=0, s=1), psr=C, r0=5, r1=0x100)     # count = low 8 bits: 0
        self.assertEqual((c.r[0], f), (5, C))


class Control(unittest.TestCase):
    def test_breakpoint_stops_before_and_resumes(self):
        code = enc("li.u8", r=1, n=1) + enc("li.u8", r=2, n=2) + enc("li.u8", r=3, n=3)
        c = core_with(code)
        c.add_breakpoint(BASE + 2)
        self.assertEqual(c.breakpoints, {BASE + 2})
        self.assertEqual(c.run(10), 1)
        self.assertEqual((c.status, c.pc, c.r[2]), (emu.BREAK, BASE + 2, 0))
        self.assertEqual(c.run(2), 2)                          # the run starting on the breakpoint goes on
        self.assertEqual(c.r[3], 3)
        self.assertTrue(c.del_breakpoint(BASE + 2))
        self.assertFalse(c.del_breakpoint(BASE + 2))
        self.assertFalse(c.breakpoints)

    def test_snapshot_restores_registers_memory_and_decode(self):
        new = struct.unpack("<H", enc("li.u8", r=3, n=2))[0]
        st = next(i for i, e in TABLE.items() if e["syntax"] == "h[{b}+{n}] = {d}" and i.startswith("st.h"))
        c = core_with(enc("li.u8", r=3, n=1) + enc(st, d=4, b=5, n=0), r4=new, r5=BASE)
        snap = c.save()
        c.run(2)                                               # overwrites the li with li r3 = 2
        c.load(snap)
        self.assertEqual((c.pc, c.r[3], c.steps), (BASE, 0, 0))
        c.run(1)
        self.assertEqual(c.r[3], 1)                            # the old code runs again, not the cached new decode


def ldst_ids():
    """The word load and store forms `d = [b+n]` and `[b+n] = d` (n in words)."""
    ld = next(i for i, e in TABLE.items() if e["syntax"] == "{d} = [{b}+{n}]" and i.startswith("ld.w"))
    st = next(i for i, e in TABLE.items() if e["syntax"] == "[{b}+{n}] = {d}" and i.startswith("st.w"))
    return ld, st


SPIN = enc("goto.s", n=0x7FF)        # goto itself: one step per turn, for letting time pass

HANDLER, VEC = 0x2000, 0x3000         # interrupt tests: handler code and the vector table


def irq_core(code, handler, icfg=0x300, **regs):
    """A core with interrupts on: vectors at VEC, swi n is irq 60 + n, sp 0x8000, ssp 0x9000."""
    c = core_with(code, **regs)
    c.poke(HANDLER, handler)
    c.irq_setup(VEC, 60)
    c.set_reg("icfg", icfg)
    c.set_reg("ssp", 0x9000)
    return c


def vector(c, idx, addr=HANDLER):
    c.poke(VEC + 4 * idx, struct.pack("<I", addr))


class Interrupts(unittest.TestCase):
    def test_entry_switches_to_ssp_marks_the_level_and_rti_returns(self):
        c = irq_core(SPIN, enc("li.u8", r=1, n=7) + enc("rti"))
        vector(c, 5)
        c.irq_config(5, True, 3)
        c.irq_line(5, 1)
        self.assertEqual(c.run(1), 1)                        # entry takes no step; the handler's li does
        self.assertEqual((c.pc, c.r[1], c.get_reg("reti"), c.get_reg("irq_entries")), (HANDLER + 2, 7, BASE, 1))
        self.assertEqual((c.get_reg("icfg"), c.get_reg("sp"), c.get_reg("usp")), (0x208, 0x9000, 0x8000))
        c.irq_line(5, 0)
        c.run(1)                                             # rti
        self.assertEqual((c.pc, c.get_reg("icfg"), c.get_reg("sp")), (BASE, 0x300, 0x8000))

    def test_both_gates_and_ipmask_hold_a_source_pending(self):
        for icfg, ipmask in ((0x200, 0), (0x100, 0), (0x300, 4)):
            c = irq_core(SPIN, enc("rti"), icfg=icfg)
            vector(c, 5)
            c.irq_config(5, True, 3)
            c.set_reg("ipmask", ipmask)
            c.irq_line(5, 1)
            c.run(3)
            self.assertEqual(c.get_reg("irq_entries"), 0, (hex(icfg), ipmask))
            c.set_reg("icfg", 0x300)
            c.set_reg("ipmask", 3)                           # a priority equal to the mask is not held
            c.run(1)
            self.assertEqual((c.get_reg("irq_entries"), c.get_reg("reti")), (1, BASE), (hex(icfg), ipmask))

    def test_disabled_source_is_not_delivered(self):
        c = irq_core(SPIN, enc("rti"))
        vector(c, 5)
        c.irq_config(5, False, 3)
        c.irq_line(5, 1)
        c.run(3)
        self.assertEqual(c.get_reg("irq_entries"), 0)

    def test_only_a_higher_priority_nests_and_keeps_the_stack(self):
        c = irq_core(SPIN, SPIN, icfg=0x308)                 # already in a priority-3 handler, gates reopened
        c.poke(0x2800, SPIN)
        vector(c, 4)
        vector(c, 6, 0x2800)
        c.set_reg("sp", 0x8F00)
        c.irq_config(4, True, 3)
        c.irq_config(6, True, 5)
        c.irq_line(4, 1)
        c.run(2)
        self.assertEqual(c.get_reg("irq_entries"), 0)        # equal priority waits
        c.irq_line(6, 1)
        c.run(1)
        self.assertEqual((c.pc, c.get_reg("icfg"), c.get_reg("sp")), (0x2800, 0x228, 0x8F00))

    def test_highest_priority_wins(self):
        c = irq_core(SPIN, SPIN)
        c.poke(0x2800, SPIN)
        vector(c, 2)
        vector(c, 9, 0x2800)
        c.irq_config(2, True, 1)
        c.irq_config(9, True, 4)
        c.irq_line(2, 1)
        c.irq_line(9, 1)
        c.run(1)
        self.assertEqual(c.pc, 0x2800)

    def test_swi_is_delivered_as_irq_60_plus_n(self):
        c = irq_core(enc("swi", n=1) + SPIN, SPIN)
        vector(c, 61)
        c.irq_config(61, True, 0)
        c.run(2)                                             # swi, then the entry and one handler step
        self.assertEqual((c.pc, c.get_reg("reti"), c.get_reg("swi_pending")), (HANDLER, BASE + 2, 2))

    def test_idle_with_a_held_source_stops_the_run_and_a_later_run_delivers(self):
        c = irq_core(enc("idle") + SPIN, SPIN, icfg=0x200)
        vector(c, 5)
        c.irq_config(5, True, 3)
        c.irq_line(5, 1)
        self.assertEqual((c.run(5), c.status), (1, emu.IDLE))
        c.set_reg("icfg", 0x300)
        c.run(1)
        self.assertEqual((c.pc, c.get_reg("reti")), (HANDLER, BASE + 2))

    def test_rti_with_no_level_only_sets_bit_8(self):
        c = irq_core(enc("rti"), b"", icfg=0x200)            # the scheduler's first task start
        c.set_reg("reti", 0x1800)
        c.set_reg("usp", 0x1234)
        c.run(1)
        self.assertEqual((c.pc, c.get_reg("icfg"), c.get_reg("sp")), (0x1800, 0x300, 0x8000))

    def test_breakpoint_on_a_handler_stops_an_entry_at_the_runs_start(self):
        c = irq_core(SPIN, SPIN)
        vector(c, 5)
        c.irq_config(5, True, 3)
        c.irq_line(5, 1)
        c.add_breakpoint(HANDLER)
        self.assertEqual((c.run(5), c.status, c.pc), (0, emu.BREAK, HANDLER))
        self.assertEqual(c.run(1), 1)                        # resumes from it

    def test_interrupts_off_by_default(self):
        c = core_with(SPIN)
        c.poke(VEC + 4 * 5, struct.pack("<I", HANDLER))
        c.irq_config(5, True, 3)
        c.irq_line(5, 1)
        c.set_reg("icfg", 0x300)
        c.run(3)
        self.assertEqual((c.pc, c.get_reg("irq_entries")), (BASE, 0))


class CoreExtras(unittest.TestCase):
    def test_code_alias_runs_low_ram_at_its_instruction_bus_address(self):
        c = core_with(enc("li.u8", r=1, n=1) + SPIN)
        c.alias(0x400000, 0)
        c.code_alias(0, 0x10000, 0x400000)
        c.run(2)
        self.assertEqual((c.r[1], c.pc), (1, 0x400000 + BASE + 2))

    def test_mmu_window_maps_pages_through_the_tlb(self):
        ld, st = ldst_ids()
        c = core_with(enc(st, d=2, b=1, n=1) + enc(ld, d=3, b=1, n=1), r1=0x800000, r2=0xCAFE)
        c.poke(0x4000, struct.pack("<H", 0x2000 | 0x50))     # page 0 -> RAM 0x2800
        c.mmu(0x800000, 0x1000, 0x4000, 7, 0x2000, 0x1FFF)
        c.run(2)
        self.assertEqual((c.peek(0x2804, 4), c.r[3]), (struct.pack("<I", 0xCAFE), 0xCAFE))
        c = core_with(enc(ld, d=3, b=1, n=1), r1=0x800080)  # page 1's entry is not valid: no callback, a fault
        c.mmu(0x800000, 0x1000, 0x4000, 7, 0x2000, 0x1FFF)
        c.run(1)
        self.assertEqual(c.status, emu.FAULT)
        self.assertIn("00800084", c.error)

    def test_limit_ends_a_run_early(self):
        c = core_with(SPIN)
        c.set_limit(3)
        self.assertEqual((c.run(100), c.status), (3, emu.OK))
        c.set_limit(0)
        self.assertEqual(c.run(5), 5)

    def test_stm_ldm_pre1_and_trigger(self):
        c = core_with(enc("stm.pre1", r=1, n=0b1100) + enc("ldm.pre1", r=1, n=0b110000) + enc("trigger"),
                      r1=0x3010, r2=0x22, r3=0x33)
        self.assertEqual(c.run(3), 3)
        self.assertEqual(c.peek(0x3008, 8), struct.pack("<II", 0x22, 0x33))
        self.assertEqual((c.r[1], c.r[4], c.r[5], c.status), (0x3010, 0x22, 0x33, emu.OK))


class Boundaries(unittest.TestCase):
    def test_fetch_moves_between_regions_and_respects_edges(self):
        c = emu.Core()
        c.map(0, 4)
        c.poke(0, enc("li.u8", r=1, n=1) * 2)
        self.assertEqual(c.run(2), 2)
        self.assertEqual((c.step(), c.status, c.pc), (0, emu.FAULT, 4))
        c.map(4, 4)
        c.poke(4, enc("li.u8", r=1, n=2) * 2)
        for pc, value in ((4, 2), (0, 1), (6, 2), (2, 1)):
            c.pc = pc
            self.assertEqual((c.step(), c.r[1]), (1, value))
        c.pc = 1
        self.assertEqual((c.step(), c.status), (0, emu.FAULT))
        self.assertIn("odd address", c.error)
        # Contiguous mappings are still distinct instruction fetch domains.
        long_op = enc("li.u32", r=1, n=0xABC000)
        c.poke(2, long_op[:2])
        c.poke(4, long_op[2:])
        self.assertEqual(c.decode(2), (None, 0))
        c.map(0xfffffffe, 2)
        c.poke(0xfffffffe, enc("li.u8", r=1, n=3))
        c.pc = 0xfffffffe
        done, rows = c.run(2, trace=True)
        self.assertEqual((done, [r[0] for r in rows], c.r[1]), (2, [0xfffffffe, 0], 1))

    def test_fetch_observes_alias_writes_and_restored_operands(self):
        c = emu.Core()
        c.map(0, 8)
        c.alias(BASE, 0)
        c.poke(0, enc("li.u32", r=1, n=0x12345678))
        c.pc = BASE
        before = c.snapshot()
        self.assertEqual((c.step(), c.r[1]), (1, 0x12345678))
        c.poke(4, enc("li.u32", r=1, n=0x98765678)[4:])
        c.pc = BASE
        self.assertEqual((c.step(), c.r[1]), (1, 0x98765678))
        c.restore(before)
        self.assertEqual((c.step(), c.r[1]), (1, 0x12345678))


    def test_maps_and_bounds(self):
        c = emu.Core()
        c.map(4, 8)
        for base, size in ((2, 4), (4, 8), (6, 2), (0, 14), (-2, 2), (2**32-2, 4), (0, 2**32)):
            with self.assertRaises(ValueError):
                c.map(base, size)
        with self.assertRaises(ValueError):
            c.alias(8, 4)
        with self.assertRaises(ValueError):
            c.peek(2**32+4, 2)
        with self.assertRaises(ValueError):
            c.poke(11, bytes(2))
        with self.assertRaises(ValueError):
            c.run(-1)
        c.map(12, 4)
        c.map(2**32-2, 2)

    def test_read_only_and_unmapped(self):
        _, st = ldst_ids()
        c = core_with(enc(st, d=2, b=1, n=0), r1=0x10000)
        c.map(0x10000, 4, writable=False)
        self.assertEqual((c.step(), c.status, c.pc), (0, emu.FAULT, BASE))
        self.assertIn("read-only", c.error)
        c.pc = 0x20000
        self.assertEqual((c.step(), c.status), (0, emu.FAULT))
        self.assertIn("00020000", c.error)
        error = c.error
        self.assertEqual(c.decode(0x30000), (None, 0))
        self.assertEqual(c.error, error)

    def test_restore_checks_before_mutation(self):
        def machine(base=0, image=b"ab", writable=True):
            c = emu.Core()
            c.map(base, 16, writable)
            c.map(128, 2, False)
            c.poke(128, image)
            return c

        c = machine()
        state = c.snapshot()
        self.assertEqual(len(state), c.state_size())
        options = machine()
        options.native_tick(256)
        for other, data in ((machine(32), state), (machine(image=b"xy"), state), (options, state),
                            (machine(writable=False), state), (c, state[:-1]), (c, state[:-1]+b"x")):
            other.set_reg("r0", 7)
            before = other.snapshot()
            with self.assertRaises(ValueError):
                other.restore(data)
            self.assertEqual(other.snapshot(), before)
        c.poke(128, b"zz")
        with self.assertRaises(ValueError):
            c.restore(state)

    def test_replay(self):
        c = core_with(bytes.fromhex("41 25 42 27 90 1c"))
        state = c.snapshot()
        for _ in range(2):
            c.restore(state)
            self.assertEqual(c.decode(BASE + 4), ("add.rrr", 2))
            self.assertEqual((c.step(), c.pc, c.r[1]), (1, BASE + 2, 5))
            self.assertEqual((c.run(2), c.pc, c.r[0], c.steps), (2, BASE + 6, 12, 3))
            c.poke(BASE, bytes(6))
            self.assertEqual(c.decode(BASE), ("nop", 2))


class Configuration(unittest.TestCase):
    def test_reject_before_mutation(self):
        c = core_with(SPIN)
        c.set_reg("r0", 42)
        c.set_limit(2)
        c.mmu(0x1000, 16, 0x2000, 4, 1, 2)
        c.irq_setup(0x400, 60)
        c.native_ipmask(0x80000)
        before = c.snapshot()
        for bad in (-1, 2**32):
            for fn, args in (
                    (c.get_reg, (bad,)), (c.set_reg, (bad, 17)), (c.code_alias, (bad, 2, 0)),
                    (c.irq_setup, (bad, 60)), (c.irq_setup, (0, bad)), (c.irq_line, (bad, True)),
                    (c.irq_config, (bad, True, 1)), (c.irq_config, (1, True, bad)),
                    (c.native_ipmask, (bad,)), (c.native_tick, (bad,)), (c.native_p33, (bad,)),
                    (c.native_p33_notify, (bad,)), (c.native_p33_reg, (bad,)),
                    (c.tick_set, (bad, 0, 0, 0)), (c.mmu, (bad, 4, 0, 0, 0, 0))):
                with self.subTest(fn=fn.__name__, args=args):
                    with self.assertRaises(ValueError):
                        fn(*args)
                    self.assertEqual(c.snapshot(), before)
        end = 2**32
        for fn, args in (
                (c.set_reg, (39, 1)), (c.set_limit, (-1,)), (c.set_limit, (2**64,)),
                (c.set_skipped, (2**64,)), (c.ipmask_plain_set, (1 << 56,)),
                (c.tick_set, (0, 0, 0, 2**64)), (c.native_tick, (end - 11,)),
                (c.native_p33, (end - 255,)), (c.native_p33_notify, (1024,)),
                (c.native_ipmask, (0, end)), (c.irq_setup, (end - 255, 0)),
                (c.irq_setup, (0, 61)), (c.irq_line, (64, 1)), (c.irq_config, (1, 1, 8)),
                (c.code_alias, (end - 2, 4, 0)), (c.code_alias, (0, 4, end - 2)),
                (c.mmu, (end - 1, 2, 0, 1, 1, 0)), (c.mmu, (0, 2, end - 1, 1, 1, 0)),
                (c.mmu, (0, 2, 1, 32, 1, 0)), (c.mmu, (0, 2, 1, 0, 65536, 0)),
                (c.mmu, (0, 2, 1, 0, 1, 65536)), (c.mmu, (0, 2, 1, 1, 1, 0, end - 1))):
            with self.subTest(fn=fn.__name__, args=args):
                with self.assertRaises(ValueError):
                    fn(*args)
                self.assertEqual(c.snapshot(), before)
        self.assertEqual(c.native_ipmask_addr, 0x80000)
        self.assertEqual(c.run(4), 2)
        c.set_limit(0)
        self.assertEqual(c.run(4), 4)

    def test_endpoints_and_disable(self):
        c = emu.Core()
        end = 2**32
        c.set_reg(0, -1)
        self.assertEqual(c.get_reg(0), end - 1)
        c.set_reg("r0", end + 1)
        self.assertEqual(c.r[0], 1)
        c.set_limit(2**64 - 1)
        c.code_alias(end - 2, 2, end - 2)
        c.code_alias(0, 0, 0)
        c.irq_setup(end - 256, 60)
        c.irq_config(63, True, 7)
        c.irq_line(63, 1)
        c.irq_setup(0, 0, False)
        c.native_tick(end - 12)
        c.native_p33(end - 256)
        c.native_p33_notify(1023)
        c.mmu(end - 2, 2, end - 2, 1, 1, 0, end - 2)
        c.mmu(0, 0, 0, 0, 0, 0)

    def test_invalid_direct_c_mmu_preserves_state(self):
        c = emu.Core()
        c.mmu(0x4000, 64, 0x1000, 6, 1, 2)
        before = c.snapshot()
        for shift in (-1, 32, 256):
            c.L.emu_mmu(c.c, 0, 2, 1, shift, 1, 0, 0)
            self.assertEqual(c.snapshot(), before)


class CallbackErrors(unittest.TestCase):
    def test_invalid_result_faults_and_next_run_recovers(self):
        ld, _ = ldst_ids()
        c = core_with(enc(ld, d=2, b=1, n=0), r1=0x10000)
        for invalid in (object(), None, [], 1.25):
            c.set_mmio(lambda *_: invalid)
            self.assertEqual((c.step(), c.pc, c.status), (0, BASE, emu.FAULT))
            self.assertIsInstance(c.mmio_error, TypeError)
        c.set_mmio(lambda *_: 123)
        self.assertEqual((c.step(), c.r[2], c.status), (1, 123, emu.OK))
        self.assertIsNone(c.mmio_error)

    def test_raw_trace_reset_and_restore_clear_diagnostics(self):
        ld, _ = ldst_ids()
        c = core_with(enc(ld, d=2, b=1, n=0), r1=0x10000)
        c.set_mmio(lambda *_: 1 // 0)
        saved = c.snapshot()
        for recover in (lambda: c.run_raw_trace(0), lambda: c.restore(saved), c.reset):
            self.assertEqual(c.run_raw_trace(1)[0], 0)
            self.assertIsInstance(c.mmio_error, ZeroDivisionError)
            recover()
            self.assertIsNone(c.mmio_error)


def counted_loop(reg=3):
    return enc("nop") + enc("add.ri.neg7", r=reg, n=127) + enc("bnez", r=reg, n=253)


class CountedLoops(unittest.TestCase):
    def pair(self, count, reg=3, prefix=b""):
        code = prefix + counted_loop(reg) + SPIN
        pair = [core_with(code, psr=0xfeed000f) for _ in range(2)]
        for cpu in pair:
            cpu.set_reg(reg, count)
        pair[1].add_counted_loop(BASE + len(prefix))
        return pair

    def compare(self, pair, budget, trace=False):
        slow, fast = pair
        self.assertEqual(slow.run(budget, trace), fast.run(budget, trace))
        self.assertEqual((slow.status, slow.error), (fast.status, fast.error))
        # The digest binds the registration. Compare the whole C payload, including hidden state.
        self.assertTrue(slow.save()[32:] == fast.save()[32:])
        self.assertEqual(slow.accelerated_steps, 0)

    def test_all_low_registers_wrap_flags_and_partial_budgets(self):
        for reg in range(8):
            for count in (0, 1, 2, 3, 5011, 0x80000002, 0xffffffff):
                with self.subTest(reg=reg, count=count):
                    pair = self.pair(count, reg)
                    for budget in (0, 6, 1, 2, 8, 13, 3073, 13000):
                        self.compare(pair, budget)
                    if count == 5011:
                        self.assertGreater(pair[1].accelerated_steps, 14000)
                        self.assertEqual(pair[1].pc, BASE + 6)

    def test_absolute_limits_resume_and_register_changes(self):
        pair = self.pair(50000)
        for limit in (1, 2, 17, 18, 19, 20, 5001, 5002):
            for c in pair:
                c.set_limit(limit)
            self.compare(pair, 10000)
            self.assertEqual(pair[1].steps, limit)
        for c in pair:
            c.set_limit(0)
            c.set_reg(3, 7)
        self.compare(pair, 100)
        self.assertEqual(pair[1].r[3], 0)

    def test_trace_stop_and_breakpoints(self):
        pair = self.pair(100)
        self.compare(pair, 30, trace=True)
        for c in pair:
            c.request_stop()
        self.compare(pair, 50)
        self.assertEqual(pair[1].status, emu.STOPPED)
        self.assertEqual(pair[1].accelerated_steps, 0)
        for offset in (0, 2, 4, 6):
            pair = self.pair(100)
            for c in pair:
                c.add_breakpoint(BASE + offset)
            self.compare(pair, 400)
            self.assertEqual(pair[1].status, emu.BREAK)
            self.assertEqual(pair[1].accelerated_steps > 0, offset == 6)
            self.compare(pair, 20)

    def test_irq_mask_delivery_and_return(self):
        pair = [irq_core(counted_loop() + SPIN, enc("rti"), r3=100) for _ in range(2)]
        pair[1].add_counted_loop(BASE)
        for c in pair:
            vector(c, 2)
            c.irq_config(2, True, 3)
            c.set_reg("ipmask", 4)
            c.irq_line(2, True)
        self.compare(pair, 30)
        self.assertEqual(pair[1].accelerated_steps, 0)
        for c in pair:
            c.set_reg("ipmask", 0)
        self.compare(pair, 1)
        self.assertEqual(pair[1].get_reg("irq_entries"), 1)
        for c in pair:
            c.irq_line(2, False)
        self.compare(pair, 30)
        self.assertGreater(pair[1].accelerated_steps, 0)

    def test_repeat_block_and_code_redirect(self):
        for prefix in (enc("rep.i", b=0, n=5), enc("if.eq.rr", r=1, s=3, t=2, e=0)):
            pair = self.pair(30, prefix=prefix)
            self.compare(pair, 7)
            self.assertEqual(pair[1].accelerated_steps, 0)
        pair = self.pair(30)
        for c in pair:
            c.code_alias(BASE + 2, 2, BASE + 6)
        self.compare(pair, 20)
        self.assertEqual(pair[1].accelerated_steps, 0)

    def test_capacity_address_zero_and_configuration(self):
        c = emu.Core()
        c.map(0, 60)
        c.poke(0, counted_loop() * 9)
        c.map(0xfffffffa, 6)
        c.poke(0xfffffffa, counted_loop())
        for head in (-1, 1, 2, 56, 60, 0xfffffffa, 0xfffffffc, 2**32):
            with self.assertRaises(ValueError):
                c.add_counted_loop(head)
        self.assertEqual(c.counted_loops, ())
        initial = c.snapshot()
        for i in reversed(range(8)):
            c.add_counted_loop(i * 6)
        c.add_counted_loop(0)
        self.assertEqual(c.counted_loops, tuple(range(0, 48, 6)))
        with self.assertRaises(ValueError):
            c.add_counted_loop(48)
        with self.assertRaises(ValueError):
            c.restore(initial)
        c.set_reg(3, 10)
        self.assertEqual(c.run(30), 30)
        self.assertEqual((c.pc, c.accelerated_steps), (6, 27))
        self.assertTrue(c.del_counted_loop(0))
        self.assertFalse(c.del_counted_loop(0))
        c.add_counted_loop(48)
        c.clear_counted_loops()
        c.restore(initial)
        self.assertEqual(c.counted_loops, ())

    def test_code_changes_reset_alias_and_restore(self):
        pair = self.pair(70)
        for c in pair:
            c.alias(0x10000, 0)
        self.compare(pair, 9)
        before = pair[1].accelerated_steps
        saved = [c.snapshot() for c in pair]
        for c in pair:
            c.poke(0x10000 + BASE + 2, enc("add.ri.neg7", r=3, n=126))
        changed = [c.snapshot() for c in pair]
        self.compare(pair, 30)
        self.assertEqual(pair[1].accelerated_steps, before)
        for c, data in zip(pair, saved):
            c.restore(data)
        self.compare(pair, 30)
        self.assertGreater(pair[1].accelerated_steps, before)
        before = pair[1].accelerated_steps
        for c, data in zip(pair, changed):
            c.restore(data)
        self.compare(pair, 30)
        self.assertEqual(pair[1].accelerated_steps, before)
        for c in pair:
            c.reset()
            c.pc = BASE
            c.set_reg(6, 40)
            c.poke(BASE, counted_loop(6))
        self.compare(pair, 30)
        self.assertEqual(pair[1].r[6], 30)
        self.assertGreater(pair[1].accelerated_steps, before)

    def test_guest_store_changes_branch_register(self):
        pair = self.pair(100)
        self.compare(pair, 9)
        before = pair[1].accelerated_steps
        st = next(i for i, e in TABLE.items() if e["syntax"] == "h[{b}+{n}] = {d}" and i.startswith("st.h"))
        for c in pair:
            c.poke(BASE - 2, enc(st, b=1, d=2, n=0))
            c.set_reg(1, BASE + 4)
            c.set_reg(2, int.from_bytes(enc("bnez", r=0, n=253), "little"))
            c.pc = BASE - 2
        self.compare(pair, 60)
        self.assertEqual(pair[1].accelerated_steps, before)
        self.assertEqual(pair[1].pc, BASE + 6)

    def test_machine_keeps_instruction_boundaries(self):
        from pi32v2_emu import Machine
        m = Machine()
        m.map_rom(0, counted_loop())
        m.core.add_counted_loop(0)
        m.core.set_reg(3, 100)
        result = m.run(300, until=101)
        self.assertEqual((result.reason, result.steps, result.pc), ("time", 101, 4))
        self.assertEqual(m.core.accelerated_steps, 0)

    def test_callback_deadline_restricts_same_run(self):
        ld, _ = ldst_ids()
        pair = self.pair(100, prefix=enc(ld, b=1, d=2, n=0))
        for c in pair:
            c.set_reg(1, 0x10000)

            def read(*args, cpu=c):
                cpu.set_limit(26)
                return 7
            c.set_mmio(read)
        self.compare(pair, 300)
        self.assertEqual((pair[1].steps, pair[1].r[2]), (26, 7))
        self.assertGreater(pair[1].accelerated_steps, 0)
