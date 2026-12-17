// SPDX-License-Identifier: GPL-2.0-only
/*
 * User-space stubs around the ticket-lock XPD helpers, lck_ticket_init and the lock/unlock sites, copied verbatim out
 * of the patched lock_ticket.c by xpd-lockfilter.sh. The ring is xnu-patches/include/xpd.h itself; the lock, group and
 * thread types mirror XNU's layout only as far as that code uses it. The stubs for the ticket word stand in for the
 * atomics: the contended wait and the release store are where the test looks at the lock and the ring.
 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

static unsigned long long test_counter;
#define XPD_COUNTER() (test_counter++)
#include <xpd.h>

typedef union hw_lck_ticket_s {
	struct {
		uint8_t         lck_type;
		uint8_t         lck_valid  : 1;
		uint8_t         lck_is_pv  : 1;
		uint8_t         lck_unused : 6;
		union {
			struct {
				uint8_t cticket;
				uint8_t nticket;
			};
			uint16_t tcurnext;
		};
	};
	uint32_t lck_value;
} hw_lck_ticket_t;

typedef struct lck_ticket_s {
	uint32_t                __lck_ticket_unused : 24;
	uint32_t                lck_ticket_type     :  8;
	uint32_t                lck_ticket_padding;
	hw_lck_ticket_t         tu;
	uint32_t                lck_ticket_owner;
} lck_ticket_t;

typedef struct _lck_grp_ {
	uint32_t                lck_grp_refcnt;
	uint32_t                lck_grp_attr_id;
	uint32_t                lck_grp_spincnt;
	uint32_t                lck_grp_ticketcnt;
	uint32_t                lck_grp_mtxcnt;
	uint32_t                lck_grp_rwcnt;
	char                    lck_grp_name[64];
} lck_grp_t;

_Static_assert(sizeof(hw_lck_ticket_t) == 4, "the ticket word is 32 bits");
_Static_assert(offsetof(lck_ticket_t, lck_ticket_padding) == 4, "padding is its own word");
_Static_assert(offsetof(lck_ticket_t, tu) == 8, "the ticket fields are the next word");

#define LCK_TYPE_TICKET 0x44
#define LCK_GRP_NULL ((lck_grp_t *)0)
#define MARK_AS_HIBERNATE_TEXT
#define __unused __attribute__((unused))
#define __startup_func
#define STARTUP(subsystem, rank, func) \
	static void (*const xpd_startup_hook)(void) __attribute__((unused)) = (func)
#define __header_always_inline static inline __attribute__((always_inline))
#define __probable(x) __builtin_expect(!!(x), 1)
#define __improbable(x) __builtin_expect(!!(x), 0)
#define LCK_GRP_ARG(expr)
#define LCK_TICKET_VERIFY(lck) ((void)0)
#define LCK_TICKET_UNLOCK_VERIFY(lck) ((void)0)
#define os_atomic_store(p, v, m) (*(p) = (v))
#define os_atomic_rmw_loop(p, ov, nv, m, ...) do { (ov) = *(p); __VA_ARGS__ *(p) = (nv); } while (0)
#define os_atomic_rmw_loop_give_up(...) do { __VA_ARGS__ } while (0)
#define HW_LCK_TICKET_LOCK_INCREMENT 1
#define lck_grp_ticket_update_held(lck) ((void)(lck))
#define lck_spinlock_timeout_set_orig_ctid(ctid) ((void)(ctid))
#define lock_disable_preemption_for_thread(thread) ((void)(thread))
#define lock_enable_preemption() ((void)0)

typedef int hw_lock_status_t;
#define HW_LOCK_ACQUIRED 1
typedef int memory_order_stub;
#define memory_order_release 3

struct thread {
	uint32_t ctid;
};
typedef struct thread *thread_t;
static struct thread test_thread = { .ctid = 7 };

static thread_t
current_thread(void)
{
	return &test_thread;
}

struct hw_lck_ticket_reserve_arg {
	uint8_t mt;
	bool    validate;
};
static const int lck_ticket_spin_policy;

static int pe_xpd_locks_present;
static uint32_t pe_xpd_locks;
static int __attribute__((unused))
PE_parse_boot_argn(const char *name, void *value, size_t size)
{
	if (!pe_xpd_locks_present || strcmp(name, "xpd_locks") != 0 || size != sizeof(pe_xpd_locks)) {
		return 0;
	}
	*(uint32_t *)value = pe_xpd_locks;
	return 1;
}

#define TEST_RING_NREC 2048
static unsigned char test_ringmem[XPD_HDR + TEST_RING_NREC * XPD_REC] __attribute__((aligned(64)));
static struct xpd_hdr *test_ringhdr = (struct xpd_hdr *)(void *)test_ringmem;
static int test_ring_on;
xpd_u64 linux64_xpd_token_salt;

static inline struct xpd_hdr *
linux64_xpd_ring(void)
{
	return test_ring_on ? test_ringhdr : 0;
}

static inline void
linux64_xpd_emit(xpd_u16 kind, xpd_u64 a0, xpd_u64 a1)
{
	struct xpd_hdr *ring = linux64_xpd_ring();

	if (ring != 0) {
		(void)xpd_emit(ring, kind, a0, a1, 0);
	}
}

/* What the lock and the ring look like when the waiter starts spinning and when the release store happens. */
struct probe {
	int      calls;
	xpd_u64  head;
	uint32_t padding;
};
static struct probe wait_probe, store_probe;
static int owned_panics;

static lck_ticket_t *
lock_of(hw_lck_ticket_t *lck)
{
	return (lck_ticket_t *)(void *)((char *)lck - offsetof(lck_ticket_t, tu));
}

static void
take_probe(struct probe *probe, hw_lck_ticket_t *lck)
{
	probe->calls++;
	probe->head = test_ringhdr->head;
	probe->padding = lock_of(lck)->lck_ticket_padding;
}

static void
__lck_ticket_owned_panic(const lck_ticket_t *tlock)
{
	(void)tlock;
	owned_panics++;
}

static inline void
tlock_mark_owned(lck_ticket_t *tlock, thread_t cthread)
{
	tlock->lck_ticket_owner = cthread->ctid;
}

static inline bool
equal_tickets(uint8_t t0, uint8_t t1)
{
	return t0 == t1;
}

static inline uint32_t
hw_lck_ticket_reserve_orig(hw_lck_ticket_t *lck)
{
	uint32_t orig = lck->lck_value;

	lck->nticket++;
	return orig;
}

/* The previous holder hands over while we spin: our ticket comes up. */
static hw_lock_status_t
hw_lck_ticket_contended(hw_lck_ticket_t *lck, struct hw_lck_ticket_reserve_arg arg, const int *policy)
{
	(void)policy;
	take_probe(&wait_probe, lck);
	lck->cticket = arg.mt;
	return HW_LOCK_ACQUIRED;
}

static void
hw_lck_ticket_unlock_internal(hw_lck_ticket_t *lck)
{
	take_probe(&store_probe, lck);
	lck->cticket++;
}

static void
hw_lck_ticket_unlock_internal_nopreempt(hw_lck_ticket_t *lck, memory_order_stub order)
{
	(void)order;
	hw_lck_ticket_unlock_internal(lck);
}

#include "xpd_lockfilter_fragment.h"

static lck_grp_t workq_grp = { .lck_grp_name = "workq" };
static lck_grp_t other_grp = { .lck_grp_name = "other" };
static int checks;
static int failed;

static void
check(int ok, const char *what)
{
	checks++;
	failed += !ok;
	printf("%s  %s\n", ok ? "ok  " : "FAIL", what);
}

static void
reset_test(uint32_t mask, int tracing, xpd_u64 salt)
{
	memset(test_ringmem, 0, sizeof(test_ringmem));
	if (xpd_init(test_ringmem, sizeof(test_ringmem), 0, 1000000) != 0) {
		printf("FAIL  xpd_init failed\n");
		failed++;
		checks++;
		return;
	}
	test_ring_on = tracing;
	linux64_xpd_token_salt = salt;
	lck_ticket_xpd_mask = mask;
	test_counter = 1000;
	memset(&wait_probe, 0, sizeof(wait_probe));
	memset(&store_probe, 0, sizeof(store_probe));
	owned_panics = 0;
}

static void
init_lock(lck_ticket_t *lock, lck_grp_t *grp)
{
	memset(lock, 0xa5, sizeof(*lock));
	lck_ticket_init(lock, grp);
}

static size_t
read_records(struct xpd_rec *records, size_t max)
{
	return (size_t)xpd_drain(test_ringhdr, records, max);
}

enum acquire { ACQ_FAST, ACQ_TRY, ACQ_CONTENDED };
enum release { REL_UNLOCK, REL_NOPREEMPT };
static const char *const acquire_names[] = { "fast acquire", "try acquire", "contended acquire" };
static const char *const release_names[] = { "lck_ticket_unlock", "lck_ticket_unlock_nopreempt" };

/* Properties checked in every matrix scenario; a failure prints the scenario, the summary counts each property. */
enum property {
	P_TAG, P_RECORDS, P_RING, P_HELD, P_WAIT, P_STORE, P_AFTER, P_OWNED, P_COUNT
};
static const char *const property_names[] = {
	"lck_ticket_init tags exactly the workq locks, and only under mask bit 1",
	"the records are WAIT+ACQ(a1=1)+REL for a contended lock and ACQ(a1=0)+REL for a traced fast/try lock, else none",
	"after the release the ring's head and seq both equal the records emitted: 0 with tracing off or salt 0",
	"while the lock is held, PAD_HELD is set exactly when ACQ was emitted and nothing else in the padding changes",
	"WAIT is in the ring before the waiter spins, and the lock is not written before it acquires",
	"at the release store REL is already in the ring and PAD_HELD is already clear",
	"after the release the padding is back to what lck_ticket_init wrote",
	"the acquire sites take the lock once without a self-deadlock panic",
};
static int property_failures[P_COUNT];
static int property_runs;

static void
expect(int ok, enum property property, const char *scenario, const char *detail)
{
	checks++;
	if (!ok) {
		failed++;
		property_failures[property]++;
		printf("FAIL  %s: %s\n", scenario, detail);
	}
}

static void
run_scenario(uint32_t mask, lck_grp_t *grp, enum acquire acquire, enum release release, int tracing, xpd_u64 salt)
{
	char scenario[160], detail[200];
	struct xpd_rec records[16];
	lck_ticket_t lock;
	const char *grp_name = grp == &workq_grp ? "workq" : grp == &other_grp ? "other" : "no-group";

	snprintf(scenario, sizeof(scenario), "mask %u, %s lock, %s + %s, %s", (unsigned)mask, grp_name,
	    acquire_names[acquire], release_names[release],
	    !tracing ? "tracing off" : salt == 0 ? "tracing on, salt 0" : "tracing on");
	property_runs++;
	reset_test(mask, tracing, salt);
	init_lock(&lock, grp);

	int tagged = (mask & 1u) && grp == &workq_grp;
	int enabled = tracing && salt != 0;
	int emits = enabled && (acquire == ACQ_CONTENDED || tagged || (mask & 2u));
	uint32_t init_padding = tagged ? LCK_TICKET_XPD_PAD_TRACE : 0;
	xpd_u64 token = lck_ticket_xpd_token(&lock, salt);
	size_t want = !emits ? 0 : acquire == ACQ_CONTENDED ? 3 : 2;

	snprintf(detail, sizeof(detail), "lck_ticket_init wrote padding %#x, expected %#x",
	    (unsigned)lock.lck_ticket_padding, (unsigned)init_padding);
	expect(lock.lck_ticket_padding == init_padding, P_TAG, scenario, detail);

	if (acquire == ACQ_CONTENDED) {
		lock.tu.nticket++; /* another CPU holds ticket 0 */
	}
	if (acquire == ACQ_TRY) {
		(void)lck_ticket_lock_try_internal(&lock, grp, release == REL_NOPREEMPT);
	} else {
		lck_ticket_lock_internal(&lock, current_thread(), grp);
	}
	expect(owned_panics == 0 && lock.lck_ticket_owner == test_thread.ctid, P_OWNED, scenario,
	    "the acquire did not leave the lock owned by this thread");

	uint32_t want_held = init_padding | (emits ? LCK_TICKET_XPD_PAD_HELD : 0);
	snprintf(detail, sizeof(detail), "padding while held is %#x, expected %#x",
	    (unsigned)lock.lck_ticket_padding, (unsigned)want_held);
	expect(lock.lck_ticket_padding == want_held, P_HELD, scenario, detail);
	if (acquire == ACQ_CONTENDED) {
		snprintf(detail, sizeof(detail), "when spinning: %u wait(s), %llu record(s), padding %#x; expected 1, %d, %#x",
		    (unsigned)wait_probe.calls, (unsigned long long)wait_probe.head, (unsigned)wait_probe.padding,
		    enabled, (unsigned)init_padding);
		expect(wait_probe.calls == 1 && wait_probe.head == (xpd_u64)enabled &&
		    wait_probe.padding == init_padding, P_WAIT, scenario, detail);
	}

	if (release == REL_UNLOCK) {
		lck_ticket_unlock(&lock);
	} else {
		lck_ticket_unlock_nopreempt(&lock);
	}
	snprintf(detail, sizeof(detail), "after the release the ring has head %llu and seq %u, expected %zu and %zu",
	    (unsigned long long)test_ringhdr->head, (unsigned)test_ringhdr->seq, want, want);
	expect(test_ringhdr->head == want && test_ringhdr->seq == want, P_RING, scenario, detail);
	snprintf(detail, sizeof(detail), "at the release store: %d store(s), %llu record(s), padding %#x; "
	    "expected 1, %zu, %#x", store_probe.calls, (unsigned long long)store_probe.head,
	    (unsigned)store_probe.padding, want, (unsigned)init_padding);
	expect(store_probe.calls == 1 && store_probe.head == want && store_probe.padding == init_padding,
	    P_STORE, scenario, detail);
	snprintf(detail, sizeof(detail), "padding after release is %#x, expected %#x",
	    (unsigned)lock.lck_ticket_padding, (unsigned)init_padding);
	expect(lock.lck_ticket_padding == init_padding, P_AFTER, scenario, detail);

	size_t n = read_records(records, 16);
	int ok = n == want;
	size_t i;
	xpd_u16 kind = 0;
	xpd_u64 a1 = 0;
	for (i = 0; ok && i < n; i++) {
		kind = acquire == ACQ_CONTENDED ? (xpd_u16)(XPD_K_LOCK_WAIT + i) : (xpd_u16)(XPD_K_LOCK_ACQ + i);
		a1 = kind == XPD_K_LOCK_ACQ && acquire == ACQ_CONTENDED;
		ok = records[i].kind == kind && records[i].a0 == token && records[i].a1 == a1 && records[i].seq == i;
	}
	if (!ok && want == 0) {
		snprintf(detail, sizeof(detail), "%s emitted %zu record(s), expected none",
		    acquire == ACQ_CONTENDED ? "a contended acquire/release" :
		    "an uncontended acquire/release of an untraced lock", n);
	} else if (n != want) {
		snprintf(detail, sizeof(detail), "emitted %zu record(s), expected %zu", n, want);
	} else {
		i--;
		snprintf(detail, sizeof(detail), "record %zu is kind %u a1 %llu seq %u, expected kind %u a1 %llu seq %zu",
		    i, (unsigned)records[i].kind, (unsigned long long)records[i].a1, (unsigned)records[i].seq,
		    (unsigned)kind, (unsigned long long)a1, i);
	}
	expect(ok, P_RECORDS, scenario, detail);
}

int
main(void)
{
	struct xpd_rec records[16];
	const xpd_u64 salt = 0x9e3779b97f4a7c15ULL;
	lck_grp_t *const groups[] = { &workq_grp, &other_grp, LCK_GRP_NULL };

	check(lck_ticket_xpd_mask == 1, "the default mask is 1");
	check(LCK_TICKET_XPD_PAD_TRACE == 1u && LCK_TICKET_XPD_PAD_HELD == 2u,
	    "PAD_TRACE is 1 and PAD_HELD is 2");
	pe_xpd_locks_present = 1;
	pe_xpd_locks = 2;
	xpd_startup_hook();
	check(lck_ticket_xpd_mask == 2, "boot-arg xpd_locks=2 is parsed at startup");
	lck_ticket_xpd_mask = 1;
	pe_xpd_locks_present = 0;
	xpd_startup_hook();
	check(lck_ticket_xpd_mask == 1, "without xpd_locks the default mask stays 1");

	for (uint32_t mask = 0; mask <= 2; mask++) {
		for (size_t g = 0; g < sizeof(groups) / sizeof(groups[0]); g++) {
			for (int acquire = ACQ_FAST; acquire <= ACQ_CONTENDED; acquire++) {
				for (int release = REL_UNLOCK; release <= REL_NOPREEMPT; release++) {
					run_scenario(mask, groups[g], acquire, release, 1, salt);
					run_scenario(mask, groups[g], acquire, release, 0, salt);
					run_scenario(mask, groups[g], acquire, release, 1, 0);
				}
			}
		}
	}
	for (int p = 0; p < P_COUNT; p++) {
		char what[200];

		snprintf(what, sizeof(what), "%s (%d of %d scenarios fail)", property_names[p], property_failures[p],
		    property_runs);
		printf("%s  %s\n", property_failures[p] ? "FAIL" : "ok  ", what);
	}

	lck_ticket_t lock;
	reset_test(1, 1, salt);
	init_lock(&lock, &workq_grp);
	lock.tu.nticket++; /* held by another CPU */
	uint32_t before = lock.lck_ticket_padding;
	bool got = lck_ticket_lock_try_internal(&lock, &workq_grp, false);
	check(!got && read_records(records, 16) == 0 && lock.lck_ticket_padding == before,
	    "a failed try on a held workq lock emits nothing and leaves the padding alone");

	reset_test(1, 0, salt);
	init_lock(&lock, &workq_grp);
	lck_ticket_lock_internal(&lock, current_thread(), &workq_grp);
	test_ring_on = 1;
	lck_ticket_unlock(&lock);
	check(read_records(records, 16) == 0 && lock.lck_ticket_padding == LCK_TICKET_XPD_PAD_TRACE,
	    "tracing switched on while a workq lock is held: no orphan REL");

	reset_test(1, 1, salt);
	init_lock(&lock, &workq_grp);
	lck_ticket_lock_internal(&lock, current_thread(), &workq_grp);
	test_ring_on = 0;
	lck_ticket_unlock(&lock);
	check(read_records(records, 16) == 1 && lock.lck_ticket_padding == LCK_TICKET_XPD_PAD_TRACE,
	    "tracing switched off while a workq lock is held: only the ACQ, and PAD_HELD is cleared");

	/* Mask 2, one ring with no reset in between: two fast pairs and a contended pair, all seven records in order. */
	lck_ticket_t other_fast, workq_fast, contended_lock;
	reset_test(2, 1, salt);
	init_lock(&other_fast, &other_grp);
	init_lock(&workq_fast, &workq_grp);
	init_lock(&contended_lock, &other_grp);
	lck_ticket_lock_internal(&other_fast, current_thread(), &other_grp);
	lck_ticket_unlock(&other_fast);
	lck_ticket_lock_internal(&workq_fast, current_thread(), &workq_grp);
	lck_ticket_unlock_nopreempt(&workq_fast);
	contended_lock.tu.nticket++; /* another CPU holds ticket 0 */
	lck_ticket_lock_internal(&contended_lock, current_thread(), &other_grp);
	lck_ticket_unlock(&contended_lock);
	const struct { xpd_u16 kind; lck_ticket_t *lock; xpd_u64 a1; } mixed[] = {
		{ XPD_K_LOCK_ACQ, &other_fast, 0 }, { XPD_K_LOCK_REL, &other_fast, 0 },
		{ XPD_K_LOCK_ACQ, &workq_fast, 0 }, { XPD_K_LOCK_REL, &workq_fast, 0 },
		{ XPD_K_LOCK_WAIT, &contended_lock, 0 }, { XPD_K_LOCK_ACQ, &contended_lock, 1 },
		{ XPD_K_LOCK_REL, &contended_lock, 0 },
	};
	const size_t nmixed = sizeof(mixed) / sizeof(mixed[0]);
	check(test_ringhdr->head == nmixed && test_ringhdr->seq == nmixed,
	    "mask 2, mixed sequence in one ring: head and seq are 7 after the last release");
	size_t n = read_records(records, 16);
	char what[200];
	snprintf(what, sizeof(what), "mask 2, mixed sequence in one ring: %zu record(s), expected 7", n);
	check(n == nmixed, what);
	for (size_t i = 0; i < n && i < nmixed; i++) {
		snprintf(what, sizeof(what), "mask 2, mixed sequence record %zu: kind %u a1 %llu seq %u, expected kind %u "
		    "a1 %llu seq %zu, token of the lock it belongs to", i, (unsigned)records[i].kind,
		    (unsigned long long)records[i].a1, (unsigned)records[i].seq, (unsigned)mixed[i].kind,
		    (unsigned long long)mixed[i].a1, i);
		check(records[i].kind == mixed[i].kind && records[i].a1 == mixed[i].a1 && records[i].seq == i &&
		    records[i].a0 == lck_ticket_xpd_token(mixed[i].lock, salt), what);
	}

	printf("%d of %d checks failed\n", failed, checks);
	return failed != 0;
}
