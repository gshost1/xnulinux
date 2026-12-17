// SPDX-License-Identifier: APSL-2.0
/*
 * xpd.h: progress-diagnostic capture format XPD1, prototype. RESEARCH ONLY, not in any source tree, no ABI.
 * Original text (no code from the GPL side); it is meant for xnu-patches/include, which is APSL-2.0, next to
 * linux64_abi.h. It uses only C11 and compiler builtins: no header, no Linux or XNU function.
 *
 * One single-producer/single-consumer ring per producer CPU, in memory the producer and the consumer share.
 * Freestanding C11 (no libc): the same text is meant to compile into XNU (producer), xnu-ko/fki (producer and
 * consumer) and the userspace tests here. The embedding defines XPD_COUNTER() (CNTVCT on arm64) before including.
 *
 * Byte format (little-endian, the arm64 and x86-64 native order; every field naturally aligned):
 *   ring header, 64 bytes          record, 32 bytes
 *   0  u32 magic  "XPD1"            0  u64 tc     counter ticks when the record was written
 *   4  u16 version (1)              8  u32 seq    per ring, +1 for every attempt (written or dropped)
 *   6  u16 rec_size (32)           12  u16 kind   XPD_K_*
 *   8  u32 nrec (power of 2)       14  u8  cpu    producer CPU (the ring's)
 *  12  u32 cpu                     15  u8  flags  XPD_F_*
 *  16  u64 head  records published 16  u64 a0
 *  24  u64 tail  records consumed  24  u64 a1
 *  32  u64 dropped (ring full)
 *  40  u64 nested  (emit inside emit: an interrupt on the same CPU)
 *  48  u64 hz     counter frequency
 *  56  u32 seq    next sequence number;  60 u32 busy (producer re-entry guard)
 * Records follow the header: slot i at 64 + 32 * (i & (nrec - 1)).
 *
 * Producer: never blocks, never loops, never allocates. Full ring: the record is dropped, counted in dropped, and
 * its sequence number is still consumed, so the reader sees the gap and the gap count equals dropped. Re-entry (an
 * interrupt on the same CPU emitting while an emit is in progress): dropped, counted in nested, no sequence number.
 * Publication: slot written, then head stored with release; the consumer loads head with acquire, copies, stores
 * tail with release. The producer never writes a slot the consumer has not released (drop-newest), so no torn read.
 * Lock tokens and arguments must never be raw kernel addresses (the embedding passes a salted token or an index).
 * Off by default: a ring nobody initialised (magic != XPD_MAGIC, e.g. zero-filled storage) is never written, so
 * tracing costs one acquire load and a branch per emit until the consumer side calls xpd_init().
 */
#ifndef XPD_H
#define XPD_H

#define XPD_MAGIC 0x31445058u		/* "XPD1" */
#define XPD_VERSION 1
#define XPD_HDR 64
#define XPD_REC 32

enum {
	XPD_K_HB = 1,		/* heartbeat: a0 = 0 */
	XPD_K_LOCK_WAIT = 2,	/* a0 = lock token */
	XPD_K_LOCK_ACQ = 3,	/* a0 = lock token, a1 = 1 if it waited */
	XPD_K_LOCK_REL = 4,	/* a0 = lock token */
	XPD_K_NEST = 5,		/* a0 = 1 spin on another lock, 2 dependency on Linux work */
	XPD_K_NEST_END = 6,
	XPD_K_OUT = 7,		/* XNU CPU handed to Linux: a0 = XPD_O_* flags, a1 = XNU preemption level */
	XPD_K_IN = 8,		/* back in XNU */
	XPD_K_SYNC = 9,		/* a0 = carrier CLOCK_MONOTONIC ns read next to tc (written by a carrier-side collector, not xnu.ko) */
	XPD_K_MARK = 10,	/* a0 = marker id the host also logs with its own clock (no producer yet: not xnu.ko) */
	XPD_K_RELAX = 11,	/* spin relax: a0 = XNU preemption level */
	XPD_K_HCALL_IN = 12,	/* host call: a0 = call number */
	XPD_K_HCALL_OUT = 13,
	XPD_K_EL0_ENTER = 14,	/* about to run user code: a0 = preemption level, a1 = the entry path's own base level */
	XPD_K_EL0_EXIT = 15,	/* back from user code (the next record after EL0_ENTER on an untroubled ring) */
	XPD_K_MAX = 15,
};
enum { XPD_O_LEVEL0 = 1, XPD_O_BOUNDED = 2 };
enum { XPD_F_IRQS_OFF = 1 };

typedef unsigned long long xpd_u64;
typedef unsigned int xpd_u32;
typedef unsigned short xpd_u16;
typedef unsigned char xpd_u8;

struct xpd_hdr {
	xpd_u32 magic;
	xpd_u16 version, rec_size;
	xpd_u32 nrec, cpu;
	xpd_u64 head, tail, dropped, nested, hz;
	xpd_u32 seq, busy;
};
struct xpd_rec {
	xpd_u64 tc;
	xpd_u32 seq;
	xpd_u16 kind;
	xpd_u8 cpu, flags;
	xpd_u64 a0, a1;
};
_Static_assert(sizeof(struct xpd_hdr) == XPD_HDR, "header is 64 bytes");
_Static_assert(sizeof(struct xpd_rec) == XPD_REC, "record is 32 bytes");

#define XPD_LOAD_ACQ(p) __atomic_load_n((p), __ATOMIC_ACQUIRE)
#define XPD_STORE_REL(p, v) __atomic_store_n((p), (v), __ATOMIC_RELEASE)
#define XPD_BARRIER() __atomic_signal_fence(__ATOMIC_SEQ_CST)	/* compiler only: same-CPU re-entry */

static inline struct xpd_rec *xpd_slot(struct xpd_hdr *h, xpd_u64 i)
{
	return (struct xpd_rec *)((char *)h + XPD_HDR + XPD_REC * (i & (h->nrec - 1)));
}

/* Set up a ring in nbytes of zeroed memory. Returns 0, or -1 if nbytes holds fewer than 2 records. */
static inline int xpd_init(void *mem, xpd_u64 nbytes, xpd_u32 cpu, xpd_u64 hz)
{
	struct xpd_hdr *h = (struct xpd_hdr *)mem;
	xpd_u64 n = 1;
	if (nbytes < XPD_HDR + 2 * XPD_REC)
		return -1;
	while (n * 2 <= (nbytes - XPD_HDR) / XPD_REC)
		n *= 2;
	h->version = XPD_VERSION;
	h->rec_size = XPD_REC;
	h->nrec = (xpd_u32)n;
	h->cpu = cpu;
	h->hz = hz;
	XPD_STORE_REL(&h->magic, XPD_MAGIC);
	return 0;
}

/*
 * Producer, on the ring's own CPU only. Returns 1 written, 0 dropped. Bounded: no loop, a fixed number of loads and
 * stores. Re-entry from an interrupt on the same CPU sees busy and drops (counted in nested).
 */
static inline int xpd_emit(struct xpd_hdr *h, xpd_u16 kind, xpd_u64 a0, xpd_u64 a1, xpd_u8 flags)
{
	if (XPD_LOAD_ACQ(&h->magic) != XPD_MAGIC)	/* tracing off: touch nothing (pairs with xpd_init's release) */
		return 0;
	if (h->busy) {		/* only nested emits write nested; they leave seq alone (the outer emit owns it) */
		h->nested++;
		return 0;
	}
	h->busy = 1;
	XPD_BARRIER();
	xpd_u32 seq = h->seq++;
	xpd_u64 head = h->head;
	if (head - XPD_LOAD_ACQ(&h->tail) >= h->nrec) {
		h->dropped++;
		XPD_BARRIER();
		h->busy = 0;
		return 0;
	}
	struct xpd_rec *r = xpd_slot(h, head);
	r->tc = XPD_COUNTER();
	r->seq = seq;
	r->kind = kind;
	r->cpu = (xpd_u8)h->cpu;
	r->flags = flags;
	r->a0 = a0;
	r->a1 = a1;
	XPD_STORE_REL(&h->head, head + 1);
	XPD_BARRIER();
	h->busy = 0;
	return 1;
}

/* Consumer, any CPU. Copies up to max records into out, releases them. Returns the number copied. */
static inline xpd_u64 xpd_drain(struct xpd_hdr *h, struct xpd_rec *out, xpd_u64 max)
{
	xpd_u64 tail = h->tail, head = XPD_LOAD_ACQ(&h->head), n = 0;
	while (tail + n < head && n < max) {
		out[n] = *xpd_slot(h, tail + n);
		n++;
	}
	XPD_STORE_REL(&h->tail, tail + n);
	return n;
}
#endif
