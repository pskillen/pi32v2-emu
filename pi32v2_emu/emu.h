/* pi32v2 CPU core: public interface (loaded from Python through ctypes, emu.py).
 *
 * The core is a predecoding interpreter. Decode and per-form execute are generated from the pinned instruction
 * table by gen_c.py; this interface and emu.c are the hand-written framework around them.
 */
#ifndef PI32V2_EMU_H
#define PI32V2_EMU_H

#include <stdint.h>

typedef struct emu emu_t;

/* Register ids for emu_get / emu_set. */
enum {
    EMU_R0 = 0,         /* r0..r15: 0..15 */
    EMU_SR0 = 16,       /* special registers 16..31: reti rete retx rets sr4 psr cnum uspn sspn icfgn icfgs icfg usp ssp sp pc */
    EMU_SP = 30,
    EMU_PC = 32,        /* the address of the next instruction to run */
    EMU_MULT_ADDR = 33,
    EMU_REP_COUNT = 34,
    EMU_CRES = 35,
    EMU_SWI_PENDING = 36,   /* bit n set by swi n; delivered as irq swi_base + n when interrupts are on */
    EMU_IPMASK = 37,        /* priority mask: sources with a priority below it are held (emu_irq_setup) */
    EMU_IRQ_ENTRIES = 38,   /* interrupt entries taken since reset (read only) */
    EMU_NREGS = 39
};

/* emu_status: EMU_IDLE after a step that ran idle (pc is past it), EMU_BREAK before a breakpoint's instruction */
enum { EMU_OK = 0, EMU_FAULT = 1, EMU_STOPPED = 2, EMU_IDLE = 3, EMU_BREAK = 4 };

#define EMU_MAX_BREAKPOINTS 32
#define EMU_MAX_COUNTED_LOOPS 8

/* Optional emu_run acceleration for a registered nop, decrement, branch-back trip.
 * Add returns 0 (including duplicates), -1 for invalid code/address or capacity.
 * Delete returns 0 or -1 if absent. These host settings survive reset and load.
 * The diagnostic counts elided instructions since allocation, outside snapshots. */
int emu_add_counted_loop(emu_t *c, uint32_t head);
int emu_del_counted_loop(emu_t *c, uint32_t head);
void emu_clear_counted_loops(emu_t *c);
uint64_t emu_accelerated_steps(emu_t *c);

/* Words per step written by emu_run's trace: pc, r0..r15, sp, rets, psr (the state before the step). */
#define EMU_TRACE_WORDS 20

/* Memory callback for any access outside the flat regions (and writes to read-only ones) that no native device
 * serves. Return 0 when handled (for a read, store the value in *value), non-zero to fault. size is 1, 2, 4 or 8
 * bytes; write is 0 or 1, or 2 for a native device's notification (emu_native_p33_notify). */
typedef int (*emu_mmio_fn)(void *ctx, uint32_t addr, uint32_t size, int write, uint64_t *value);

emu_t *emu_new(void);
void emu_free(emu_t *c);
void emu_reset(emu_t *c);                         /* registers and framework state to zero; memory kept */

int emu_map_data(emu_t *c, uint32_t base, uint32_t size);  /* writable, no instruction fetch, aliases inherit */
int emu_map(emu_t *c, uint32_t base, uint32_t size, int writable);   /* new zeroed flat region; 0 or -1 */
int emu_alias(emu_t *c, uint32_t base, uint32_t target_base);       /* second view of an existing region */
int emu_poke(emu_t *c, uint32_t addr, const uint8_t *data, uint32_t n);   /* host write, any flat region */
int emu_peek(emu_t *c, uint32_t addr, uint8_t *out, uint32_t n);
void emu_set_mmio(emu_t *c, emu_mmio_fn fn, void *ctx);

uint32_t emu_get(emu_t *c, int reg);
void emu_set(emu_t *c, int reg, uint32_t value);

/* Breakpoints: emu_run stops before running the instruction at addr, except at the pc the run started from. */
int emu_add_breakpoint(emu_t *c, uint32_t addr);   /* 0, or -1 when EMU_MAX_BREAKPOINTS are set */
int emu_del_breakpoint(emu_t *c, uint32_t addr);   /* 0, or -1 if not set */

/* Snapshot and restore: CPU state plus the writable regions the core owns (not read-only ones, not the memory
 * callback's state). buf holds emu_state_size bytes; save/load return 0 or -1 on a size mismatch. */
uint64_t emu_state_size(emu_t *c);
int emu_save(emu_t *c, uint8_t *buf, uint64_t n);
int emu_load(emu_t *c, const uint8_t *buf, uint64_t n);

/* Run up to n steps (an instruction, or a parallel pair); returns the steps run. Stops early on a fault, a
 * breakpoint, idle, or after emu_request_stop. trace, if not NULL, receives EMU_TRACE_WORDS words per step. */
uint64_t emu_run(emu_t *c, uint64_t n, uint32_t *trace);
/* Strict breakpoints, waiting for a deliverable IRQ when sleeping. At most one instruction. */
uint64_t emu_machine_step(emu_t *c, int sleeping, uint32_t *trace);
void emu_request_stop(emu_t *c);
/* A run ends with EMU_OK, early, once the step count reaches steps (0: no limit). Settable from the memory
 * callback, so a device whose next event moves earlier during a run can cut it short. Not part of snapshots. */
void emu_set_limit(emu_t *c, uint64_t steps);
int emu_status(emu_t *c);
const char *emu_error(emu_t *c);
uint64_t emu_steps(emu_t *c);

/* Interrupts, off after emu_new (the core then never enters a handler and rti is a plain jump to reti).
 *
 * emu_irq_setup turns delivery on: vectors are 64 words at vector_base, swi n raises irq swi_base + n. A source is
 * deliverable when it is enabled (emu_irq_config), its line is high (emu_irq_line) or its swi bit is set, its
 * priority is not below EMU_IPMASK and above the highest priority being handled, icfg bits 8 and 9 are both set,
 * and the core is not inside a rep body or an if-block. The highest priority wins, the lowest index on a tie.
 *
 * Entry (no step is counted): reti = the address of the next instruction; from task level (icfg bits 7..0 clear)
 * usp = sp and sp = ssp; icfg bit p (the priority) is set and bit 8 cleared; pc = the vector. rti: the highest
 * icfg bit of 7..0 is cleared, sp = usp when that leaves none, and icfg bit 8 is set. An rti with no level set
 * only sets bit 8. These entry and return rules are inferred. */
void emu_irq_setup(emu_t *c, int on, uint32_t vector_base, int swi_base);
void emu_irq_line(emu_t *c, int idx, int level);
void emu_irq_config(emu_t *c, int idx, int enable, int prio);

/* Code alias, none after emu_new: a step that starts at an address in [base, base + size) runs from
 * to + (address - base) instead, so pc-relative branches compute from there. */
void emu_code_alias(emu_t *c, uint32_t base, uint32_t size, uint32_t to);

/* A virtual data window, none after emu_new: an access to [vbase, vbase + vsize) goes through the 16-bit TLB entry
 * at tlb + 2 * ((addr - vbase) >> page_shift); when (entry & valid_bit) it lands on pbase + ((entry & page_mask)
 * << page_shift) + the offset in the page. An invalid entry, an access crossing a page, or a TLB outside the flat
 * regions leaves the access to the memory callback at its virtual address. tlb = 0 turns the window off.
 * Invalid settings leave the previous configuration intact. Shift must be 0..31 and both masks 16-bit.
 * The virtual window, active table and all selectable physical pages must fit the 32-bit address space. */
void emu_mmu(emu_t *c, uint32_t vbase, uint32_t vsize, uint32_t tlb, int page_shift, uint32_t valid_bit,
             uint32_t page_mask, uint32_t pbase);

/* Decode only: the form index at addr (or -1) and its length in bytes. */
int emu_decode(emu_t *c, uint32_t addr, int *len);
int emu_form_count(void);
const char *emu_form_id(int form);
int emu_form_flags(int form);   /* 1 pair, 2 opaque, 4 if-block, 8 rep, 16 p-code writes C, 32 flag rule */
const char *emu_form_opaque_reason(int form);

/* Optional native devices, off after emu_new. State is saved with the CPU. Reset
 * leaves it alone, as it leaves the callback's devices.
 * IPMASK: the word at addr reads and writes EMU_IPMASK.
 * P33: serial link and 1 KiB register file at base (0x100 bytes). A frame that writes a register marked with
 * emu_native_p33_notify calls the memory callback with write = 2, addr = the register, size 1 and *value =
 * old | new << 8 | written << 16; emu_native_p33_reg reads the file (-1 out of range). */
void emu_native_ipmask(emu_t *c, uint32_t addr, int on);
/* Seven IPMASK backing bytes, packed little-endian, including unaligned writes. */
uint64_t emu_ipmask_plain_get(emu_t *c);
void emu_ipmask_plain_set(emu_t *c, uint64_t value);
void emu_native_p33(emu_t *c, uint32_t base, int on);
void emu_native_p33_notify(emu_t *c, int reg, int on);
int emu_native_p33_reg(emu_t *c, int reg);
/* Tick timer: reads of CON, CNT and PRD at con_addr served here after timer
 * catch-up, with time = steps + emu_set_skipped's value; writes still go to the callback, which moves the state in
 * and out with emu_tick_get/set (con, cnt, prd, t0). */
void emu_native_tick(emu_t *c, uint32_t con_addr, int on);
void emu_tick_get(emu_t *c, uint64_t *out);
void emu_tick_set(emu_t *c, const uint64_t *in);
void emu_set_skipped(emu_t *c, uint64_t skipped);

#endif
