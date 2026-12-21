/* pi32v2 CPU core: the hand-written framework around the generated decode and execute (pi32v2_gen.c, written by
 * gen_c.py from the pinned table and included below).
 *
 * Framework pieces: register file, condition flags N Z C V (psr bits 3..0; the generated code calls the flag helpers
 * below where the table gives a form's flag rule), flat memory regions with a callback for everything else, a
 * predecode cache per halfword, rep / rep.i loop-back, if-block predication, parallel pairs (the first half's
 * results wait in locals while the second half runs, then commit), breakpoints, idle stops, snapshots, faults.
 *
 * A step is one instruction, or one parallel pair (the pair's second half runs inside the first, as in Ghidra).
 */
#include "emu.h"

#include <math.h>
#include <setjmp.h>
#include <stddef.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if !defined(__BYTE_ORDER__) || __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "the flat memory fast path assumes a little-endian host"
#endif

#define MAXREG 16

typedef struct {
    uint16_t form;
    uint8_t len;
    uint8_t ok;
    uint16_t w[3];
} cent_t;

typedef struct {
    uint32_t base, size;
    uint8_t *buf;
    cent_t *cache;
    int writable;
    uint8_t owner, data_only;
} region_t;

struct emu {
    uint32_t r[16];
    uint32_t sr[16];            /* sr[14] is sp; sr[15] holds the address of the instruction running */
    uint32_t mult_addr, rep_count;
    uint8_t cres;
    uint32_t pc, npc;
    int br;                     /* the instruction branched (npc is its target) */
    uint32_t rep_start, rep_end;
    int rep_active;
    uint8_t blk_mode, blk_cnt, blk_else;   /* 0 none, 1 then-part, 2 else-part; instructions left; else length */
    uint32_t swi_pending;       /* swi n sets bit n; the host delivers or clears it */
    int idle;                   /* the step ran idle: emu_run stops with EMU_IDLE */
    uint64_t steps;
    /* interrupts (emu_irq_setup; off by default) */
    int irq_on, swi_base;
    uint32_t vec_base, ipmask;
    uint64_t irq_line, irq_en, irq_entries;
    uint8_t irq_prio[64];
    uint32_t calias_base, calias_size, calias_to;   /* emu_code_alias */
    uint32_t mmu_vbase, mmu_vsize, mmu_tlb, mmu_pbase, mmu_pmask;   /* emu_mmu */
    uint16_t mmu_valid;
    uint8_t mmu_shift;
    /* native devices' state (emu_native_*): saved with the CPU state, left alone by emu_reset */
    uint32_t p33_words[64];     /* the P33 block's registers, by word (+0x08 CON, +0x0C DAT) */
    uint8_t p33_regs[1024];     /* the PMU register file behind the link */
    uint8_t p33_frame[3], p33_nframe;
    uint8_t ipmask_plain[7];    /* IPMASK backing bytes, including unaligned writes */
    uint32_t tt_con, tt_cnt, tt_prd;   /* the tick timer, when native */
    uint64_t tt_t0;
    /* everything above is the CPU state emu_save copies; below is set-up and run bookkeeping */
    region_t reg[MAXREG];
    region_t *fetch_region;
    uint32_t ipmask_addr, p33_base;   /* native devices' addresses and switches (emu_native_*) */
    int ipmask_on, p33_on;
    uint32_t tt_base;           /* the tick timer's CON, when tt_on */
    int tt_on;
    uint64_t skipped;           /* the host's idle-skipped time: the tick timer's time is steps + skipped */
    uint8_t p33_notify[128];    /* P33 registers whose writes call the memory callback with write = 2 */
    int nreg;
    emu_mmio_fn mmio;
    void *mmio_ctx;
    jmp_buf jb;
    int status, depth;
    atomic_int stop_req;
    uint32_t loop_heads[EMU_MAX_COUNTED_LOOPS];
    int nloops;
    uint64_t accelerated;
    uint64_t limit;             /* emu_set_limit: a run stops (EMU_OK) once steps reach it; 0 = none */
    uint32_t bp[EMU_MAX_BREAKPOINTS];
    int nbp;
    char err[256];
};

#define CPU_STATE_SIZE offsetof(struct emu, reg)

typedef void (*ex_fn)(emu_t *c, const uint16_t *w, uint32_t pc, uint32_t next);

typedef struct {
    const char *id;
    const char *opaque;
    int nwords, flags;
    uint16_t mask[3], value[3];
    ex_fn ex;
} form_t;

enum { F_PAIR = 1, F_OPAQUE = 2, F_BLOCK = 4, F_REP = 8, F_PCODE_C = 16, F_RULE = 32 };

static void fault(emu_t *c, const char *fmt, ...) __attribute__((noreturn, format(printf, 2, 3)));
static void fault(emu_t *c, const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(c->err, sizeof c->err, fmt, ap);
    va_end(ap);
    c->status = EMU_FAULT;
    longjmp(c->jb, 1);
}

/* ---- memory ---------------------------------------------------------------------------------------------- */

static inline region_t *find(emu_t *c, uint32_t a, uint32_t n) {
    for (int i = 0; i < c->nreg; i++) {
        region_t *r = &c->reg[i];
        uint32_t off = a - r->base;
        if (off < r->size && n <= r->size - off)
            return r;
    }
    return NULL;
}

static void invalidate(region_t *r, uint32_t a, uint32_t n) {
    /* an instruction up to 6 bytes long that starts up to 4 bytes before the write covers it */
    uint32_t off = a - r->base;
    uint32_t lo = off >= 4 ? (off - 4) >> 1 : 0, hi = (off + n + 1) >> 1;
    if (hi > r->size >> 1)
        hi = r->size >> 1;
    for (uint32_t i = lo; i < hi; i++)
        r->cache[i].ok = 0;
}

/* emu_mmu: a virtual window whose 2-byte TLB entries (in a flat region) map pages onto flat memory. Returns the
 * flat address, or the address unchanged when it is outside the window, the entry is not valid, the access crosses
 * a page or the TLB is not in a flat region (the memory callback then sees the virtual address). */
static inline uint32_t mmu_xlate(emu_t *c, uint32_t a, uint32_t n) {
    uint32_t off = a - c->mmu_vbase;
    if (off >= c->mmu_vsize || !c->mmu_tlb)
        return a;
    uint32_t psz = 1u << c->mmu_shift, in = off & (psz - 1);
    if (in + n > psz)
        return a;
    uint32_t ea = c->mmu_tlb + 2 * (off >> c->mmu_shift);
    region_t *t = find(c, ea, 2);
    if (!t)
        return a;
    uint16_t ent;
    memcpy(&ent, t->buf + (ea - t->base), 2);
    if (!(ent & c->mmu_valid))
        return a;
    return c->mmu_pbase + ((uint32_t)(ent & c->mmu_pmask) << c->mmu_shift) + in;
}

/* ---- native devices: served here instead of through the memory callback ------------------------------------
 *
 * Opt-in accesses up to 4 bytes. Wider accesses use the callback. */

/* store a register; a notified one calls the memory callback with write = 2, addr = the register and
 * *value = old | new << 8 | value << 16 (value as the frame computed it). A failing callback or a stop request
 * faults as the callback path would for the write at a. */
static void p33_set(emu_t *c, uint32_t reg, uint32_t value, uint32_t a, uint32_t n) {
    uint8_t old = c->p33_regs[reg], nw = (uint8_t)value;
    c->p33_regs[reg] = nw;
    if (c->p33_notify[reg >> 3] & (1u << (reg & 7))) {
        uint64_t pk = old | (uint64_t)nw << 8 | (uint64_t)(value & 0xFFFF) << 16;
        if (!c->mmio || c->mmio(c->mmio_ctx, reg, 1, 2, &pk))
            fault(c, "write of %u bytes at %08x: unmapped", n, a);
        if (c->stop_req)
            fault(c, "stop requested by the memory callback (write %08x)", a);
    }
}

/* one byte of a frame (op | address bits 9..8, address bits 7..0, data); DAT then reads the register
 * (a read frame) or the byte sent. */
static void p33_byte(emu_t *c, uint32_t b, uint32_t a, uint32_t n) {
    uint8_t *f = c->p33_frame;
    f[c->p33_nframe++] = (uint8_t)b;
    if (c->p33_nframe >= 2) {
        uint32_t op = f[0] & 0xE0u, reg = ((f[0] & 3u) << 8) | f[1];
        if (op == 0x80) {
            c->p33_words[3] = c->p33_regs[reg];
            return;
        }
        if (c->p33_nframe == 3) {
            uint32_t v = f[2];
            if (op == 0x00)
                p33_set(c, reg, v, a, n);
            else if (op == 0x20)
                p33_set(c, reg, c->p33_regs[reg] | v, a, n);
            else if (op == 0x40)
                p33_set(c, reg, c->p33_regs[reg] & v, a, n);
        }
    }
    c->p33_words[3] = b & 0xFFu;
}

/* CON bit 0 selects (setting it starts a frame), a write with bits 4 and 0 while already selected
 * sends DAT; every other offset is stored. */
static void p33_write(emu_t *c, uint32_t off, uint32_t value, uint32_t a, uint32_t n) {
    if (off == 8) {
        uint32_t was = c->p33_words[2] & 1u;
        if ((value & 1u) && !was)
            c->p33_nframe = 0;
        int send = (value & 0x10u) && (value & 1u) && was && c->p33_nframe < 3;
        c->p33_words[2] = value;
        if (send)
            p33_byte(c, c->p33_words[3] & 0xFFu, a, n);
        return;
    }
    c->p33_words[off >> 2] = value;
}

/* bring the tick timer's count up to now (steps + the host's skipped time); passing PRD sets
 * pending (CON bit 7) and the count restarts. */
static void tt_sync(emu_t *c) {
    uint64_t now = c->steps + c->skipped;
    if (!(c->tt_con & 1u)) {
        c->tt_t0 = now;
        return;
    }
    uint64_t period = (uint64_t)c->tt_prd + 1, total = (uint64_t)c->tt_cnt + now - c->tt_t0;
    c->tt_t0 = now;
    if (total > c->tt_prd) {
        c->tt_con |= 0x80u;
        total = (total - period) % period;
    }
    c->tt_cnt = (uint32_t)total;
}

static inline int native_rd(emu_t *c, uint32_t a, uint32_t n, uint64_t *v) {
    if (n > 4)
        return 0;
    if (c->tt_on && a - c->tt_base < 0xCu) {
        uint32_t off = (a - c->tt_base) & ~3u;          /* CON, CNT, PRD after a sync */
        tt_sync(c);
        *v = off == 0 ? c->tt_con : off == 4 ? c->tt_cnt : c->tt_prd;
        return 1;
    }
    if (c->ipmask_on && (a & ~3u) == c->ipmask_addr) {
        *v = c->ipmask;
        return 1;
    }
    if (c->p33_on && a - c->p33_base <= 0x100u - n) {
        uint32_t off = (a - c->p33_base) & ~3u, w = c->p33_words[off >> 2];
        *v = off == 8 ? (w & ~2u) : w;                   /* CON bit 1 (busy) reads 0 */
        return 1;
    }
    return 0;
}

static inline int native_wr(emu_t *c, uint32_t a, uint32_t n, uint64_t v) {
    if (n > 4)
        return 0;
    if (c->ipmask_on && (a & ~3u) == c->ipmask_addr) {
        c->ipmask = (uint32_t)v;
        for (uint32_t i = 0; i < n; i++)
            c->ipmask_plain[a - c->ipmask_addr + i] = (uint8_t)(v >> (8 * i));
        return 1;
    }
    if (c->p33_on && a - c->p33_base <= 0x100u - n) {
        p33_write(c, (a - c->p33_base) & ~3u, (uint32_t)v, a, n);
        return 1;
    }
    return 0;
}

/* Only flat accesses consume the translated address. On a split or refused
 * transfer, dispatch the original virtual access so the callback can validate
 * every byte before committing a write. */
static uint64_t rdn(emu_t *c, uint32_t a, uint32_t n) {
    uint32_t flat = mmu_xlate(c, a, n);
    region_t *r = find(c, flat, n);
    if (r) {
        uint64_t v = 0;
        memcpy(&v, r->buf + (flat - r->base), n);
        return v;
    }
    uint64_t v = 0;
    if (native_rd(c, a, n, &v))
        return n == 8 ? v : v & ((1ull << (8 * n)) - 1);
    if (!c->mmio || c->mmio(c->mmio_ctx, a, n, 0, &v))
        fault(c, "read of %u bytes at %08x: unmapped", n, a);
    if (c->stop_req)
        fault(c, "stop requested by the memory callback (read %08x)", a);
    return n == 8 ? v : v & ((1ull << (8 * n)) - 1);
}

static void wrn(emu_t *c, uint32_t a, uint32_t n, uint64_t v) {
    uint32_t flat = mmu_xlate(c, a, n);
    region_t *r = find(c, flat, n);
    if (r && r->writable) {
        memcpy(r->buf + (flat - r->base), &v, n);
        invalidate(r, flat, n);
        return;
    }
    if (!r && native_wr(c, a, n, v))
        return;
    if (!c->mmio || c->mmio(c->mmio_ctx, a, n, 1, &v))
        fault(c, "write of %u bytes at %08x: %s", n, a, r ? "read-only" : "unmapped");
    if (c->stop_req)
        fault(c, "stop requested by the memory callback (write %08x)", a);
}

#define rd1(c, a) rdn(c, a, 1)
#define rd2(c, a) rdn(c, a, 2)
#define rd4(c, a) rdn(c, a, 4)
#define rd8(c, a) rdn(c, a, 8)
#define wr1(c, a, v) wrn(c, a, 1, v)
#define wr2(c, a, v) wrn(c, a, 2, v)
#define wr4(c, a, v) wrn(c, a, 4, v)
#define wr8(c, a, v) wrn(c, a, 8, v)

/* ---- value helpers used by the generated code (values are zero-extended in a uint64_t) ------------------- */

static inline uint64_t pair(emu_t *c, uint32_t i) { return ((uint64_t)c->r[i + 1] << 32) | c->r[i]; }
static inline void setpair(emu_t *c, uint32_t i, uint64_t v) {
    c->r[i] = (uint32_t)v;
    c->r[i + 1] = (uint32_t)(v >> 32);
}
static inline uint64_t maskn(uint64_t v, int s) { return s >= 8 ? v : v & ((1ull << (8 * s)) - 1); }
static inline int64_t sxt(uint64_t v, int s) { return s >= 8 ? (int64_t)v : (int64_t)(v << (64 - 8 * s)) >> (64 - 8 * s); }
static inline int64_t sxw(uint32_t raw, int width) { return (int64_t)((uint64_t)raw << (64 - width)) >> (64 - width); }
static inline uint64_t shl(uint64_t x, uint64_t y, int s) { return y >= 64 ? 0 : maskn(x << y, s); }
static inline uint64_t shr(uint64_t x, uint64_t y, int s) { (void)s; return y >= 64 ? 0 : x >> y; }
static inline uint64_t sar(uint64_t x, uint64_t y, int s) { return maskn((uint64_t)(sxt(x, s) >> (y >= 64 ? 63 : y)), s); }

/* a zero divisor gives 0, no trap (table, div.u.rrr: hardware) */
static uint64_t udiv(emu_t *c, uint64_t x, uint64_t y) {
    (void)c;
    return y ? x / y : 0;
}
static uint64_t sdiv(emu_t *c, uint64_t x, uint64_t y, int s) {
    int64_t a = sxt(x, s), b = sxt(y, s);
    (void)c;
    if (!b)
        return 0;
    if (b == -1)
        return maskn((uint64_t)0 - (uint64_t)a, s);
    return maskn((uint64_t)(a / b), s);
}

static inline uint64_t clzn(uint64_t x, int s) {
    if (!x)
        return 8 * s;
    return __builtin_clzll(x) - (64 - 8 * s);
}

static inline double tof(uint64_t x, int s) {
    if (s == 8) {
        double d;
        memcpy(&d, &x, 8);
        return d;
    }
    uint32_t u = (uint32_t)x;
    float f;
    memcpy(&f, &u, 4);
    return f;
}
static inline uint64_t fromf(double d, int s) {
    if (s == 8) {
        uint64_t x;
        memcpy(&x, &d, 8);
        return x;
    }
    float f = (float)d;
    uint32_t u;
    memcpy(&u, &f, 4);
    return u;
}
static inline uint64_t fop_add(uint64_t x, uint64_t y, int s) {
    return s == 8 ? fromf(tof(x, 8) + tof(y, 8), 8) : fromf((float)tof(x, 4) + (float)tof(y, 4), 4);
}
static inline uint64_t fop_sub(uint64_t x, uint64_t y, int s) {
    return s == 8 ? fromf(tof(x, 8) - tof(y, 8), 8) : fromf((float)tof(x, 4) - (float)tof(y, 4), 4);
}
static inline uint64_t fop_mul(uint64_t x, uint64_t y, int s) {
    return s == 8 ? fromf(tof(x, 8) * tof(y, 8), 8) : fromf((float)tof(x, 4) * (float)tof(y, 4), 4);
}
static inline uint64_t fop_div(uint64_t x, uint64_t y, int s) {
    return s == 8 ? fromf(tof(x, 8) / tof(y, 8), 8) : fromf((float)tof(x, 4) / (float)tof(y, 4), 4);
}
static inline uint64_t fcmp_eq(uint64_t x, uint64_t y, int s) { return tof(x, s) == tof(y, s); }
static inline uint64_t fcmp_ne(uint64_t x, uint64_t y, int s) { return tof(x, s) != tof(y, s); }
static inline uint64_t fcmp_lt(uint64_t x, uint64_t y, int s) { return tof(x, s) < tof(y, s); }
static inline uint64_t fcmp_le(uint64_t x, uint64_t y, int s) { return tof(x, s) <= tof(y, s); }
static inline uint64_t fcmp_gt(uint64_t x, uint64_t y, int s) { return tof(x, s) > tof(y, s); }
static inline uint64_t fcmp_ge(uint64_t x, uint64_t y, int s) { return tof(x, s) >= tof(y, s); }
static inline uint64_t fnan(uint64_t x, int s) { return isnan(tof(x, s)); }
static inline uint64_t i2f(int64_t v, int s) { return s == 8 ? fromf((double)v, 8) : fromf((float)v, 4); }
static inline uint64_t f2i(uint64_t x, int s) {
    double d = trunc(tof(x, s));
    if (isnan(d))
        return 0;
    if (d >= 9.2233720368547758e18)
        return (uint64_t)INT64_MAX;
    if (d <= -9.2233720368547758e18)
        return (uint64_t)INT64_MIN;
    return (uint64_t)(int64_t)d;
}

/* modified immediate (12 bits), as gen_sleigh.py's modimm_sub */
static inline uint32_t modimm(uint32_t raw, int invert) {
    static const uint32_t mul[4] = {0x1, 0x00010001, 0x01000100, 0x01010101};
    uint32_t v;
    if ((raw >> 10) == 0) {
        v = (raw & 0xff) * mul[(raw >> 8) & 3];
    } else {
        uint32_t rot = raw >> 7, x = 0x80 | (raw & 0x7f);
        v = (uint32_t)((((uint64_t)x >> rot) | ((uint64_t)x << (32 - rot))) & 0xffffffffu);
    }
    return invert ? ~v : v;
}

/* ---- condition flags (psr bits 3..0: N Z C V) and helpers for the hand-written forms ------------------------- */

#define PSR_N 8u
#define PSR_Z 4u
#define PSR_C 2u
#define PSR_V 1u

static inline uint32_t nzbits(uint32_t r) { return (r >> 31 ? PSR_N : 0) | (r == 0 ? PSR_Z : 0); }

static inline void flags_nz(emu_t *c, uint32_t r) { c->sr[5] = (c->sr[5] & ~(PSR_N | PSR_Z)) | nzbits(r); }

/* r = a + b + cin: C the carry out, V the signed overflow */
static inline void flags_add(emu_t *c, uint32_t a, uint32_t b, uint32_t cin, uint32_t r) {
    uint32_t cy = (uint32_t)(((uint64_t)a + b + cin) >> 32);
    uint32_t v = (~(a ^ b) & (a ^ r)) >> 31;
    c->sr[5] = (c->sr[5] & ~0xfu) | nzbits(r) | (cy ? PSR_C : 0) | (v ? PSR_V : 0);
}

/* r = a - b - (1 - cin), as a + ~b + cin: C is 1 when there was no borrow */
static inline void flags_sub(emu_t *c, uint32_t a, uint32_t b, uint32_t cin, uint32_t r) {
    uint32_t cy = (uint32_t)(((uint64_t)a + (uint32_t)~b + cin) >> 32);
    uint32_t v = ((a ^ b) & (a ^ r)) >> 31;
    c->sr[5] = (c->sr[5] & ~0xfu) | nzbits(r) | (cy ? PSR_C : 0) | (v ? PSR_V : 0);
}

/* 32-bit shifts (kind 0 lsl, 1 lsr, 2 asr, 3 shl3): N Z from the result, C the last bit shifted out, kept for a
 * count of 0; counts above 32 act as 32; V kept */
static inline void flags_shift(emu_t *c, int kind, uint32_t x, uint32_t n, uint32_t r) {
    uint32_t f = (c->sr[5] & ~(PSR_N | PSR_Z)) | nzbits(r);
    if (n) {
        if (n > 32)
            n = 32;
        uint32_t cy = (kind == 0 || kind == 3) ? (uint32_t)(((uint64_t)x >> (32 - n)) & 1u) : (x >> (n - 1)) & 1u;
        f = (f & ~PSR_C) | (cy ? PSR_C : 0);
    }
    c->sr[5] = f;
}

/* 64-bit pair shifts: only C (the last bit shifted out, kept for a count of 0); counts above 64 act as 64 */
static inline void flags_pshift(emu_t *c, int kind, uint64_t x, uint32_t n) {
    if (!n)
        return;
    if (n > 64)
        n = 64;
    uint32_t cy = kind == 0 ? (uint32_t)((n == 64 ? x : x >> (64 - n)) & 1u) : (uint32_t)((x >> (n - 1)) & 1u);
    c->sr[5] = (c->sr[5] & ~PSR_C) | (cy ? PSR_C : 0);
}

/* Register-count shifts as the hardware does them (table notes): the count is the register's low 8 bits (the
 * p-code shifts by the whole register) and counts above the width act as the width. kind 0 lsl, 1 lsr, 2 asr. */
static inline uint32_t shift32(int kind, uint32_t x, uint32_t n) {
    if (n >= 32)
        return kind == 2 ? (uint32_t)((int32_t)x >> 31) : 0;
    return kind == 0 ? x << n : kind == 1 ? x >> n : (uint32_t)((int32_t)x >> n);
}

static inline uint64_t shift64(int kind, uint64_t x, uint32_t n) {
    if (n >= 64)
        return kind == 2 ? (uint64_t)((int64_t)x >> 63) : 0;
    return kind == 0 ? x << n : kind == 1 ? x >> n : (uint64_t)((int64_t)x >> n);
}

/* madd/msub into a pair: only C, the carry out of old + p (msub: 1 when old >= p, no borrow) */
static inline void flags_mac(emu_t *c, uint64_t old, uint64_t p, int sub) {
    uint32_t cy = sub ? old >= p : old + p < old;
    c->sr[5] = (c->sr[5] & ~PSR_C) | (cy ? PSR_C : 0);
}

/* signed saturating shift left (shl3): counts above 32 act as 32, 0 leaves the value */
static inline uint32_t shl3(uint32_t x, uint32_t n) {
    int64_t s = (int32_t)x;
    if (!n || !s)
        return x;
    if (n >= 32)
        return s > 0 ? 0x7fffffffu : 0x80000000u;
    int64_t v = s * ((int64_t)1 << n);
    if (v > INT32_MAX)
        return 0x7fffffffu;
    if (v < INT32_MIN)
        return 0x80000000u;
    return (uint32_t)v;
}

/* a special-register write by number: the return registers keep bits 26..1 (table, mov.sr_r) */
static inline void setsr(emu_t *c, uint32_t i, uint32_t v) { c->sr[i & 15] = i < 4 ? v & 0x07fffffeu : v; }

static int emu_slot(emu_t *c, uint32_t addr);
static void emu_opaque(emu_t *c, int form, uint32_t pc);
static cent_t *decode_slow(emu_t *c, uint32_t pc);

static inline cent_t *decode_at(emu_t *c, uint32_t pc) {
    /* Mappings are disjoint, even-sized and append-only in a fixed array.
     * An aligned hit therefore has at least one whole instruction word.
     * Always check the shared cache entry in case of a write or restore. */
    region_t *r = c->fetch_region;
    if (r && !(pc & 1) && pc - r->base < r->size) {
        cent_t *e = &r->cache[(pc - r->base) >> 1];
        if (e->ok)
            return e;
    }
    return decode_slow(c, pc);
}

#include "pi32v2_gen.c"

/* ---- framework-side forms: opaque in the spec, given semantics here from the table's summaries and hardware
 * notes until the generator's hand-written set (gen_c.py HAND) takes them. Single, unpaired forms only: the
 * generated body is nothing but the emu_opaque call, so the handler is the whole instruction. ---------------- */

/* stm.pre1 `[-r] = {list}`: the lowest-numbered register at base - 4n, the highest at base - 4, base unchanged
 * (a listed base is stored with its own value). */
static void fx_stm_pre1(emu_t *c, const uint16_t *w) {
    uint32_t a = c->r[w[0] & 15];
    for (int i = 15; i >= 0; i--)
        if ((w[1] >> i) & 1) {
            a -= 4;
            wr4(c, a, c->r[i]);
        }
}

/* ldm.pre1 `{list} = [-r]`: the same words loaded; the base is unchanged unless listed (then the loaded word). */
static void fx_ldm_pre1(emu_t *c, const uint16_t *w) {
    uint32_t a = c->r[w[0] & 15], v[16];
    for (int i = 15; i >= 0; i--)
        if ((w[1] >> i) & 1) {
            a -= 4;
            v[i] = (uint32_t)rd4(c, a);
        }
    for (int i = 0; i < 16; i++)
        if ((w[1] >> i) & 1)
            c->r[i] = v[i];
}

/* trigger: modelled as a no-op. */
static void fx_nop(emu_t *c, const uint16_t *w) {
    (void)c;
    (void)w;
}

typedef void (*fx_fn)(emu_t *c, const uint16_t *w);
static const struct { const char *id; fx_fn fn; } FX[] = {
    {"stm.pre1", fx_stm_pre1},
    {"ldm.pre1", fx_ldm_pre1},
    {"trigger", fx_nop},
};
static fx_fn fx_of[NFORMS];

static void emu_opaque(emu_t *c, int form, uint32_t pc) {
    if (fx_of[form]) {
        uint16_t w[3];
        memcpy(w, decode_at(c, pc)->w, sizeof w);
        fx_of[form](c, w);
        return;
    }
    fault(c, "opaque form %s at %08x (%s): no semantics in the table translation", FORMS[form].id, pc,
          FORMS[form].opaque);
}

/* ---- decode ---------------------------------------------------------------------------------------------- */

static int form_rti = -1;

static uint32_t *idx_start;     /* first-word value -> range in idx_list */
static uint16_t *idx_list;

static void build_index(void) {
    if (idx_start)
        return;
    uint32_t *start = calloc(65537, sizeof *start);
    for (int pass = 0; pass < 2; pass++) {
        uint32_t *fill = pass ? calloc(65536, sizeof *fill) : NULL;
        for (int f = 0; f < NFORMS; f++) {
            uint32_t free = (uint16_t)~FORMS[f].mask[0], sub = 0;
            do {
                uint32_t v = FORMS[f].value[0] | sub;
                if (pass == 0)
                    start[v + 1]++;
                else
                    idx_list[start[v] + fill[v]++] = (uint16_t)f;
                sub = (sub - free) & free;
            } while (sub);
        }
        if (pass == 0) {
            for (int v = 0; v < 65536; v++)
                start[v + 1] += start[v];
            idx_list = malloc((start[65536] + 1) * sizeof *idx_list);
        } else {
            free(fill);
        }
    }
    idx_start = start;
    for (int f = 0; f < NFORMS; f++) {
        if (!strcmp(FORMS[f].id, "rti"))
            form_rti = f;
        for (size_t k = 0; k < sizeof FX / sizeof FX[0]; k++)
            if (!strcmp(FORMS[f].id, FX[k].id) && (FORMS[f].flags & F_OPAQUE) && !(FORMS[f].flags & F_PAIR))
                fx_of[f] = FX[k].fn;
    }
}

static int match(const uint16_t *w, int avail) {
    for (uint32_t k = idx_start[w[0]]; k < idx_start[w[0] + 1]; k++) {
        const form_t *f = &FORMS[idx_list[k]];
        if (f->nwords > avail)
            continue;
        if ((w[1] & f->mask[1]) == f->value[1] && (w[2] & f->mask[2]) == f->value[2])
            return idx_list[k];
    }
    return -1;
}

static cent_t *decode_slow(emu_t *c, uint32_t pc) {
    region_t *r = find(c, pc, 2);
    if (!r || r->data_only)
        fault(c, "instruction fetch at %08x: unmapped", pc);
    if (pc & 1)
        fault(c, "instruction fetch at %08x: odd address", pc);
    c->fetch_region = r;
    cent_t *e = &r->cache[(pc - r->base) >> 1];
    if (e->ok)
        return e;
    uint16_t w[3] = {0, 0, 0};
    uint32_t off = pc - r->base;
    int avail = 0;
    for (int k = 0; k < 3 && 2u * k + 2 <= r->size - off; k++, avail++)
        memcpy(&w[k], r->buf + off + 2 * k, 2);
    int f = match(w, avail);
    if (f < 0) {
        fault(c, "no form decodes %04x %04x %04x at %08x", w[0], w[1], w[2], pc);
    }
    e->form = (uint16_t)f;
    e->len = (uint8_t)(2 * FORMS[f].nwords);
    memcpy(e->w, w, sizeof w);
    e->ok = 1;
    return e;
}

/* The second half of a parallel pair: runs inside the first half's execute, after the first half has computed and
 * before it commits. Returns 1 if it branched (the first half's commits are then dropped, as in the p-code). */
static int emu_slot(emu_t *c, uint32_t addr) {
    if (++c->depth > 4)
        fault(c, "parallel pairs chained too deep at %08x", addr);
    cent_t *e = decode_at(c, addr);
    const form_t *f = &FORMS[e->form];
    if (f->flags & (F_BLOCK | F_REP))
        fault(c, "%s at %08x as the second half of a pair: not modelled", f->id, addr);
    uint16_t w[3];
    memcpy(w, e->w, sizeof w);
    c->npc = addr + e->len;
    f->ex(c, w, addr, addr + e->len);
    c->depth--;
    return c->br;
}

/* ---- interrupts (emu.h, emu_irq_setup; the entry and return rules are inferred) ---------------- */

#define ICFG 11
#define USP 12
#define SSP 13
#define SPR 14

static inline uint64_t irq_requests(emu_t *c) {
    return (c->irq_line | ((uint64_t)(c->swi_pending & 0xfu) << (c->swi_base & 63))) & c->irq_en;
}

static inline int active_level(uint32_t icfg) {
    uint32_t lv = icfg & 0xffu;
    return lv ? 31 - __builtin_clz(lv) : -1;
}

/* Enter the best deliverable source, if any; returns 1 when it did. */
static int irq_try(emu_t *c) {
    uint64_t req = irq_requests(c);
    uint32_t icfg = c->sr[ICFG];
    if (!req || (icfg & 0x300u) != 0x300u || c->rep_active || c->blk_mode)
        return 0;
    int cur = active_level(icfg), best = -1, bp = -1;
    for (int i = 0; i < 64; i++) {
        if (!((req >> i) & 1))
            continue;
        int p = c->irq_prio[i];
        if (p < (int)c->ipmask || p <= cur)
            continue;
        if (p > bp) {
            bp = p;
            best = i;
        }
    }
    if (best < 0)
        return 0;
    uint64_t vec = 0;
    region_t *r = find(c, c->vec_base + 4u * (uint32_t)best, 4);
    if (!r)
        fault(c, "irq %d: vector table at %08x is not in a flat region", best, c->vec_base);
    memcpy(&vec, r->buf + (c->vec_base + 4u * (uint32_t)best - r->base), 4);
    if (!vec)
        fault(c, "irq %d delivered with no vector (pc %08x)", best, c->pc);
    c->sr[0] = c->pc & 0x07fffffeu;
    if ((icfg & 0xffu) == 0) {
        c->sr[USP] = c->sr[SPR];
        c->sr[SPR] = c->sr[SSP];
    }
    c->sr[ICFG] = (icfg | (1u << bp)) & ~0x100u;
    c->pc = (uint32_t)vec;
    c->irq_entries++;
    return 1;
}

static void irq_return(emu_t *c) {
    uint32_t icfg = c->sr[ICFG];
    int lv = active_level(icfg);
    if (lv >= 0) {
        icfg &= ~(1u << lv);
        if ((icfg & 0xffu) == 0)
            c->sr[SPR] = c->sr[USP];
    }
    c->sr[ICFG] = icfg | 0x100u;
}

/* ---- run ------------------------------------------------------------------------------------------------- */

static void step(emu_t *c, uint32_t *trace) {
    uint32_t pc = c->pc;
    if (trace) {
        trace[0] = pc;
        memcpy(trace + 1, c->r, sizeof c->r);
        trace[17] = c->sr[14];
        trace[18] = c->sr[3];
        trace[19] = c->sr[5];
    }
    cent_t *e = decode_at(c, pc);
    const form_t *f = &FORMS[e->form];
    uint32_t next = pc + e->len;
    uint16_t w[3];
    memcpy(w, e->w, sizeof w);          /* the cache entry may be invalidated by this instruction's stores */
    c->sr[15] = pc;
    c->br = 0;
    c->npc = next;
    c->depth = 0;
    if (c->blk_mode) {
        int run = c->blk_mode == 1 ? c->cres != 0 : c->cres == 0;
        int n = (f->flags & F_PAIR) ? 2 : 1;
        if (n > c->blk_cnt)
            fault(c, "parallel pair at %08x straddles the end of an if-block part: not modelled", pc);
        c->blk_cnt -= n;
        if (c->blk_cnt == 0) {
            if (c->blk_mode == 1 && c->blk_else) {
                c->blk_mode = 2;
                c->blk_cnt = c->blk_else;
                c->blk_else = 0;
            } else {
                c->blk_mode = 0;
            }
        }
        if (!run) {
            if (f->flags & F_PAIR)
                c->npc = next + decode_at(c, next)->len;
            goto done;
        }
        f->ex(c, w, pc, next);
        if (c->br)
            c->blk_mode = 0;
    } else {
        f->ex(c, w, pc, next);
    }
    if (c->irq_on && e->form == form_rti)
        irq_return(c);
done:
    if (!c->br && c->rep_active && c->npc == c->rep_end) {
        if (--c->rep_count)
            c->npc = c->rep_start;
        else
            c->rep_active = 0;
    }
    c->pc = c->npc;
    c->steps++;
}

static inline int at_breakpoint(emu_t *c) {
    for (int i = 0; i < c->nbp; i++)
        if (c->bp[i] == c->pc)
            return 1;
    return 0;
}

/* The three public 16-bit encodings: nop, add.ri.neg7 (raw 127),
 * bnez (raw 253, relative to the end). The low three bits select r0..r7.
 * Read live bytes, including through a writable alias, on every attempt. */
static int loop_register(emu_t *c, uint32_t head) {
    if ((head & 1) || head > UINT32_MAX - 6)
        return -1;
    uint16_t w[3];
    region_t *region = find(c, head, sizeof w);
    if (!region || region->data_only)
        return -1;
    memcpy(w, region->buf + (head - region->base), sizeof w);
    int r = w[1] & 7;
    return w[0] == 0 && w[1] == (0x3ff8 | r) && w[2] == (0x5df0 | r) ? r : -1;
}

static int loop_index(emu_t *c, uint32_t head) {
    for (int i = 0; i < c->nloops; i++)
        if (c->loop_heads[i] == head)
            return i;
    return -1;
}

int emu_add_counted_loop(emu_t *c, uint32_t head) {
    if (loop_register(c, head) < 0)
        return -1;
    if (loop_index(c, head) >= 0)
        return 0;
    if (c->nloops == EMU_MAX_COUNTED_LOOPS)
        return -1;
    c->loop_heads[c->nloops++] = head;
    return 0;
}

int emu_del_counted_loop(emu_t *c, uint32_t head) {
    int i = loop_index(c, head);
    if (i < 0)
        return -1;
    c->loop_heads[i] = c->loop_heads[--c->nloops];
    return 0;
}

void emu_clear_counted_loops(emu_t *c) { c->nloops = 0; }
uint64_t emu_accelerated_steps(emu_t *c) { return c->accelerated; }

static int run_loop(emu_t *c, uint64_t budget) {
    uint32_t head = c->pc;
    if (loop_index(c, head) < 0 || c->blk_mode || c->rep_active || irq_requests(c) ||
        (c->irq_on && active_level(c->sr[ICFG]) >= 0))
        return 0;
    for (int i = 0; i < c->nbp; i++)
        if (c->bp[i] - head < 6)
            return 0;
    for (unsigned off = 0; off < 6; off += 2)
        if (head + off - c->calias_base < c->calias_size)
            return 0;
    int r = loop_register(c, head);
    if (r < 0)
        return 0;
    if (c->limit && budget > c->limit - c->steps)
        budget = c->limit - c->steps;
    uint64_t trips = budget / 3;
    if (trips > 1024)
        trips = 1024;  /* poll for stop at least every 3072 guest instructions */
    if (c->r[r] && trips > c->r[r])
        trips = c->r[r];  /* zero needs 2^32 decrements */
    if (trips < 2)
        return 0;

    /* No memory or callbacks. Every elided branch is taken. Interpret the
     * last whole trip to reconstruct all flags, PC and branch bookkeeping. */
    c->r[r] -= trips - 1;
    c->steps += 3 * (trips - 1);
    c->accelerated += 3 * (trips - 1);
    for (int i = 0; i < 3; i++)
        step(c, NULL);
    return 1;
}

static uint64_t run(emu_t *c, uint64_t n, uint32_t *trace, int machine, int sleeping) {
    uint64_t start = c->steps;
    c->status = EMU_OK;
    c->err[0] = 0;
    build_index();
    if (setjmp(c->jb))
        return c->steps - start;
    if (c->pc - c->calias_base < c->calias_size)
        c->pc = c->pc - c->calias_base + c->calias_to;
    const uint32_t resume_pc = c->pc;
    while (c->steps - start < n) {
        if (c->limit && c->steps >= c->limit)
            break;                  /* emu_set_limit: ends the run with EMU_OK */
        if (c->stop_req) {
            c->stop_req = 0;
            c->status = EMU_STOPPED;
            snprintf(c->err, sizeof c->err, "stop requested at %08x", c->pc);
            break;
        }
        if (c->irq_on && irq_requests(c) && irq_try(c))
            sleeping = 0;
        if (sleeping) {
            c->status = EMU_IDLE;
            break;
        }
        if (c->pc - c->calias_base < c->calias_size)
            c->pc = c->pc - c->calias_base + c->calias_to;
        /* a breakpoint stops before its instruction, except where the run started (so a run resumes from it); an
         * interrupt entered before the first step does stop at a breakpoint on its handler */
        if (c->nbp && (machine || c->steps != start || c->pc != resume_pc) && at_breakpoint(c)) {
            c->status = EMU_BREAK;
            snprintf(c->err, sizeof c->err, "breakpoint at %08x", c->pc);
            break;
        }
        if (c->nloops && !machine && !trace && run_loop(c, n - (c->steps - start)))
            continue;
        step(c, trace ? trace + EMU_TRACE_WORDS * (c->steps - start) : NULL);
        if (c->idle) {
            c->idle = 0;
            if (!machine && c->irq_on && irq_requests(c) && irq_try(c))
                continue;           /* a deliverable source wakes it at once */
            c->status = EMU_IDLE;
            snprintf(c->err, sizeof c->err, "idle at %08x", c->sr[15]);
            break;
        }
    }
    return c->steps - start;
}

uint64_t emu_run(emu_t *c, uint64_t n, uint32_t *trace) {
    return run(c, n, trace, 0, 0);
}

uint64_t emu_machine_step(emu_t *c, int sleeping, uint32_t *trace) {
    return run(c, 1, trace, 1, sleeping);
}

/* ---- API ------------------------------------------------------------------------------------------------- */

emu_t *emu_new(void) {
    build_index();
    emu_t *c = calloc(1, sizeof(emu_t));
    if (c)
        atomic_init(&c->stop_req, 0);
    return c;
}

void emu_free(emu_t *c) {
    if (!c)
        return;
    for (int i = 0; i < c->nreg; i++)
        if (c->reg[i].owner) {
            free(c->reg[i].buf);
            free(c->reg[i].cache);
        }
    free(c);
}

void emu_reset(emu_t *c) {
    memset(c->r, 0, sizeof c->r);
    memset(c->sr, 0, sizeof c->sr);
    c->mult_addr = c->rep_count = 0;
    c->cres = 0;
    c->pc = c->npc = 0;
    c->rep_active = 0;
    c->blk_mode = c->blk_cnt = c->blk_else = 0;
    c->swi_pending = 0;
    c->ipmask = 0;
    c->irq_line = c->irq_en = c->irq_entries = 0;
    memset(c->irq_prio, 0, sizeof c->irq_prio);
    c->idle = 0;
    c->status = EMU_OK;
    c->err[0] = 0;
    c->steps = 0;
}

static int available(emu_t *c, uint32_t base, uint32_t size) {
    uint64_t end = (uint64_t)base + size;
    if (!size || ((base | size) & 1) || end > (1ull << 32))
        return 0;
    for (int i = 0; i < c->nreg; i++) {
        region_t *r = &c->reg[i];
        if (base < (uint64_t)r->base + r->size && r->base < end)
            return 0;
    }
    return 1;
}

int emu_map(emu_t *c, uint32_t base, uint32_t size, int writable) {
    if (c->nreg >= MAXREG || !available(c, base, size))
        return -1;
    region_t *r = &c->reg[c->nreg];
    r->buf = calloc(size, 1);
    r->cache = calloc(size / 2, sizeof(cent_t));
    if (!r->buf || !r->cache) {
        free(r->buf);
        free(r->cache);
        return -1;
    }
    r->base = base;
    r->size = size;
    r->writable = writable;
    r->owner = 1;
    c->nreg++;
    return 0;
}

int emu_map_data(emu_t *c, uint32_t base, uint32_t size) {
    if (emu_map(c, base, size, 1))
        return -1;
    c->reg[c->nreg - 1].data_only = 1;
    return 0;
}

int emu_alias(emu_t *c, uint32_t base, uint32_t target_base) {
    if (c->nreg >= MAXREG)
        return -1;
    for (int i = 0; i < c->nreg; i++)
        if (c->reg[i].base == target_base && c->reg[i].owner) {
            if (!available(c, base, c->reg[i].size))
                return -1;
            c->reg[c->nreg] = c->reg[i];
            c->reg[c->nreg].base = base;
            c->reg[c->nreg].owner = 0;
            c->nreg++;
            return 0;
        }
    return -1;
}

int emu_poke(emu_t *c, uint32_t addr, const uint8_t *data, uint32_t n) {
    region_t *r = find(c, addr, n);
    if (!r)
        return -1;
    memcpy(r->buf + (addr - r->base), data, n);
    invalidate(r, addr, n);
    return 0;
}

int emu_peek(emu_t *c, uint32_t addr, uint8_t *out, uint32_t n) {
    region_t *r = find(c, addr, n);
    if (!r)
        return -1;
    memcpy(out, r->buf + (addr - r->base), n);
    return 0;
}

void emu_set_mmio(emu_t *c, emu_mmio_fn fn, void *ctx) {
    c->mmio = fn;
    c->mmio_ctx = ctx;
}

uint32_t emu_get(emu_t *c, int reg) {
    if (reg >= 0 && reg < 16)
        return c->r[reg];
    if (reg >= 16 && reg < 32)
        return reg == 31 ? c->pc : c->sr[reg - 16];
    switch (reg) {
    case EMU_PC: return c->pc;
    case EMU_MULT_ADDR: return c->mult_addr;
    case EMU_REP_COUNT: return c->rep_count;
    case EMU_CRES: return c->cres;
    case EMU_SWI_PENDING: return c->swi_pending;
    case EMU_IPMASK: return c->ipmask;
    case EMU_IRQ_ENTRIES: return (uint32_t)c->irq_entries;
    }
    return 0;
}

void emu_set(emu_t *c, int reg, uint32_t v) {
    if (reg >= 0 && reg < 16)
        c->r[reg] = v;
    else if (reg == 31 || reg == EMU_PC)
        c->pc = v;
    else if (reg >= 16 && reg < 32)
        c->sr[reg - 16] = v;
    else if (reg == EMU_MULT_ADDR)
        c->mult_addr = v;
    else if (reg == EMU_REP_COUNT)
        c->rep_count = v;
    else if (reg == EMU_CRES)
        c->cres = (uint8_t)v;
    else if (reg == EMU_SWI_PENDING)
        c->swi_pending = v;
    else if (reg == EMU_IPMASK)
        c->ipmask = v;
}

void emu_irq_setup(emu_t *c, int on, uint32_t vector_base, int swi_base) {
    c->irq_on = on;
    c->vec_base = vector_base;
    c->swi_base = swi_base;
}

void emu_mmu(emu_t *c, uint32_t vbase, uint32_t vsize, uint32_t tlb, int page_shift, uint32_t valid_bit,
             uint32_t page_mask, uint32_t pbase) {
    const uint64_t end = 1ull << 32;
    if (page_shift < 0 || page_shift >= 32 || valid_bit > UINT16_MAX || page_mask > UINT16_MAX ||
        (uint64_t)vbase + vsize > end)
        return;
    if (tlb && vsize) {
        uint64_t pages = ((vsize - 1u) >> page_shift) + 1ull;
        if (tlb + 2 * pages > end || pbase + ((page_mask + 1ull) << page_shift) > end)
            return;
    }
    c->mmu_vbase = vbase;
    c->mmu_vsize = vsize;
    c->mmu_tlb = tlb;
    c->mmu_shift = (uint8_t)page_shift;
    c->mmu_valid = (uint16_t)valid_bit;
    c->mmu_pmask = page_mask;
    c->mmu_pbase = pbase;
}

void emu_code_alias(emu_t *c, uint32_t base, uint32_t size, uint32_t to) {
    c->calias_base = base;
    c->calias_size = size;
    c->calias_to = to;
}

void emu_irq_line(emu_t *c, int idx, int level) {
    if (idx < 0 || idx > 63)
        return;
    if (level)
        c->irq_line |= 1ull << idx;
    else
        c->irq_line &= ~(1ull << idx);
}

void emu_irq_config(emu_t *c, int idx, int enable, int prio) {
    if (idx < 0 || idx > 63)
        return;
    if (enable)
        c->irq_en |= 1ull << idx;
    else
        c->irq_en &= ~(1ull << idx);
    c->irq_prio[idx] = (uint8_t)(prio & 7);
}

int emu_add_breakpoint(emu_t *c, uint32_t addr) {
    for (int i = 0; i < c->nbp; i++)
        if (c->bp[i] == addr)
            return 0;
    if (c->nbp >= EMU_MAX_BREAKPOINTS)
        return -1;
    c->bp[c->nbp++] = addr;
    return 0;
}

int emu_del_breakpoint(emu_t *c, uint32_t addr) {
    for (int i = 0; i < c->nbp; i++)
        if (c->bp[i] == addr) {
            c->bp[i] = c->bp[--c->nbp];
            return 0;
        }
    return -1;
}

/* Snapshot: the CPU state, then every writable region this core owns, in map order. Read-only regions (flash) are
 * not saved: the host writes them once with emu_poke. */
uint64_t emu_state_size(emu_t *c) {
    uint64_t n = CPU_STATE_SIZE;
    for (int i = 0; i < c->nreg; i++)
        if (c->reg[i].owner && c->reg[i].writable)
            n += c->reg[i].size;
    return n;
}

int emu_save(emu_t *c, uint8_t *buf, uint64_t n) {
    if (n != emu_state_size(c))
        return -1;
    memcpy(buf, c, CPU_STATE_SIZE);
    buf += CPU_STATE_SIZE;
    for (int i = 0; i < c->nreg; i++)
        if (c->reg[i].owner && c->reg[i].writable) {
            memcpy(buf, c->reg[i].buf, c->reg[i].size);
            buf += c->reg[i].size;
        }
    return 0;
}

int emu_load(emu_t *c, const uint8_t *buf, uint64_t n) {
    if (n != emu_state_size(c))
        return -1;
    memcpy(c, buf, CPU_STATE_SIZE);
    buf += CPU_STATE_SIZE;
    for (int i = 0; i < c->nreg; i++)
        if (c->reg[i].owner && c->reg[i].writable) {
            region_t *r = &c->reg[i];
            /* drop the cached decode only where the bytes change (RAM code is usually the same) */
            for (uint32_t off = 0; off < r->size; off += 2)
                if (memcmp(r->buf + off, buf + off, 2))
                    invalidate(r, r->base + off, 2);
            memcpy(r->buf, buf, r->size);
            buf += r->size;
        }
    c->status = EMU_OK;
    c->stop_req = 0;
    c->err[0] = 0;
    return 0;
}

void emu_request_stop(emu_t *c) { c->stop_req = 1; }
void emu_set_limit(emu_t *c, uint64_t steps) { c->limit = steps; }
int emu_status(emu_t *c) { return c->status; }
const char *emu_error(emu_t *c) { return c->err; }
uint64_t emu_steps(emu_t *c) { return c->steps; }

int emu_decode(emu_t *c, uint32_t addr, int *len) {
    build_index();
    jmp_buf saved;
    memcpy(saved, c->jb, sizeof saved);
    int st = c->status;
    char message[sizeof c->err];
    memcpy(message, c->err, sizeof message);
    if (setjmp(c->jb)) {
        memcpy(c->err, message, sizeof message);
        memcpy(c->jb, saved, sizeof saved);
        c->status = st;
        return -1;
    }
    cent_t *e = decode_at(c, addr);
    memcpy(c->jb, saved, sizeof saved);
    if (len)
        *len = e->len;
    return e->form;
}

int emu_form_count(void) { return NFORMS; }
const char *emu_form_id(int f) { return f >= 0 && f < NFORMS ? FORMS[f].id : NULL; }
int emu_form_flags(int f) { return f >= 0 && f < NFORMS ? FORMS[f].flags : -1; }
const char *emu_form_opaque_reason(int f) { return f >= 0 && f < NFORMS ? FORMS[f].opaque : NULL; }

void emu_native_ipmask(emu_t *c, uint32_t addr, int on) {
    c->ipmask_addr = addr & ~3u;
    c->ipmask_on = on;
}

uint64_t emu_ipmask_plain_get(emu_t *c) {
    uint64_t v = 0;
    for (int i = 0; i < 7; i++)
        v |= (uint64_t)c->ipmask_plain[i] << (8 * i);
    return v;
}

void emu_ipmask_plain_set(emu_t *c, uint64_t v) {
    for (int i = 0; i < 7; i++)
        c->ipmask_plain[i] = (uint8_t)(v >> (8 * i));
}

void emu_native_p33(emu_t *c, uint32_t base, int on) {
    c->p33_base = base;
    c->p33_on = on;
}

void emu_native_p33_notify(emu_t *c, int reg, int on) {
    if (reg < 0 || reg >= 1024)
        return;
    if (on)
        c->p33_notify[reg >> 3] |= (uint8_t)(1u << (reg & 7));
    else
        c->p33_notify[reg >> 3] &= (uint8_t)~(1u << (reg & 7));
}

int emu_native_p33_reg(emu_t *c, int reg) { return reg >= 0 && reg < 1024 ? c->p33_regs[reg] : -1; }

void emu_native_tick(emu_t *c, uint32_t con_addr, int on) {
    c->tt_base = con_addr;
    c->tt_on = on;
}

void emu_tick_get(emu_t *c, uint64_t *out) {
    out[0] = c->tt_con;
    out[1] = c->tt_cnt;
    out[2] = c->tt_prd;
    out[3] = c->tt_t0;
}

void emu_tick_set(emu_t *c, const uint64_t *in) {
    c->tt_con = (uint32_t)in[0];
    c->tt_cnt = (uint32_t)in[1];
    c->tt_prd = (uint32_t)in[2];
    c->tt_t0 = in[3];
}

void emu_set_skipped(emu_t *c, uint64_t skipped) { c->skipped = skipped; }
