// SPDX-License-Identifier: APSL-2.0
// Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
//
// Portions Copyright (c) 1999-2007 Apple Inc.  All Rights Reserved.
//
// This file contains Original Code and/or Modifications of Original Code as defined in and that are
// subject to the Apple Public Source License Version 2.0 (the 'License').  You may not use this file
// except in compliance with the License.  Please obtain a copy of the License at
// http://www.opensource.apple.com/apsl/ and read it before using this file.
//
// The Original Code and all software distributed under the License are distributed on an 'AS IS'
// basis, WITHOUT WARRANTY OF ANY KIND, EITHER EXPRESS OR IMPLIED, AND APPLE HEREBY DISCLAIMS ALL SUCH
// WARRANTIES, INCLUDING WITHOUT LIMITATION, ANY WARRANTIES OF MERCHANTABILITY, FITNESS FOR A
// PARTICULAR PURPOSE, QUIET ENJOYMENT OR NON-INFRINGEMENT.  Please see the License for the specific
// language governing rights and limitations under the License.
/*
 * xnu.ko's loader in user space: xnu_main.c, macho.c and adt.c as they are, loading images this test makes, as insmod
 * with the same parameters would. run.sh builds it with AddressSanitizer and runs it.
 *
 * In place of the rest of the kernel: linux/module.h (next to this file) for <linux/module.h>; below, the fki_*
 * functions (fki_region_alloc is calloc of the page-rounded size, so a write past the region is reported where the
 * kernel has the guard page after a vmalloc area; a firmware file is a copy of exactly the image's size) and world.S
 * (XNU is not run: entering it comes back as if its first call into the host were a halt, and what it was entered
 * with is kept; a case may make XNU's calls of the run itself first, in_run). The host is a case's to shape: its CPUs
 * and their MPIDRs, its counter, what it can do, its byte channels and events (host_*).
 * The three files' inline AArch64 statements (system registers, PAC, cache maintenance, the stop state's
 * compare-and-swap) are compiled out and what they would have set reads as 0, so the test runs on any host; nothing it
 * checks depends on them.
 *
 * A case is one insmod, in a process of its own: the module's state is static, and a bad access ends the process.
 *
 * What the module hands XNU (the boot arguments, the device tree, the memory after the image) is read back with
 * reader.c, which is written from XNU's readers and includes nothing of the module: boot_data() below.
 */
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include "reader.h"

#define __asm__
#define asm
#define volatile(...)		/* of `__asm__ volatile(...)`: the qualifier is never followed by a parenthesis */
#define target(...) unused	/* __attribute__((target("branch-protection=none"))) is AArch64's */
/* FKI 7's per-slot calls are the single guest's below: a case's slot is what fki_slot_attach was told (attached) */
static int host_claimed;	/* slot 0 claimed Linux CPUs 0 .. host_claimed-1 (mode 3 at EL1); 0: none */
static int host_num_cpus_s(void);
#define fki_num_cpus_s(s) host_num_cpus_s()
#define fki_events_s(s) fki_events()
#define fki_fault_unregister_s(s) fki_fault_unregister()
#define fki_net_pending_s(s) fki_net_pending()
#define fki_bind_cpu_s(s, ...) fki_bind_cpu(__VA_ARGS__)
#define fki_cpu_mpidr_s(s, ...) fki_cpu_mpidr(__VA_ARGS__)
#define fki_kick_cpu_s(s, ...) fki_kick_cpu(__VA_ARGS__)
#define fki_thread_start_s(s, ...) fki_thread_start(__VA_ARGS__)
#define fki_idle_until_s(s, ...) fki_idle_until(__VA_ARGS__)
#define fki_contig_alloc_s(s, ...) fki_contig_alloc(__VA_ARGS__)
#define fki_window_l1_s(s, ...) fki_window_l1(__VA_ARGS__)
#define fki_window_l2_s(s, ...) fki_window_l2(__VA_ARGS__)
#define fki_window_l2_set_s(s, ...) fki_window_l2_set(__VA_ARGS__)
#define fki_window_l2_adopt_s(s, ...) fki_window_l2_adopt(__VA_ARGS__)
#define fki_window_l2_restore_s(s, ...) fki_window_l2_restore(__VA_ARGS__)
#define fki_fault_register_s(s, ...) fki_fault_register(__VA_ARGS__)
#define fki_net_send_s(s, ...) fki_net_send(__VA_ARGS__)
#define fki_net_recv_s(s, ...) fki_net_recv(__VA_ARGS__)
#define fki_chan_open_s(s, ...) fki_chan_open(__VA_ARGS__)
#define fki_chan_close_s(s, ...) fki_chan_close(__VA_ARGS__)
#define fki_chan_reopen_s(s, ...) fki_chan_reopen(__VA_ARGS__)
#define fki_chan_read_s(s, ...) fki_chan_read(__VA_ARGS__)
#define fki_chan_write_s(s, ...) fki_chan_write(__VA_ARGS__)
#define fki_chan_state_s(s, ...) fki_chan_state(__VA_ARGS__)
static __thread int host_in_fki;	/* this thread is inside fki_enter() */
static int dk_sync_fn(void *);
static int wait_count(int *what, int n);
static const void *host_hold_at;
static int host_held, host_hold_release;
static void host_atomic_hold(const void *p);
#define __atomic_load_n(p, m) ({ __typeof__(*(p)) v_ = __atomic_load_n(p, m); host_atomic_hold((const void *)(p)); v_; })
#define __atomic_store_n(p, v, m) ({ __atomic_store_n(p, v, m); host_atomic_hold((const void *)(p)); })
#include "../xnu_main.c"
#include "../macho.c"
#include "../adt.c"
#undef __atomic_load_n
#undef __atomic_store_n

static int host_num_cpus_s(void) { return host_claimed ? host_claimed : fki_num_cpus(); }

/* ---- the host (fki.h) ---- */
static struct { const char *name; const void *data; unsigned long size; } firmware[3];
static int held;			/* regions and firmware files the module has and has not given back */
static char last_log[200], cc_sha[65], host_xpd_line[80];
/* the host a case runs on: Linux at EL1, 4 CPUs whose MPIDRs are their numbers, a 24 MHz counter, 1 GB to give */
static unsigned long host_caps = FKI_CAP_EXEC_ONLY | FKI_CAP_PAC;	/* fki_arm64.c's */
static int host_cpus = 4, host_files;	/* host_files: its files can be opened (hostdisk=) */
static fki_u64 host_hz = 24000000, (*host_mpidr)(int cpu);
static fki_u64 host_counter, host_counter_step = 1000;
static unsigned long host_head;		/* not 0: a region of more than 1 GB is given, with only this much of it behind it */
static struct { unsigned char *va; unsigned long size; } region;	/* the region the module was given */
static struct { unsigned long fn, arg; int calls; } entered;	/* what XNU was entered with */
static fki_u64 asked;			/* what mode 3 last asked for as XNU's memory (a test has none to give) */

void test_bug(void) { printf("BUG()\n"); abort(); }
static struct { int held, slot, n, cpu0; unsigned long lo, hi; } attached = { .cpu0 = -2 };	/* fki_slot_attach's */
int fki_slot_attach(unsigned int slot, const int *cpus, unsigned int n, unsigned long lo, unsigned long hi)
{
	attached.held++; attached.slot = slot; attached.n = n; attached.cpu0 = cpus ? cpus[0] : -1; attached.lo = lo; attached.hi = hi;
	return 0;
}
void fki_slot_detach(unsigned int slot) { if (slot == (unsigned)attached.slot) attached.held--; }
int fki_version(void) { return FKI_VERSION; }
unsigned long fki_caps(void) { return host_caps; }
void fki_log(const char *s, unsigned long len)
{
	static const char sha[] = "xnu: EL0 corecrypto unpatched sha256: ";
	static const char xpdl[] = "xnu-xpd on cpu";

	printf("fki: %.*s\n", (int)len, s);
	snprintf(last_log, sizeof(last_log), "%.*s", (int)len, s);
	if (len >= sizeof(sha) - 1 + 64 && !memcmp(s, sha, sizeof(sha) - 1))
		snprintf(cc_sha, sizeof(cc_sha), "%.64s", s + sizeof(sha) - 1);
	for (unsigned long i = 0; i + sizeof(xpdl) - 1 <= len; i++)
		if (!memcmp(s + i, xpdl, sizeof(xpdl) - 1)) {
			snprintf(host_xpd_line, sizeof(host_xpd_line), "%.*s", (int)len, s);
			break;
		}
}
void fki_log_alert(const char *s, unsigned long len) { fki_log(s, len); }
int fki_region_alloc(unsigned long size, struct fki_region *r)
{
	unsigned long n = (size + 4095) & ~4095UL, behind = n;	/* fki_arm64.c: vzalloc of PAGE_ALIGN(size) */

	/* 1 GB is all a test's host has; of more, the head alone (the module writes the image and the boot data: not XNU's RAM) */
	if (n > 1UL << 30) behind = host_head;
	if (n < size || !behind || !(r->va = calloc(1, behind))) return -12;
	r->pa = 0x100000000ULL; r->size = n; r->handle = 0; held++;
	region.va = r->va; region.size = n;
	return 0;
}
void fki_region_free(struct fki_region *r) { free(r->va); held--; }
int fki_blob_get(const char *name, const void **data, unsigned long *size, void **handle)
{
	for (unsigned i = 0; i < sizeof(firmware) / sizeof(firmware[0]); i++)
		if (firmware[i].name && !strcmp(firmware[i].name, name)) {
			*data = *handle = memcpy(malloc(firmware[i].size), firmware[i].data, firmware[i].size);
			*size = firmware[i].size; held++;
			return 0;
		}
	return -2;
}
void fki_blob_put(void *handle) { free(handle); held--; }
static int xpd_cpus_inflate;
unsigned long fki_enter(const struct fki_pac_keys *foreign, struct fki_pac_keys *saved)
{
	if (xpd_cpus_inflate) {
		cpus = LINUX64_XPD_RINGS + 1;
		xpd_cpus_inflate = 0;
	}
	return 0;
}
void fki_leave(unsigned long cookie, const struct fki_pac_keys *saved) {}
int fki_pac_swap(const struct fki_pac_keys *load, struct fki_pac_keys *save) { return 0; }
fki_u64 fki_counter_frequency(void) { return host_hz; }
fki_u64 fki_counter(void) { return __atomic_add_fetch(&host_counter, host_counter_step, __ATOMIC_RELAXED); }
void fki_random(void *buf, unsigned long len) { memset(buf, 0x5a, len); }
int fki_random_wait(void) { return 0; }
void fki_realtime(fki_u64 *sec, fki_u64 *nsec) { *sec = *nsec = 0; }
int fki_bind_cpu(int cpu) { return 0; }
int fki_num_cpus(void) { return host_cpus; }
int fki_cpu_mpidr(int cpu, fki_u64 *mpidr) { *mpidr = host_mpidr ? host_mpidr(cpu) : (fki_u64)cpu; return 0; }
static unsigned int host_kicked_mask;
void fki_kick_cpu(int cpu) { if (cpu >= 0 && cpu < 32) host_kicked_mask |= 1u << cpu; }
void fki_idle_until(fki_u64 deadline, fki_u64 max_ns, const volatile unsigned int *wake) {}
void fki_yield(void) {}
void fki_icache_flush(unsigned long va, unsigned long size) {}
static int host_fault_err, host_fault_registers, host_fault_unregisters, host_fault_registered;
int fki_fault_register(unsigned long lo, unsigned long hi, int (*h)(unsigned long, unsigned long, void *))
{
	if (host_fault_err) return host_fault_err;
	host_fault_registers++; host_fault_registered = 1;
	return 0;
}
void fki_fault_unregister(void) { if (!host_fault_registered) return; host_fault_unregisters++; host_fault_registered = 0; }
unsigned long fki_regs_pc(void *regs) { return 0; }
unsigned long fki_regs_lr(void *regs) { return 0; }
unsigned long fki_regs_pstate(void *regs) { return 0; }
unsigned long fki_regs_reg(void *regs, unsigned int n) { return 0; }
void fki_regs_set_pc(void *regs, unsigned long pc) {}
void fki_regs_set_reg(void *regs, unsigned int n, unsigned long v) {}
/*
 * The module's helper threads: the disk flush's runs, and the XPD drain's when a case asks for it. The others are said
 * made and never run. host_worker_slept counts what the flush's fki_msleep was asked for; the test itself does not wait for it.
 */
struct host_thread { pthread_t t; int (*fn)(void *); void *arg; int stop, done; };
static pthread_mutex_t host_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t host_cv = PTHREAD_COND_INITIALIZER;
static __thread struct host_thread *host_self;
static int host_workers;
static unsigned long host_worker_slept;
static int host_msleep_steps, host_msleep_largest, host_msleep_stop_after;
static int host_ctx_errors;
static int host_worker_cpu = -1;
static int host_worker_parked;
static int host_wakes;
static int host_xpd_run;
static int host_xpd_cpu = -1, host_xpd_rt, host_xpd_fallback;
static unsigned long host_xpd_sleep_seq, host_xpd_release_seq;
static unsigned int host_xpd_sleep_min, host_xpd_sleep_max;
static int host_xpd_sleep_kind;
enum { XPD_SLEEP_MS = 1, XPD_SLEEP_US = 2 };
static void host_atomic_hold(const void *p)
{
	if (!host_self || host_self->fn != dk_sync_fn) return;
	if (p != __atomic_load_n(&host_hold_at, __ATOMIC_SEQ_CST)) return;
	__atomic_store_n(&host_hold_at, (const void *)0, __ATOMIC_SEQ_CST);	/* one shot */
	pthread_mutex_lock(&host_mu);
	__atomic_store_n(&host_held, 1, __ATOMIC_SEQ_CST);
	pthread_cond_broadcast(&host_cv);
	while (!__atomic_load_n(&host_hold_release, __ATOMIC_SEQ_CST))
		pthread_cond_wait(&host_cv, &host_mu);
	pthread_mutex_unlock(&host_mu);
}
static void hold_arm(const void *p)
{
	pthread_mutex_lock(&host_mu);
	__atomic_store_n(&host_held, 0, __ATOMIC_SEQ_CST);
	__atomic_store_n(&host_hold_release, 0, __ATOMIC_SEQ_CST);
	__atomic_store_n(&host_hold_at, p, __ATOMIC_SEQ_CST);
	pthread_mutex_unlock(&host_mu);
}
static int wait_held(void) { return wait_count(&host_held, 1); }
static void hold_release(void)
{
	pthread_mutex_lock(&host_mu);
	__atomic_store_n(&host_hold_release, 1, __ATOMIC_SEQ_CST);
	pthread_cond_broadcast(&host_cv);
	pthread_mutex_unlock(&host_mu);
}
static void *host_thread_main(void *p)
{
	struct host_thread *h = p;

	host_self = h;
	h->fn(h->arg);
	pthread_mutex_lock(&host_mu);
	h->done = 1;
	pthread_cond_broadcast(&host_cv);
	pthread_mutex_unlock(&host_mu);
	return 0;
}
static void *host_thread_make(int (*fn)(void *), void *arg, int cpu)
{
	struct host_thread *h;

	if (fn != dk_sync_fn && !(host_xpd_run && fn == xpd_drain_fn)) return &held;	/* made, and never run */
	h = calloc(1, sizeof(*h));
	if (!h) return 0;
	h->fn = fn; h->arg = arg;
	held++; host_workers++;
	if (pthread_create(&h->t, 0, host_thread_main, h)) { free(h); held--; host_workers--; return 0; }
	host_worker_cpu = cpu;
	return h;
}
void *fki_thread_start(int (*fn)(void *), void *arg, int cpu, const char *name)
{
	if (cpu < 0 || cpu >= (host_claimed ? host_claimed : host_cpus)) return 0;	/* as fki_cpu_map_s: one of the slot's CPUs or refused */
	if (fn == xpd_drain_fn) { host_xpd_cpu = cpu; host_xpd_rt = 0; }
	return host_thread_make(fn, arg, cpu);
}
void *fki_thread_start_host(int (*fn)(void *), void *arg, int rt, int *cpu_out, const char *name)
{
	int c, cpu = -1;

	for (c = 0; c < host_cpus; c++)
		if (c >= host_claimed) cpu = c;
	if (cpu < 0) {
		cpu = host_cpus - 1;
		host_xpd_fallback = 1;
		rt = 0;		/* as fki-ko: never FIFO on a foreign kernel's CPU */
	}
	if (fn == xpd_drain_fn) { host_xpd_cpu = cpu; host_xpd_rt = rt; }
	*cpu_out = cpu;
	return host_thread_make(fn, arg, cpu);
}
void fki_thread_stop(void *thread)
{
	struct host_thread *h = thread;

	if (!thread || thread == &held) return;
	pthread_mutex_lock(&host_mu);
	h->stop = 1;
	pthread_cond_broadcast(&host_cv);
	pthread_mutex_unlock(&host_mu);
	pthread_join(h->t, 0);
	free(h);
	held--; host_workers--;
}
int fki_thread_should_stop(void)
{
	int stop = 1;

	if (!host_self) return 1;
	pthread_mutex_lock(&host_mu);
	stop = host_self->stop;
	pthread_mutex_unlock(&host_mu);
	return stop;
}
void fki_thread_wait(const volatile unsigned long *flag)
{
	if (!host_self) return;
	pthread_mutex_lock(&host_mu);
	while (!__atomic_load_n(flag, __ATOMIC_SEQ_CST) && !host_self->stop) {
		__atomic_add_fetch(&host_worker_parked, 1, __ATOMIC_RELAXED);
		pthread_cond_wait(&host_cv, &host_mu);
	}
	pthread_mutex_unlock(&host_mu);
}
void fki_thread_wake(void *thread)
{
	__atomic_add_fetch(&host_wakes, 1, __ATOMIC_RELAXED);
	pthread_mutex_lock(&host_mu);
	pthread_cond_broadcast(&host_cv);
	pthread_mutex_unlock(&host_mu);
}
static void host_xpd_sleep(unsigned int min_us, unsigned int max_us, int kind)
{
	unsigned long seq;

	pthread_mutex_lock(&host_mu);
	seq = ++host_xpd_sleep_seq;
	host_xpd_sleep_min = min_us;
	host_xpd_sleep_max = max_us;
	host_xpd_sleep_kind = kind;
	pthread_cond_broadcast(&host_cv);
	while (!host_self->stop && host_xpd_release_seq < seq)
		pthread_cond_wait(&host_cv, &host_mu);
	pthread_mutex_unlock(&host_mu);
}
static int xpd_wait_sleep(struct host_thread *h, unsigned long seq, unsigned int *min_us, unsigned int *max_us, int *kind)
{
	int ok;

	pthread_mutex_lock(&host_mu);
	while (host_xpd_sleep_seq < seq && !h->done)
		pthread_cond_wait(&host_cv, &host_mu);
	ok = host_xpd_sleep_seq >= seq;
	if (ok) {
		*min_us = host_xpd_sleep_min;
		*max_us = host_xpd_sleep_max;
		*kind = host_xpd_sleep_kind;
	}
	pthread_mutex_unlock(&host_mu);
	return ok;
}
static void xpd_release_sleep(void)
{
	pthread_mutex_lock(&host_mu);
	if (host_xpd_release_seq < host_xpd_sleep_seq)
		host_xpd_release_seq = host_xpd_sleep_seq;
	pthread_cond_broadcast(&host_cv);
	pthread_mutex_unlock(&host_mu);
}
void fki_msleep(unsigned int ms)
{
	int step;

	if (!host_self) return;
	if (host_self->fn == xpd_drain_fn) {
		host_xpd_sleep(ms, ms, XPD_SLEEP_MS);
		return;
	}
	__atomic_add_fetch(&host_worker_slept, ms, __ATOMIC_RELAXED);
	if ((int)ms > host_msleep_largest) host_msleep_largest = (int)ms;
	step = __atomic_add_fetch(&host_msleep_steps, 1, __ATOMIC_RELAXED);
	if (step == __atomic_load_n(&host_msleep_stop_after, __ATOMIC_RELAXED)) {
		pthread_mutex_lock(&host_mu);
		while (!host_self->stop)
			pthread_cond_wait(&host_cv, &host_mu);
		pthread_mutex_unlock(&host_mu);
	}
}
void fki_usleep(unsigned int min_us, unsigned int max_us)
{
	if (host_self && host_self->fn == xpd_drain_fn)
		host_xpd_sleep(min_us, max_us, XPD_SLEEP_US);
}
/*
 * A host file is 1 MB long when opened. Read past that (what was appended after the load, as input_in's records are):
 * host_in, or host_in_err when it is not 0. fki_file_sync counts it begun in host_syncs at entry, waits when
 * host_sync_hold is set until host_sync_released names its number, sleeps host_sync_ms, answers host_sync, and counts
 * it done in host_syncs_done. host_closed_syncing: the disk's file was closed with a sync still running.
 * host_in_fki says whether this thread is inside fki_enter(); fki_file_sync is FKI's call for there, fki_file_sync_task a host thread's.
 */
static const void *host_in; static unsigned long host_in_len; static long host_in_err, host_sync;
static int host_syncs, host_syncs_done, host_sync_ms, host_sync_running, host_sync_hold, host_sync_released, host_closed_syncing;
void *fki_file_open(const char *path, int writable, fki_u64 *size) { if (size) *size = 1 << 20; return host_files ? &host_files : 0; }
long fki_file_rw(void *file, int write, void *buf, unsigned long len, fki_u64 off)
{
	if (write || off < 1 << 20) return -9;
	if (host_in_err) return host_in_err;
	off -= 1 << 20;
	if (off >= host_in_len) return 0;
	if (len > host_in_len - off) len = host_in_len - off;
	memcpy(buf, (const char *)host_in + off, len);
	return (long)len;
}
long fki_file_rw_direct(void *file, int write, void *kva, unsigned long len, fki_u64 off) { return -22; }	/* (no DRAM of XNU's here) */
static long host_file_sync(void *file, int task)
{
	int n;
	long r;

	if (!file) return -9;
	if (task ? host_in_fki : !host_in_fki) {
		__atomic_add_fetch(&host_ctx_errors, 1, __ATOMIC_RELAXED);
		if (task)
			printf("test: fki_file_sync_task called inside fki_enter(): FKI allows it only from a host thread\n");
		else
			printf("test: fki_file_sync called outside fki_enter() (a host thread): FKI allows it only inside fki_enter(); a host thread uses fki_file_sync_task\n");
		fflush(stdout);
	}
	n = __atomic_add_fetch(&host_syncs, 1, __ATOMIC_SEQ_CST);

	__atomic_store_n(&host_sync_running, 1, __ATOMIC_SEQ_CST);
	if (__atomic_load_n(&host_sync_hold, __ATOMIC_SEQ_CST)) {
		pthread_mutex_lock(&host_mu);
		while (__atomic_load_n(&host_sync_released, __ATOMIC_SEQ_CST) < n)
			pthread_cond_wait(&host_cv, &host_mu);
		pthread_mutex_unlock(&host_mu);
	}
	if (host_sync_ms > 0) {
		struct timespec ts = { host_sync_ms / 1000, (host_sync_ms % 1000) * 1000000L };

		nanosleep(&ts, 0);
	}
	r = host_sync;
	__atomic_store_n(&host_sync_running, 0, __ATOMIC_SEQ_CST);
	__atomic_add_fetch(&host_syncs_done, 1, __ATOMIC_SEQ_CST);
	return r;
}
long fki_file_sync(void *file) { return host_file_sync(file, 0); }
long fki_file_sync_task(void *file) { return host_file_sync(file, 1); }
long fki_file_pwrite(void *file, const void *buf, unsigned long len, fki_u64 off)
{
	if (host_xpd_run && file && off <= 1ULL << 20 && len <= (1ULL << 20) - off)
		return (long)len;
	return -9;
}
void fki_file_close(void *file)
{
	if (file == dk_file && __atomic_load_n(&host_sync_running, __ATOMIC_SEQ_CST))
		__atomic_store_n(&host_closed_syncing, 1, __ATOMIC_SEQ_CST);
}
long fki_net_send(const void *frame, unsigned long len) { return -19; }
long fki_net_recv(void *buf, unsigned long len) { return 0; }
long fki_hostcall(const void *req, unsigned long len, void *reply, unsigned long max) { return -19; }
/*
 * The host's byte channels, answering as fki_chan.c does (fki.h). A channel's device is open or not (dev), has written
 * in[] (in_len bytes of it not read yet) and has room for what is written to it in out[] (out_len bytes taken so far).
 * A stream is over for the end that was left in it (hup, dev_hup) until that end closes or opens again.
 * host_events: what fki_events() answers next.
 */
static struct host_chan {
	int foreign, dev;		/* the foreign end is open; the device is */
	int hup, dev_hup;		/* the foreign end's stream is over; the device's is */
	int closes;			/* fki_chan_close()'s calls */
	unsigned char in[16], out[8];
	unsigned long in_len, out_len;
} host_chan[FKI_CHANNELS];
static unsigned int host_events;
static void dev_open(unsigned int n, int open)
{
	struct host_chan *c = &host_chan[n];

	if (!open && c->dev && c->foreign && !c->dev_hup) c->hup = 1;
	if (open && !c->dev) c->out_len = 0;	/* an end that opens has nothing to read */
	c->dev = open; c->dev_hup = 0;
}
/* The device's write: 1 when it went (the foreign end is open, and has left the stream before this one) */
static int dev_writes(unsigned int n, const char *bytes)
{
	struct host_chan *c = &host_chan[n];

	if (!c->dev || !c->foreign || c->hup || c->dev_hup) return 0;
	c->in_len = strlen(bytes); memcpy(c->in, bytes, c->in_len);
	return 1;
}
static void foreign_left(struct host_chan *c) { if (c->dev && !c->hup) c->dev_hup = 1; c->hup = 0; }
int fki_chan_open(unsigned int n)
{
	if (n >= FKI_CHANNELS) return -19;
	if (host_chan[n].foreign) return -16;
	host_chan[n].foreign = 1; host_chan[n].in_len = 0;
	return 0;
}
void fki_chan_close(unsigned int n)
{
	if (n >= FKI_CHANNELS) return;
	foreign_left(&host_chan[n]); host_chan[n].foreign = 0; host_chan[n].closes++;
}
int fki_chan_reopen(unsigned int n)
{
	if (n >= FKI_CHANNELS) return -19;
	if (!host_chan[n].foreign) return -9;
	foreign_left(&host_chan[n]); host_chan[n].in_len = 0;
	return 0;
}
long fki_chan_read(unsigned int n, void *buf, unsigned long len)
{
	struct host_chan *c = &host_chan[n < FKI_CHANNELS ? n : 0];

	if (n >= FKI_CHANNELS) return -19;
	if (!c->foreign) return -9;
	if (len > c->in_len) len = c->in_len;
	memcpy(buf, c->in, len); memmove(c->in, c->in + len, c->in_len - len); c->in_len -= len;
	return (long)len;
}
long fki_chan_write(unsigned int n, const void *buf, unsigned long len)
{
	struct host_chan *c = &host_chan[n < FKI_CHANNELS ? n : 0];

	if (n >= FKI_CHANNELS) return -19;
	if (!c->foreign) return -9;
	if (!c->dev || c->hup) return -32;
	if (c->dev_hup) return 0;
	if (len > sizeof(c->out) - c->out_len) len = sizeof(c->out) - c->out_len;
	memcpy(c->out + c->out_len, buf, len); c->out_len += len;
	return (long)len;
}
unsigned int fki_chan_state(unsigned int n, unsigned long *in, unsigned long *out)
{
	struct host_chan *c = &host_chan[n < FKI_CHANNELS ? n : 0];

	*in = *out = 0;
	if (n >= FKI_CHANNELS || !c->foreign) return 0;
	*in = c->in_len;
	if (c->dev && !c->hup && !c->dev_hup) *out = sizeof(c->out) - c->out_len;
	return (c->dev ? FKI_CHAN_OPEN : 0) | (c->hup ? FKI_CHAN_HUP : 0);
}
unsigned int fki_events(void) { unsigned int e = host_events; host_events = 0; return e; }
int fki_contig_alloc(unsigned long size, struct fki_region *r) { asked = size; return -12; }
void fki_contig_free(struct fki_region *r) {}
int fki_window_l1(unsigned long va, unsigned long long **l1_va, fki_u64 *l1_pa) { return -95; }
void fki_window_set(unsigned long long *slot, fki_u64 desc) {}
static unsigned host_page_shift = 12;
unsigned fki_page_shift(void) { return host_page_shift; }
int fki_window_l2(unsigned long va, unsigned long long **l2_va, fki_u64 *l2_pa) { return -95; }
int fki_window_l2_set(unsigned long va, fki_u64 desc) { return -95; }
int fki_window_l2_adopt(unsigned long va, unsigned long long *new_l2_va, fki_u64 new_desc, unsigned lo, unsigned hi,
			fki_u64 *old_desc) { return -95; }
void fki_window_l2_restore(unsigned long va, unsigned long long *cur_l2_va, fki_u64 old_desc, unsigned lo, unsigned hi) {}
int fki_kmem_alloc(unsigned long size, unsigned long high_va, fki_u64 pa_base, struct fki_region *r) { asked = size; return -12; }
int fki_kmem_alias(struct fki_region *r, unsigned long va, unsigned long size) { return -95; }
void fki_kmem_free(struct fki_region *r) {}
int fki_high_map(unsigned long va, fki_u64 xpa, unsigned long size, int prot) { return -95; }
void fki_high_unmap(unsigned long va, unsigned long size) {}
void fki_high_flush(void) {}
int fki_high_txn_begin(unsigned long va, unsigned long size, void **handle_out) { *handle_out = 0; return -95; }
void fki_high_txn_restore(void *txn) {}
void fki_high_txn_end(void *txn) {}
int fki_high_read_u64x2(unsigned long va, fki_u64 *out0, fki_u64 *out1) { return -14; }
void *fki_as_create(void) { return 0; }
void fki_as_destroy(void *as) {}
int fki_as_map(void *as, unsigned long va, fki_u64 xpa, unsigned long size, int prot) { return -95; }
void fki_as_unmap(void *as, unsigned long va, unsigned long size) {}
void fki_as_flush(void *as) {}
void *fki_utcb_create(void *as) { return 0; }
void fki_utcb_destroy(void *utcb) {}
int fki_utcb_set_as(void *utcb, void *as) { return -95; }
int fki_utcb_set_pac(void *utcb, const struct fki_pac_keys *keys) { return -95; }
int fki_utcb_run(void *utcb, struct fki_utcb_regs *regs, struct fki_utcb_stop *stop) { return -95; }
int fki_utcb_resume(void *utcb, struct fki_utcb_regs *regs, struct fki_utcb_stop *stop) { return -38; }
int fki_utcb_sync_regs(void *utcb, struct fki_utcb_regs *regs) { return -38; }
int fki_utcb_fpu_read(void *utcb, void *buf, unsigned long len) { return -95; }
int fki_utcb_fpu_write(void *utcb, const void *buf, unsigned long len) { return -95; }

/* ---- world.S ---- */
static void (*in_run)(void);		/* a case's: XNU's calls into the host while it runs, before the one that ends the run */
long xnu_world_call(unsigned long fn, unsigned long arg)
{
	int was = host_in_fki;
	long r;

	host_in_fki = 1;
	entered.fn = fn; entered.arg = arg; entered.calls++;
	if (in_run) in_run();
	stop_state |= STOP_COMMIT;	/* a call that ends the run commits the stop: by the compare-and-swap, here */
	r = xnu_hook(LINUX64_CALL_HALT, 0, 0);
	host_in_fki = was;
	return r;
}
long xnu_world_call_el0(unsigned long fn, unsigned long arg) { return xnu_world_call(fn, arg); }
void xnu_world_upcall(void) {}
void xnu_world_upcall_el0(void) {}
void xnu_world_fault_abort(void) {}
void xnu_fault_tramp(void) {}

/* one of XNU's CPUs makes the call: inside fki_enter() */
static long xnu_call(unsigned long call, unsigned long a1, unsigned long a2)
{
	int was = host_in_fki;
	long r;

	host_in_fki = 1;
	r = xnu_hook_body(call, a1, a2);
	host_in_fki = was;
	return r;
}

/* ---- images: file offset = address - KV ---- */
#define KV 0xfffffff007004000ULL	/* where a kernel is linked */
#define PG 0x4000UL
static unsigned char file[8 * PG];	/* the image being made */
static struct mh64 *mh;			/* its Mach-O header being filled, and where that header's next load command goes */
static unsigned char *lc;
static struct symtab_lc *st;

static void header(unsigned long off, u32_t filetype)
{
	mh = (void *)(file + off); lc = (void *)(mh + 1);
	mh->magic = MH_MAGIC_64; mh->cputype = 0x0100000c; mh->filetype = filetype;
}
static void *cmd(u32_t c, u32_t size)
{
	struct lc *l = (void *)lc;

	l->cmd = c; l->cmdsize = size; lc += size; mh->ncmds++; mh->sizeofcmds += size;
	return l;
}
static struct seg64 *seg(const char *name, unsigned long off, unsigned long size, u32_t prot)
{
	struct seg64 *s = cmd(LC_SEGMENT_64, sizeof(*s));

	strncpy(s->segname, name, 16); s->vmaddr = KV + off; s->vmsize = s->filesize = size; s->fileoff = off;
	s->maxprot = s->initprot = prot;
	return s;
}
static void sect(struct seg64 *s, const char *name, u64_t addr, u64_t size, u32_t flags)	/* right after its segment */
{
	struct sect64 *c = (void *)lc;

	strncpy(c->sectname, name, 16); memcpy(c->segname, s->segname, 16); c->addr = addr; c->size = size; c->flags = flags;
	lc += sizeof(*c); s->cmdsize += sizeof(*c); s->nsects++; mh->sizeofcmds += sizeof(*c);
}
static void entry(const char *id, unsigned long off)
{
	struct fileset_entry_lc *e = cmd(LC_FILESET_ENTRY, sizeof(*e) + 32);

	e->vmaddr = KV + off; e->fileoff = off; e->entry_id = sizeof(*e); strcpy((char *)(e + 1), id);
}
static void symtab(unsigned long off)	/* the symbols at off, their names 1 KB later */
{
	st = cmd(LC_SYMTAB, sizeof(*st)); st->symoff = off; st->stroff = off + 0x400; st->strsize = 1;
}
static void sym(const char *name, u64_t value)
{
	struct nlist64 *n = (struct nlist64 *)(file + st->symoff) + st->nsyms++;

	n->n_strx = st->strsize; n->n_type = 0x0f; n->n_sect = 1; n->n_value = value;	/* N_SECT | N_EXT */
	strcpy((char *)file + st->stroff + st->strsize, name); st->strsize += strlen(name) + 1;
}

/*
 * A bare kernel as xnu.ko boots one in mode 2: __TEXT (the header, __thread_starts at ts_addr, code), __DATA (the
 * linux64_* variables, and three pointers to rebase: a chain of two, and one in the image's last 8 bytes) and its symbols.
 * fixup: the first threaded fixup's offset. Installed as the default image.
 */
#define FIXUP (2 * PG + 0x100)
#define EVENTS (2 * PG + 32)		/* linux64_host_events */
#define PENDING (2 * PG + 0x400)	/* linux64_ipi_pending[LINUX64_CPU_SLOTS] */
#define TARGET (KV + PG)
static void kernel(u64_t ts_addr, u32_t fixup)
{
	const u64_t ptr = 0xffULL << 43 | (TARGET & 0x7ffffffffffULL);	/* a rebase of TARGET, the chain's last */
	const u32_t ts[4] = { 0, fixup, 3 * PG - 8, 0xffffffff };	/* 4-byte stride; the fixups; the end */
	struct seg64 *text;

	header(0, 2);	/* MH_EXECUTE */
	text = seg("__TEXT", 0, 2 * PG, 5);
	sect(text, "__text", KV + PG, PG, S_ATTR_PURE_INSTRUCTIONS);
	sect(text, "__thread_starts", ts_addr, sizeof(ts), 0);
	seg("__DATA", 2 * PG, PG, 3);
	symtab(3 * PG);
	sym("_arm_init", TARGET);
	sym("_linux64_abi_version", KV + PG + 0x100);
	sym("_linux64_hook", KV + 2 * PG);
	sym("_linux64_slide", KV + 2 * PG + 8);
	sym("_linux64_host_abi_version", KV + 2 * PG + 16);
	sym("_linux64_el0", KV + 2 * PG + 24);
	sym("_linux64_el0_caps", KV + 2 * PG + 28);
	sym("_linux64_host_events", KV + EVENTS);
	sym("_linux64_ipi_pending", KV + PENDING);
	memcpy(file + 0x1000, ts, sizeof(ts));
	*(u32_t *)(file + PG + 0x100) = LINUX64_ABI_VERSION;
	*(u64_t *)(file + FIXUP) = ptr | 2ULL << 51;	/* the next one two strides on */
	*(u64_t *)(file + FIXUP + 8) = *(u64_t *)(file + 3 * PG - 8) = ptr;
	firmware[0].name = image; firmware[0].data = file; firmware[0].size = st->stroff + st->strsize;
}

/*
 * A kernel collection: the kernel's entry (only its symbol table matters here) and com.apple.kec.corecrypto's, whose
 * text reads an ID register three times. Returns the file's size.
 */
static unsigned long collection(void)
{
	header(0, MH_FILESET);
	seg("__TEXT", 0, 3 * PG, 5);
	seg("__TEXT_EXEC", 3 * PG, PG, 5);
	entry("com.apple.kernel", PG);
	entry("com.apple.kec.corecrypto", 2 * PG);
	header(2 * PG, 11);	/* MH_KEXT_BUNDLE */
	sect(seg("__TEXT_EXEC", 3 * PG, PG, 5), "__text", KV + 3 * PG, PG, S_ATTR_PURE_INSTRUCTIONS);
	for (int i = 0; i < 3; i++)
		*(u32_t *)(file + 3 * PG + 16 + 4 * i) = 0xd5380600 + i;	/* mrs x<i>, ID_AA64ISAR0_EL1 */
	header(PG, 2);
	symtab(4 * PG);
	sym("_arm_init", KV + 3 * PG);
	return st->stroff + st->strsize;
}

/* ---- what XNU is handed, read back with reader.c ---- */
static int bad;
#define CK(ok, ...) do { if (!(ok)) { printf("test: "); printf(__VA_ARGS__); printf("\n"); bad = 1; } } while (0)
#define X(v) ((unsigned long long)(v))

/* what a case asked for, in XNU's terms; as it stands, the module's defaults on the default host */
static struct {
	int cpus; unsigned long ecpus;
	const char *model, *soc, *gpu, *root_uuid, *boot_uuid, *preboot_uuid, *args;
	int fb_w, fb_h, vm16k, md0;	/* md0: the root is a RAM disk or a host disk (rd=md0) */
	const char *serial, *dram_type, *dram_vendor, *disk_medium;
	unsigned long ecid;
} want = { 1, 0, "VirtualMac2,1", "Apple Virtual", 0, 0, 0, 0, 0, 1280, 800, 1, 0 };

static const struct xr_node *dt_root;
static const struct xr_node *at(const char *path)
{
	const struct xr_node *n = xr_lookup(dt_root, path);

	CK(n, "the device tree has no %s", path);
	return n;
}
/* a property that is there once, len bytes long (0: of any length) */
static const struct xr_prop *prop(const struct xr_node *n, const char *path, const char *name, unsigned len)
{
	const struct xr_prop *p = xr_prop(n, name);

	if (!n) return 0;
	CK(xr_prop_count(n, name) == 1, "%s has %u properties \"%s\", not one", path, xr_prop_count(n, name), name);
	if (p && len) CK(p->len == len, "%s \"%s\" is %u bytes, its reader takes %u", path, name, p->len, len);
	return p && (!len || p->len == len) ? p : 0;
}
static void str(const struct xr_node *n, const char *path, const char *name, const char *is)
{
	const struct xr_prop *p = prop(n, path, name, 0);

	if (p) CK(xr_str_eq(p, is), "%s \"%s\" is not the string \"%s\" with its terminator (%u bytes: \"%.*s\")", path, name, is, p->len,
	    (int)p->len, p->val);
}
static void u32(const struct xr_node *n, const char *path, const char *name, uint32_t is)
{
	const struct xr_prop *p = prop(n, path, name, 4);

	if (p) CK(xr_u32(p, 0) == is, "%s \"%s\" is %#x, not %#x", path, name, xr_u32(p, 0), is);
}
static void u64(const struct xr_node *n, const char *path, const char *name, uint64_t is)
{
	const struct xr_prop *p = prop(n, path, name, 8);

	if (p) CK(xr_u64(p, 0) == is, "%s \"%s\" is %#llx, not %#llx", path, name, X(xr_u64(p, 0)), X(is));
}
static void none(const struct xr_node *n, const char *path, const char *name)
{
	if (n) CK(!xr_prop(n, name), "%s has a \"%s\" nobody asked for", path, name);
}
/* XNU finds a property by its name and a child by its "name": every node has one, and no two of either are alike */
static void nodes(const struct xr_node *n, const char *path)
{
	char sub[300];

	CK(xr_name(n), "%s: no \"name\" that is a string", path);
	for (unsigned i = 0; i < n->nprops; i++)
		for (unsigned j = 0; j < i; j++)
			CK(strcmp(n->props[i].name, n->props[j].name), "%s: two properties \"%s\"", path, n->props[i].name);
	for (const struct xr_node *c = n->child; c; c = c->next) {
		for (const struct xr_node *d = n->child; d != c; d = d->next)
			CK(!xr_name(c) || !xr_name(d) || strcmp(xr_name(c), xr_name(d)), "%s: two children \"%s\"", path, xr_name(c));
		snprintf(sub, sizeof(sub), "%s/%s", n->parent ? path : "", xr_name(c) ? xr_name(c) : "?");
		nodes(c, sub);
	}
}
/* a UUID as uuid_parse takes one (kern.bootuuid, kern.apfsprebootuuid) */
static int is_uuid(const char *s)
{
	if (strlen(s) != 36) return 0;
	for (int i = 0; i < 36; i++)
		if (i == 8 || i == 13 || i == 18 || i == 23 ? s[i] != '-' : !strchr("0123456789abcdefABCDEF", s[i])) return 0;
	return 1;
}

/* what lies after the image in XNU's memory: each inside it, below topOfKernelData (XNU's own pages start there), none over another */
static struct { const char *what; uint64_t pa, len; } placed[8];
static unsigned nplaced;
static int place(const char *what, uint64_t pa, uint64_t len, uint64_t lo, uint64_t hi)
{
	int ok = pa >= lo && pa <= hi && len <= hi - pa;

	CK(ok, "%s (%#llx, %#llx bytes) is not between the image's end and topOfKernelData (%#llx to %#llx)", what, X(pa), X(len), X(lo), X(hi));
	for (unsigned i = 0; i < nplaced; i++)
		CK(pa + len <= placed[i].pa || placed[i].pa + placed[i].len <= pa, "%s lies over %s", what, placed[i].what);
	placed[nplaced].what = what; placed[nplaced].pa = pa; placed[nplaced++].len = len;
	return ok;
}

/* a boot-arg on the command line, as XNU finds it: its value, or (is == 0) not there; the user's own, which come last, before the built-in */
static void arg(const char *line, const char *name, const char *is)
{
	char v[1024], own[1024];
	int found = xr_bootarg(line, name, v, sizeof(v));

	if (want.args && xr_bootarg(want.args, name, own, sizeof(own))) is = own;
	if (!is) CK(!found, "the command line has %s=%s, which nobody asked for", name, v);
	else CK(found && !strcmp(v, is), "the command line's %s is %s, not %s", name, found ? v : "not there", is);
}

/*
 * Everything XNU is handed at arm_init: the boot arguments at entered.arg, the device tree and the boot data they point
 * to, in the region (region.va, region.size) whose first image_end bytes are the image. Each line it prints is one
 * thing a reader in XNU (named in the comment) would not find as it expects it.
 */
static int boot_data(uint64_t image_end)
{
	const unsigned char *ba = (const unsigned char *)entered.arg, *virt = region.va, *dt;
	const uint64_t size = region.size;
	uint64_t phys, top, lo, fb;
	const struct xr_node *n, *c;
	const struct xr_prop *p;
	const char *line;
	char err[400], path[64];
	uint32_t dtlen;
	int i;

	bad = 0; nplaced = 0;
	CK(ba >= virt + image_end && ba + XR_BA_SIZE <= virt + size, "the boot arguments are not after the image, in the region");
	if (bad) return 1;

	/* boot_args (pexpert/pexpert/arm64/boot.h), as arm_init and arm_vm_init take them */
	CK(xr_ba16(ba, XR_BA_REVISION) == 2 && xr_ba16(ba, XR_BA_VERSION) == 2,
	    "boot_args Revision %u Version %u, not kBootArgsRevision2 and kBootArgsVersion2", xr_ba16(ba, XR_BA_REVISION), xr_ba16(ba, XR_BA_VERSION));
	phys = xr_ba64(ba, XR_BA_PHYSBASE);
	top = xr_ba64(ba, XR_BA_TOPOFKERNELDATA);
	lo = phys + image_end;
	CK(xr_ba64(ba, XR_BA_VIRTBASE) == (uint64_t)virt, "virtBase %#llx is not the region's address %p", X(xr_ba64(ba, XR_BA_VIRTBASE)), virt);
	CK(phys && !(phys & 0x3fff), "physBase %#llx is not on a 16 KB page", X(phys));
	CK(xr_ba64(ba, XR_BA_MEMSIZE) == size, "memSize %#llx is not the region's size %#llx", X(xr_ba64(ba, XR_BA_MEMSIZE)), X(size));
	CK(!xr_ba64(ba, XR_BA_MEMSIZEACTUAL) || xr_ba64(ba, XR_BA_MEMSIZEACTUAL) == size, "memSizeActual %#llx is not the region's size",
	    X(xr_ba64(ba, XR_BA_MEMSIZEACTUAL)));
	/* arm_vm_init: mem_size = ((gPhysBase + memSize) & ~PAGE_MASK) - gPhysBase, and a panic when it reaches half of the kernel's window */
	CK(((phys + size) & ~0xfffULL) - phys < (0xfffffffbffffffffULL - 0xffffffe000000000ULL) / 2,
	    "memSize %#llx: XNU's arm_vm_init panics (\"Unsupported memory configuration\") from "
	    "(VM_MAX_KERNEL_ADDRESS - VM_MIN_KERNEL_ADDRESS) / 2 = %#llx", X(size), X((0xfffffffbffffffffULL - 0xffffffe000000000ULL) / 2));
	CK(top > lo && top <= phys + size && !(top & 0x3fff), "topOfKernelData %#llx is not a 16 KB page after the image (%#llx), in the memory (to %#llx)",
	    X(top), X(lo), X(phys + size));
	CK(!xr_ba64(ba, XR_BA_BOOTFLAGS), "bootFlags %#llx (bit 0 is a dark boot)", X(xr_ba64(ba, XR_BA_BOOTFLAGS)));
	if (bad) return 1;
	place("boot_args", phys + (ba - virt), XR_BA_SIZE, lo, top);

	/* the device tree: deviceTreeP is its kernel virtual address (PE_init_platform hands it to SecureDTInit as it is) */
	dt = (const unsigned char *)xr_ba64(ba, XR_BA_DEVICETREEP);
	dtlen = xr_ba32(ba, XR_BA_DEVICETREELENGTH);
	if (!place("the device tree", phys + (dt - virt), dtlen, lo, top)) return 1;
	if (!(dt_root = xr_dt_parse(dt, dtlen, err, sizeof(err)))) { printf("test: the device tree: %s\n", err); return 1; }
	nodes(dt_root, "/");

	/* /: IODTPlatformExpert's names; SecureDTFindEntry("name", "device-tree") (PE_init_platform) */
	CK(xr_find(dt_root, "name", "device-tree") == dt_root, "the first node named \"device-tree\" is not the root");
	str(dt_root, "/", "model", want.model);
	if (want.serial) str(dt_root, "/", "serial-number", want.serial); else none(dt_root, "/", "serial-number");
	if ((p = prop(dt_root, "/", "compatible", 0))) {	/* a list of strings: the platform's, then the model's */
		static const char own[] = "xnulinux,linux64";
		int listed = want.model[0] && strcmp(want.model, "xnulinux");
		unsigned long len = sizeof(own) + (listed ? strlen(want.model) + 1 : 0);

		CK(p->len == len && !memcmp(p->val, own, sizeof(own)) && (!listed || !strcmp((const char *)p->val + sizeof(own), want.model)),
		    "/ \"compatible\" (%u bytes) is not \"%s\"%s%s, each with its terminator", p->len, own, listed ? " then " : "", listed ? want.model : "");
	}

	/* /chosen */
	n = at("/chosen");
	u64(n, "/chosen", "dram-base", phys);		/* arm_init: gDramBase, 8 bytes */
	u64(n, "/chosen", "dram-size", size);
	if (want.dram_type) str(n, "/chosen", "dram-type", want.dram_type); else none(n, "/chosen", "dram-type");
	if (want.dram_vendor) str(n, "/chosen", "dram-vendor", want.dram_vendor); else none(n, "/chosen", "dram-vendor");
	if (want.disk_medium) str(n, "/chosen", "disk-medium-type", want.disk_medium); else none(n, "/chosen", "disk-medium-type");
	if ((p = prop(n, "/chosen", "random-seed", 0))) {	/* bootseed_init asks PE_get_random_seed for 256 bytes, and all zero is no seed */
		for (i = 0; i < (int)p->len && !p->val[i]; i++) ;
		CK(p->len >= 256 && i < (int)p->len, "/chosen \"random-seed\": %u bytes%s; XNU's bootseed_init panics on fewer than 256, or on zeros", p->len,
		    i < (int)p->len ? "" : ", all zero");
	}
	CK(xr_is_str(prop(n, "/chosen", "firmware-version", 0)), "/chosen \"firmware-version\" is not a string");	/* PE_init_platform: iBoot_version */
	u32(n, "/chosen", "debug-enabled", 1);		/* PE_init_platform */
	prop(n, "/chosen", "boot-manifest-hash", 48);	/* IOGetBootManifestHash: a SHA-384 */
	if ((p = prop(n, "/chosen", "nvram-bank-size", 4))) {	/* IODTNVRAM: the bank's size, and that many bytes of image */
		const struct xr_prop *d = prop(n, "/chosen", "nvram-proxy-data", 0);

		CK(xr_u32(p, 0) && d && d->len >= xr_u32(p, 0), "/chosen \"nvram-proxy-data\" is %u bytes, \"nvram-bank-size\" %u", d ? d->len : 0, xr_u32(p, 0));
	}
	u32(n, "/chosen", "nvram-bank-count", 1);
	u32(n, "/chosen", "nvram-current-bank", 0);
	str(n, "/chosen", "crypto-hash-method", "sha2-384");
	prop(n, "/chosen", "chip-id", 4);		/* IOPlatformExpertDevice::generatePlatformUUID: 4 and 8 bytes */
	u64(n, "/chosen", "unique-chip-id", want.ecid ? want.ecid : 0x584e554c4e58);	/* ecid=0: the platform's own */
	prop(n, "/chosen", "board-id", 4);
	prop(n, "/chosen", "chip-epoch", 4);
	prop(n, "/chosen", "security-domain", 4);
	u32(n, "/chosen", "certificate-production-status", 0);	/* ml_device_is_prod_fused: 4 bytes */
	prop(n, "/chosen", "certificate-security-mode", 4);
	u32(n, "/chosen", "effective-production-status-ap", 0);	/* cpu_machine_idle_init: 4 bytes */
	prop(n, "/chosen", "effective-security-mode-ap", 4);
	prop(n, "/chosen", "mix-n-match-prevention-status", 4);
	if (want.root_uuid) {	/* IOFindBSDRoot: OSUnserializeXML of the value, a matching dictionary */
		snprintf(err, sizeof(err), "<dict><key>IOProviderClass</key><string>IOMedia</string><key>IOPropertyMatch</key>"
		    "<dict><key>UUID</key><string>%s</string></dict></dict>", want.root_uuid);
		str(n, "/chosen", "root-matching", err);
	} else none(n, "/chosen", "root-matching");
	for (i = 0; i < 2; i++) {	/* IOGetBootUUID, IOGetApfsPrebootUUID: at most a uuid_string_t (37 bytes), then uuid_parse */
		const char *name = i ? "apfs-preboot-uuid" : "boot-uuid", *is = i ? want.preboot_uuid : want.boot_uuid;

		if (!is) { none(n, "/chosen", name); continue; }
		str(n, "/chosen", name, is);
		if ((p = xr_prop(n, name)))
			CK(p->len <= 37 && xr_is_str(p) && is_uuid((const char *)p->val),
			    "/chosen \"%s\" (%u bytes) is not a UUID in a uuid_string_t: XNU does not take it", name, p->len);
	}

	/* /chosen/memory-map: the RAM disk (IOFindBSDRoot) and the static trust cache (load_static_trust_cache) */
	n = at("/chosen/memory-map");
	if (firmware[1].name && firmware[1].size) {
		if ((p = prop(n, "/chosen/memory-map", "RAMDisk", 16)) && place("the RAM disk", xr_u64(p, 0), xr_u64(p, 1), lo, top)) {
			/* mdevadd(-1, ml_static_ptovirt(base) >> 12, size >> 12, 0): the device is whole 4 KB pages */
			CK(!(xr_u64(p, 0) & 0xfff), "the RAM disk's address %#llx is not on a 4 KB page: md0 starts before it", X(xr_u64(p, 0)));
			CK(xr_u64(p, 1) >> 12 << 12 >= firmware[1].size,
			    "the RAM disk is %#lx bytes, md0 as XNU makes it from \"RAMDisk\" (size >> 12 pages) %#llx: its end is cut off", firmware[1].size,
			    X(xr_u64(p, 1) >> 12 << 12));
			CK(!memcmp(virt + (xr_u64(p, 0) - phys), firmware[1].data, firmware[1].size), "the RAM disk in XNU's memory is not the file");
		}
	} else none(n, "/chosen/memory-map", "RAMDisk");
	if (firmware[2].name && firmware[2].size) {
		if ((p = prop(n, "/chosen/memory-map", "TrustCache", 16)) && place("the trust cache", xr_u64(p, 0), xr_u64(p, 1), lo, top)) {
			const unsigned char *seg = virt + (xr_u64(p, 0) - phys);	/* trust_cache_offsets_t { num_caches, offsets[] }, then the modules */
			uint64_t len = xr_u64(p, 1);

			CK(len >= 8 && xr_ba32(seg, 0) == 1 && xr_ba32(seg, 4) >= 8 && xr_ba32(seg, 4) <= len && len - xr_ba32(seg, 4) >= firmware[2].size &&
			    !memcmp(seg + xr_ba32(seg, 4), firmware[2].data, firmware[2].size),
			    "the trust cache segment (%#llx bytes: %u caches, the first at %#x) does not hold the file's %#lx bytes as its one module",
			    X(len), len >= 8 ? xr_ba32(seg, 0) : 0, len >= 8 ? xr_ba32(seg, 4) : 0, firmware[2].size);
		}
	} else none(n, "/chosen/memory-map", "TrustCache");
	at("/chosen/manifest-properties");
	n = at("/chosen/asmb");		/* csr_bootstrap: _csr_get_dt_uint64 and _csr_get_dt_bool panic on another size */
	prop(n, "/chosen/asmb", "lp-sip0", 8);
	prop(n, "/chosen/asmb", "lp-sip1", 4);

	/* /cpus: ml_parse_cpu_topology, pe_identify_machine, kexts/XnuCPU */
	n = at("/cpus");
	if (n) {
		unsigned running = 0, slots[256] = { 0 };

		CK((int)n->nchildren == want.cpus && want.cpus <= 32, "/cpus has %u CPUs, not %d (XNU's tables hold 32)", n->nchildren, want.cpus);
		for (c = n->child, i = 0; c; c = c->next, i++) {
			uint32_t reg = (uint32_t)((host_mpidr ? host_mpidr(i) : (fki_u64)i) & 0xffff);

			snprintf(path, sizeof(path), "/cpus/cpu%d", i);
			str(c, path, "name", path + 6);
			str(c, path, "compatible", "xnulinux,cpu");	/* XnuCPU's IONameMatch */
			str(c, path, "state", i ? "waiting" : "running");	/* ml_is_boot_cpu: one boot CPU */
			running += xr_str_eq(xr_prop(c, "state"), "running");
			u32(c, path, "reg", reg);			/* its MPIDR's Aff1:Aff0: ml_get_cpu_number; XnuCPU reads 4 bytes */
			CK(!slots[(reg & 0xf) | (reg >> 4 & 0xf0)]++, "%s: its slot in XNU's per-CPU arrays (LINUX64_CPU_SLOT) is another CPU's too", path);
			u64(c, path, "timebase-frequency", host_hz);	/* pe_identify_machine: 8 bytes, or 4 */
			u32(c, path, "cluster-type", want.ecpus >> i & 1 ? 'E' : 'P');
			p = xr_prop(c, "device_type");
			CK(!p || !xr_str_eq(p, "cpu"), "%s: device_type \"cpu\" is Apple's CPU driver's", path);
		}
		CK(running == 1, "%u CPUs are \"running\": ml_parse_cpu_topology wants one boot CPU", running);
	}

	/* /defaults (IODeviceTreeAlloc, the TUNABLE_DTs), /options (IODTNVRAM), /product (PE_init_platform, hw.optional's brand string) */
	at("/defaults");
	at("/options");
	n = at("/product");
	CK(xr_find(dt_root, "name", "product") == n, "the first node named \"product\" is not /product");
	str(n, "/product", "unique-model", want.model);
	str(n, "/product", "sub-product-type", want.model);
	CK(xr_is_str(prop(n, "/product", "product-name", 0)), "/product \"product-name\" is not a string");
	u32(n, "/product", "udid-version", 2);
	if (want.soc) str(n, "/product", "product-soc-name", want.soc); else none(n, "/product", "product-soc-name");
	/* /sgx: kexts/XnuCpuMetal matches "xnulinux,gpu" and takes a "model" of up to 64 bytes with its terminator */
	n = at("/sgx");
	str(n, "/sgx", "compatible", "xnulinux,gpu");
	if (want.gpu) {
		str(n, "/sgx", "model", want.gpu);
		CK(strlen(want.gpu) < 64, "/sgx \"model\" is %lu bytes: XnuCpuMetal takes 64 at most, and names the GPU itself otherwise", strlen(want.gpu) + 1);
	} else none(n, "/sgx", "model");
	/* /arm-io: pe_arm_get_soc_base_phys (the first node of that name; device_type a string; ranges' second cell the SoC's base, not 0) */
	n = at("/arm-io");
	CK(xr_find(dt_root, "name", "arm-io") == n, "the first node named \"arm-io\" is not /arm-io");
	CK(xr_is_str(p = prop(n, "/arm-io", "device_type", 0)) && p->len <= 32, "/arm-io \"device_type\" is not a string of 32 bytes at most");
	if ((p = prop(n, "/arm-io", "ranges", 0)))
		CK(p->len >= 16 && !(p->len & 7) && xr_u64(p, 1), "/arm-io \"ranges\" (%u bytes): no 64-bit cells with a SoC base that is not 0", p->len);

	/* Video (PE_init_platform, kexts/XnuDisplay) and /arm-io/gpu, the display's node */
	fb = xr_ba64(ba, XR_BA_V_BASEADDR);
	c = n ? xr_lookup(n, "gpu") : 0;
	if (want.fb_w > 0 && want.fb_h > 0) {
		const uint64_t bytes = (uint64_t)want.fb_w * want.fb_h * 4;

		CK(xr_ba64(ba, XR_BA_V_WIDTH) == (uint64_t)want.fb_w && xr_ba64(ba, XR_BA_V_HEIGHT) == (uint64_t)want.fb_h &&
		    xr_ba64(ba, XR_BA_V_ROWBYTES) == (uint64_t)want.fb_w * 4 && xr_ba64(ba, XR_BA_V_DEPTH) == 32 && !xr_ba64(ba, XR_BA_V_DISPLAY),
		    "Video is %llu x %llu, %llu bytes a row, depth %#llx, display %llu: not %d x %d at 32 bits", X(xr_ba64(ba, XR_BA_V_WIDTH)),
		    X(xr_ba64(ba, XR_BA_V_HEIGHT)), X(xr_ba64(ba, XR_BA_V_ROWBYTES)), X(xr_ba64(ba, XR_BA_V_DEPTH)), X(xr_ba64(ba, XR_BA_V_DISPLAY)),
		    want.fb_w, want.fb_h);
		if (place("the framebuffer", fb, bytes, lo, top)) {
			const unsigned char *px = virt + (fb - phys);
			uint64_t k;

			CK(!(fb & 0xfff), "the framebuffer's address %#llx is not on a page", X(fb));
			for (k = 0; k < bytes && px[k] == ((k & 3) == 3 ? 0xff : 0); k++) ;
			CK(k == bytes, "the framebuffer is not opaque black at byte %#llx", X(k));
		}
		CK(c && xr_str_eq(xr_prop(c, "compatible"), "paravirtualizedgraphics,gpu"),
		    "no /arm-io/gpu compatible \"paravirtualizedgraphics,gpu\" for the framebuffer");
	} else {
		for (i = XR_BA_V_BASEADDR; i <= XR_BA_V_DEPTH; i += 8) CK(!xr_ba64(ba, i), "no framebuffer was asked for, and Video is not zero at %d", i);
		CK(!c, "no framebuffer was asked for, and there is an /arm-io/gpu");
	}

	/* the command line, as PE_parse_boot_argn reads it */
	line = (const char *)ba + XR_BA_COMMANDLINE;
	CK(memchr(line, 0, XR_BOOT_LINE_LENGTH) != 0, "the command line is not terminated in its %d bytes", XR_BOOT_LINE_LENGTH);
	if (!bad || memchr(line, 0, XR_BOOT_LINE_LENGTH)) {
		arg(line, "-v", "1");
		arg(line, "-noprogress", "1");
		arg(line, "serial", "0");
		arg(line, "startup_debug", "1");
		arg(line, "debug", "0x8");
		arg(line, "linux64_vm16k", want.vm16k ? "1" : 0);	/* arm_init: 16 KB VM pages */
		if (xr_bootarg(line, "vm_compression_limit", err, sizeof(err)))	/* in VM pages */
			CK(strtoull(err, 0, 10) * (want.vm16k ? 16384 : 4096) == 6ULL << 30, "vm_compression_limit=%s is not 6 GB of %d KB pages", err,
			    want.vm16k ? 16 : 4);
		else CK(0, "the command line has no vm_compression_limit");
		arg(line, "rd", want.md0 ? "md0" : 0);			/* IOFindBSDRoot */
		arg(line, "ml-timeout-debug-ack-scale", "100");
		arg(line, "droidvm-timebase-hz", host_hz != 24000000 ? "24000000" : 0);	/* pe_identify_machine: the counter is scaled to 24 MHz */
		if (want.args) {
			unsigned long l = strlen(line), a = strlen(want.args);

			CK(l > a && !strcmp(line + l - a, want.args) && line[l - a - 1] == ' ', "the command line does not end with the bootargs asked for: \"%s\"", line);
		}
	}
	xr_dt_free((struct xr_node *)dt_root); dt_root = 0;
	return bad;
}

/* ---- the cases ---- */

/* insmod: xnu_init() returns `want`; then, unloaded again (or the load having failed), the module holds nothing */
static int insmod(int want, int (*loaded)(void))
{
	int err = xnu_init(), bad = err != want;

	if (bad) printf("test: xnu_init returned %d, not %d\n", err, want);
	if (!err && loaded) bad |= loaded();
	if (!err) xnu_exit();
	if (held) { printf("test: %d regions or firmware files still held\n", held); bad = 1; }
	if (host_ctx_errors) { printf("test: %d FKI calls made from the wrong context\n", host_ctx_errors); bad = 1; }
	return bad;
}

static int rebased(void)
{
	const u64_t *d = (const u64_t *)((const char *)img.region.va + FIXUP), want = TARGET + img.slide;
	int bad = d[0] != want || d[1] != want || d[(PG - 0x100) / 8 - 1] != want;

	if (bad) printf("test: the three pointers are not TARGET's address in the region\n");
	return bad;
}
static int c_defaults(void) { kernel(KV + 0x1000, FIXUP); return insmod(0, rebased); }

/* The boot data build_boot puts after the image (boot args, device tree, RAM disk, trust cache, framebuffer) is in the region */
static int c_ram4(void) { kernel(KV + 0x1000, FIXUP); ram_mb = 4; return insmod(0, 0); }	/* 4 MB of framebuffer by default */
static int c_ramdisk(void)
{
	kernel(KV + 0x1000, FIXUP);
	ramdisk = "rd"; firmware[1].name = ramdisk; firmware[1].size = 9 << 20; firmware[1].data = calloc(1, 9 << 20);
	ram_mb = 8; fb_width = 0;
	return insmod(0, 0);
}
static int c_mode0(void) { kernel(KV + 0x1000, FIXUP); mode = 0; return insmod(0, 0); }
static int c_wrap(void)		/* 16 EiB of framebuffer and 16 GiB of RAM: the sum is 400 KB */
{
	kernel(KV + 0x1000, FIXUP); fb_width = fb_height = 0x7fffffff; ram_mb = 16384;
	return insmod(-22, 0);
}

/* A bare kernel's threaded fixups stay inside the image: -ENOEXEC otherwise */
static int c_fixup(void)	/* at the region's end: the image, the boot data's room, 1 MB */
{
	kernel(KV + 0x1000, 3 * PG + 0x60000 + (1 << 20)); ram_mb = 1; fb_width = 0;
	return insmod(-8, 0);
}
static int c_starts(void) { kernel(0x4141414141414000ULL, FIXUP); return insmod(-8, 0); }

/* The load commands slid are the loaded ones, at the address a __TEXT of file offset 0 names: inside the image as well */
static int c_overlap(void)	/* a segment laid over __TEXT's command in memory gives it 4 billion sections */
{
	struct seg64 *s;

	kernel(KV + 0x1000, FIXUP);
	s = seg("__OVER", 2 * PG + 0x200, 4, 1);
	s->vmaddr = KV + sizeof(struct mh64) + __builtin_offsetof(struct seg64, nsects);
	*(u32_t *)(file + 2 * PG + 0x200) = 0xffffffff;
	return insmod(-8, 0);
}
static int c_header(void)	/* a second, empty __TEXT: the header's address is its, anywhere (and no fixup to refuse first) */
{
	kernel(KV + 0x1000, 0xffffffff);
	seg("__TEXT", 0, 0, 5)->vmaddr = 0x4141414141414000ULL;
	return insmod(-8, 0);
}

/*
 * What an EL0 host's load does to a collection (el0_patch_image) whose corecrypto does not have the two ID register
 * reads it expects, loaded a second time with el0_fips_sha256 set to the digest the first load logged: the line that
 * says why the integrity check stays. (Mode 3 itself needs the kernel's addresses: the image is parsed and placed
 * here, as run_m2b_el0 does it.)
 */
static int c_fips(void)
{
	unsigned long n = collection();
	void *at;

	if (macho_load(&img, memcpy(malloc(n), file, n), n, ~0UL)) return 1;
	at = calloc(1, img.vmhigh - img.vmlow);
	img.slide = (u64_t)at - img.vmlow;
	for (int load = 0; load < 2; load++) {
		if (macho_copy(&img, at)) return 1;
		el0_patch_image(&img);
		el0_fips_sha256 = cc_sha;
	}
	return strcmp(last_log, "xnu: preserving _fipspost_post_integrity (unexpected corecrypto ubsan patches) 0x0000000000000000") != 0;
}
static int c_logkv(void)	/* a key longer than the line is cut: 108 characters of it, then the value */
{
	char key[200];

	memset(key, 'k', sizeof(key) - 1); key[sizeof(key) - 1] = 0;
	logkv(key, 1);
	return strlen(last_log) != 108 + 3 + 16;
}

/* bootargs longer than what XNU's command line has left were dropped whole, in silence, and the system started without them */
static int c_bootargs_long(void)
{
	static char args[901];

	memset(args, 'a', sizeof(args) - 1);
	kernel(KV + 0x1000, FIXUP); bootargs = args;
	if (insmod(-22, 0)) return 1;
	if (strncmp(last_log, "xnu: bootargs do not fit in XNU's command line", 46)) { printf("test: the last log line is \"%s\"\n", last_log); return 1; }
	return 0;
}
static int c_bootargs(void) { kernel(KV + 0x1000, FIXUP); bootargs = "-v debug=0x14e serial=3"; return insmod(0, rebased); }

/* ---- what XNU is handed (boot_data), for what a user can ask of the module ---- */

/*
 * Mode 2 after xnu_init: XNU was entered once, at _arm_init's address in the region, with boot arguments that read
 * back as asked; the kernel's linux64_* variables are set; and its load commands are slid (arm_init takes the image
 * for loaded and slid: each segment's and section's address, nothing else of the header).
 */
static int entered_right(void)
{
	const unsigned char *at = region.va;
	const uint64_t slide = (uint64_t)at - KV;
	const int el0 = !!(host_caps & FKI_CAP_EL0);
	unsigned char hdr[sizeof(struct mh64) + 1024];
	const struct mh64 *h = (const void *)hdr;
	struct lc *l = (void *)(hdr + sizeof(*h));
	int r = boot_data(3 * PG);
	const uint64_t *v64 = (const void *)(at + 2 * PG);	/* the kernel's linux64_hook and linux64_slide, */
	const uint32_t *v32 = (const void *)(at + 2 * PG + 16);	/* its linux64_host_abi_version, linux64_el0 and linux64_el0_caps */

	bad = 0;
	CK(entered.calls == 1 && entered.fn == TARGET + slide, "XNU was entered %d times, at %#lx: _arm_init is at %#llx", entered.calls, entered.fn,
	    X(TARGET + slide));
	CK(v64[0] == (uint64_t)(el0 ? xnu_world_upcall_el0 : xnu_world_upcall), "linux64_hook is not the module's upcall for this host");
	CK(v64[1] == slide, "linux64_slide is %#llx, the image slid by %#llx", X(v64[1]), X(slide));
	CK(v32[0] == LINUX64_ABI_VERSION, "linux64_host_abi_version is %u", v32[0]);
	CK(v32[2] == (uint32_t)el0, "linux64_el0 is %u on a host that %s", v32[2], el0 ? "runs XNU at EL0" : "does not");
	CK(v32[3] == (el0 && host_caps & FKI_CAP_EXEC_ONLY ? LINUX64_EL0_CAP_EXEC_ONLY : 0), "linux64_el0_caps is %#x", v32[3]);
	memcpy(hdr, file, sizeof(hdr));
	for (u32_t i = 0; i < h->ncmds; i++, l = (void *)((char *)l + l->cmdsize)) {
		struct seg64 *s = (void *)l;

		if (l->cmd != LC_SEGMENT_64 || !s->vmsize) continue;
		s->vmaddr += slide;
		for (u32_t k = 0; k < s->nsects; k++) ((struct sect64 *)(s + 1))[k].addr += slide;
	}
	CK(!memcmp(at, hdr, sizeof(*h) + h->sizeofcmds), "the loaded Mach-O header is not the file's with its segments' and sections' addresses slid");
	return r | bad;
}
static int handed(void) { return entered_right() | rebased(); }	/* and the default image's fixups are applied */
static void small(void) { kernel(KV + 0x1000, FIXUP); ram_mb = 8; }	/* the default image, in little memory */

static int c_handed(void) { small(); return insmod(0, handed); }
static int c_handed_256(void) { kernel(KV + 0x1000, FIXUP); return insmod(0, handed); }	/* ram_mb as it is by default */

/* a chain with an authenticated pointer (its target counted from the Mach-O header; no signature is made in user space) and a bind, which stays */
static int chained(void)
{
	const u64_t *d = (const u64_t *)(region.va + FIXUP), slide = (u64_t)region.va - KV;

	if (d[0] == KV + PG + slide && d[1] == (1ULL << 62 | 2ULL << 51 | 0x55) && d[2] == TARGET + slide) return entered_right();
	printf("test: the chain's three are %#llx %#llx %#llx\n", X(d[0]), X(d[1]), X(d[2]));
	return 1;
}
static int c_chain(void)
{
	small();
	*(u64_t *)(file + FIXUP) = 1ULL << 63 | 2ULL << 51 | 2ULL << 49 | 1ULL << 48 | 0x1234ULL << 32 | PG;
	*(u64_t *)(file + FIXUP + 16) = *(u64_t *)(file + FIXUP + 8);
	*(u64_t *)(file + FIXUP + 8) = 1ULL << 62 | 2ULL << 51 | 0x55;
	return insmod(0, chained);
}

/* CPUs: Linux's 0 .. cpus-1, as many as the host has and XNU's tables hold, each with a slot of its own */
static int c_cpus4(void) { small(); cpus = want.cpus = 4; ecpus = want.ecpus = 0xa; return insmod(0, handed); }
static int c_cpus0(void) { small(); cpus = 0; return insmod(0, handed); }
static int c_cpus_neg(void) { small(); cpus = -3; ecpus = want.ecpus = 1; return insmod(0, handed); }	/* the one CPU an efficiency core */
static int c_cpus_host(void) { small(); cpus = 12; want.cpus = 4; ecpus = ~0UL; want.ecpus = 0xf; return insmod(0, handed); }
static fki_u64 mpidr_aff1(int cpu) { return 0x80000000ULL | (fki_u64)cpu << 8; }	/* a core a cluster, as on Qualcomm's and Arm's own SoCs */
static int c_cpus_aff1(void) { small(); host_mpidr = mpidr_aff1; cpus = want.cpus = 3; return insmod(0, handed); }
static fki_u64 mpidr_16(int cpu) { return 0x80000000ULL | (fki_u64)(cpu >> 4) << 8 | (cpu & 15); }	/* 16 to a cluster */
static int c_cpus_max(void)
{
	small(); host_cpus = 64; host_mpidr = mpidr_16; cpus = 64; want.cpus = 32; ecpus = want.ecpus = 0xffff0000UL;
	return insmod(0, handed);
}
static fki_u64 mpidr_dup(int cpu) { return cpu == 2 ? 0x11 : (fki_u64)cpu; }	/* Aff0 17: CPU 1's slot (the low 4 bits) */
static int c_cpus_slot(void) { small(); host_mpidr = mpidr_dup; cpus = 4; want.cpus = 2; return insmod(0, handed); }

/* the names: the model (the product type), the chip's and the GPU's for System Information */
static int c_names(void)
{
	small(); model = (char *)(want.model = "Mac16,10"); soc_name = (char *)(want.soc = "Cortex-X925"); gpu_model = (char *)(want.gpu = "NVIDIA GB10");
	return insmod(0, handed);
}
static int c_names_empty(void) { small(); soc_name = ""; want.soc = 0; gpu_model = ""; return insmod(0, handed); }
static int c_hardware(void)
{
	small(); serial = (char *)(want.serial = "XN0123456789"); dram_type = (char *)(want.dram_type = "LPDDR5");
	dram_vendor = (char *)(want.dram_vendor = "SK Hynix"); disk_medium = (char *)(want.disk_medium = "Solid State");
	ecid = want.ecid = 0x2f1e3d4c5b6aUL;
	return insmod(0, handed);
}
static int c_hardware_empty(void) { small(); serial = ""; dram_type = ""; dram_vendor = ""; disk_medium = ""; return insmod(0, handed); }
static int c_model_own(void) { small(); model = (char *)(want.model = "xnulinux"); return insmod(0, handed); }	/* the platform's own name: once */
static char longname[400000];
static int c_model_78(void)	/* with the platform's name, the 96 bytes the module has for the list */
{
	small(); memset(longname, 'M', 78); model = (char *)(want.model = longname);
	return insmod(0, handed);
}
static int c_name_huge(void)	/* a name the device tree's 256 KB have no room for */
{
	small(); memset(longname, 'S', sizeof(longname) - 1); soc_name = longname;
	if (insmod(-22, 0)) return 1;
	return strcmp(last_log, "xnu: ADT overflow") != 0;
}

/* the root: by UUID (root-matching), APFS's boot volume and Preboot folder (boot-uuid, apfs-preboot-uuid) */
#define UUID1 "0F9D5B7A-3C41-4E0B-9A6D-52E1C7B8A930"
#define UUID2 "6b1e2c3d-4f50-4a61-8b72-93a4b5c6d7e8"
static int c_uuids(void)
{
	small(); root_uuid = (char *)(want.root_uuid = UUID1); boot_uuid = (char *)(want.boot_uuid = UUID2);
	preboot_uuid = (char *)(want.preboot_uuid = UUID2);
	return insmod(0, handed);
}
static int c_uuids_empty(void) { small(); root_uuid = ""; boot_uuid = ""; preboot_uuid = ""; return insmod(0, handed); }	/* unset variables: none */
static int refused_uuid(void)	/* (where it loads all the same: what XNU would find of it) */
{
	if (insmod(-22, handed)) return 1;
	if (!strstr(last_log, "UUID")) { printf("test: the last log line does not say why: \"%s\"\n", last_log); return 1; }
	return 0;
}
static int c_root_uuid_short(void) { small(); root_uuid = (char *)(want.root_uuid = "0F9D5B7A-3C41-4E0B-9A6D-52E1C7B8A93"); return refused_uuid(); }
static int c_boot_uuid_long(void) { small(); boot_uuid = (char *)(want.boot_uuid = UUID2 "-0001"); return refused_uuid(); }
static int c_preboot_uuid_bad(void)
{
	small(); preboot_uuid = (char *)(want.preboot_uuid = "6b1e2c3d-4f50-4a61-8b72-93a4b5c6d7eZ");
	return refused_uuid();
}

/* the RAM disk and the static trust cache: in XNU's memory, described in /chosen/memory-map; rd=md0 */
static unsigned char *bytes(unsigned long n, unsigned seed)
{
	unsigned char *b = malloc(n);

	for (unsigned long i = 0; i < n; i++) b[i] = (unsigned char)((seed = seed * 1103515245 + 12345) >> 16) | 1;	/* no byte 0 */
	return b;
}
static void blobs(unsigned long rd, unsigned long tc)
{
	if (rd) { ramdisk = "rd"; firmware[1].name = ramdisk; firmware[1].size = rd; firmware[1].data = bytes(rd, 1); want.md0 = 1; }
	if (tc) { trustcache = "tc"; firmware[2].name = trustcache; firmware[2].size = tc; firmware[2].data = bytes(tc, 2); }
}
static int c_blobs(void) { small(); blobs(64 << 10, 5000); return insmod(0, handed); }
static int c_rd_512(void) { small(); blobs(137 * 512, 0); return insmod(0, handed); }	/* a disk image of whole sectors, not of whole 4 KB pages */
static int c_tc_only(void) { small(); blobs(0, 16384 - 8); fb_width = want.fb_w = 0; return insmod(0, handed); }	/* with its header, 16 KB exactly */
static int c_hostdisk(void) { small(); host_files = 1; hostdisk = "/var/tmp/root.img"; want.md0 = 1; return insmod(0, handed); }

static int run_bad;

/* disk=: a flush is the host's fsync of its file, its error as it is; without disk=, -ENXIO and no fsync */
static int synced(void)
{
	long long r = 1;
	int bad = 0;

	xnu_call(LINUX64_CALL_DISK_SYNC, (unsigned long)&r, 0);
	CK(r == 0 && host_syncs == 1, "a flush: %lld after %d fsyncs, not 0 after 1", r, host_syncs);
	host_sync = -5;
	xnu_call(LINUX64_CALL_DISK_SYNC, (unsigned long)&r, 0);
	CK(r == -5 && host_syncs == 2, "a flush whose fsync fails with -EIO: %lld after %d fsyncs", r, host_syncs);
	return bad;
}
static int c_disk_sync(void) { small(); host_files = 1; disk = "/var/tmp/disk.img"; return insmod(0, synced); }
static int not_synced(void)
{
	long long r = 1;
	int bad = 0;

	xnu_call(LINUX64_CALL_DISK_SYNC, (unsigned long)&r, 0);
	CK(r == -6 && host_syncs == 0, "a flush without a disk: %lld after %d fsyncs, not -6 after 0", r, host_syncs);
	return bad;
}
static int c_disk_sync_none(void) { small(); return insmod(0, not_synced); }

static unsigned long start_sync(void);
static long long poll_until(unsigned long t, int want_done, int *problem);
static int poll_ck(unsigned long t, int problem, int want_done);

/* the flush's thread is on the first CPU XNU does not run on, never monitor_cpu */
static int disk_worker_cpu_after(int want)
{
	int bad = 0;

	CK(host_worker_cpu == want, "the flush thread is on CPU %d, not %d", host_worker_cpu, want);
	return bad;
}
static int c_disk_worker_cpu(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; cpus = want.cpus = 2;
	return insmod(0, 0) || disk_worker_cpu_after(2);
}
static void disk_worker_monitor_bad_in_run(void)
{
	unsigned long t = start_sync();
	long long r;
	int bad = 0, problem;

	r = poll_until(t, 1, &problem);
	bad |= poll_ck(t, problem, 1);
	CK(r == 0, "POLL of the flush with monitor_cpu outside the slot is %lld, not 0", r);
	run_bad = bad;
}
static int disk_worker_monitor_bad_after(void)
{
	int bad = run_bad;

	CK(host_worker_cpu == 2, "with monitor_cpu outside the slot the flush thread is on CPU %d, not 2", host_worker_cpu);
	return bad;
}
static int c_disk_worker_monitor_bad(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; cpus = want.cpus = 2; monitor_cpu = 99;
	in_run = disk_worker_monitor_bad_in_run;
	return insmod(0, disk_worker_monitor_bad_after);
}
static int c_disk_worker_monitor_none(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; cpus = want.cpus = 2; monitor_cpu = -1;
	return insmod(0, 0) || disk_worker_cpu_after(2);
}
static int c_disk_worker_last_cpu(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; cpus = want.cpus = 4;
	return insmod(0, 0) || disk_worker_cpu_after(3);
}

static long long now_ms(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}
static void wait_a_ms(void)
{
	struct timespec ts = { 0, 1000000 };

	nanosleep(&ts, 0);
}
static int wait_count(int *what, int n)
{
	long long end = now_ms() + 30000;

	while (__atomic_load_n(what, __ATOMIC_SEQ_CST) < n) {
		if (now_ms() >= end) return 0;
		wait_a_ms();
	}
	return 1;
}
static void release_sync(int n)
{
	pthread_mutex_lock(&host_mu);
	__atomic_store_n(&host_sync_released, n, __ATOMIC_SEQ_CST);
	pthread_cond_broadcast(&host_cv);
	pthread_mutex_unlock(&host_mu);
}
static unsigned long start_sync(void)
{
	u64_t t = 0;

	xnu_call(LINUX64_CALL_DISK_SYNC_START, (unsigned long)&t, 0);
	return t;
}
static long long poll_sync(unsigned long t)
{
	long long r = 1;

	xnu_call(LINUX64_CALL_DISK_SYNC_POLL, t, (unsigned long)&r);
	return r;
}
#define POLL_TIMEOUT 1
#define POLL_EARLY 2
static long long poll_until(unsigned long t, int want_done, int *problem)
{
	long long end = now_ms() + 30000, r;

	*problem = 0;
	for (;;) {
		r = poll_sync(t);
		if (r != 1) break;
		if (now_ms() >= end) { *problem |= POLL_TIMEOUT; return r; }
		wait_a_ms();
	}
	if (__atomic_load_n(&host_syncs_done, __ATOMIC_SEQ_CST) < want_done) *problem |= POLL_EARLY;
	return r;
}
static int poll_ck(unsigned long t, int problem, int want_done)
{
	int bad = 0;

	CK(!(problem & POLL_TIMEOUT), "POLL of ticket %lu was still 1 after 30 s", t);
	CK(!(problem & POLL_EARLY), "POLL of ticket %lu answered before fsync %d finished", t, want_done);
	return bad;
}

/* a slow fsync does not hold START's caller; POLL says when the fsync that began after the ticket finished */
static void disk_sync_slow_in_run(void)
{
	unsigned long t;
	long long t0, dt, r;
	int bad = 0, problem;

	host_sync_ms = 3000;
	t0 = now_ms();
	t = start_sync();
	dt = now_ms() - t0;
	CK(dt < 100, "START of a flush with a 3000 ms host fsync took %lld ms, not under 100 ms", dt);
	CK(t == 1, "the first flush's ticket is %lu, not 1", t);
	CK(poll_sync(t) == 1, "POLL of a flush whose fsync is running is not 1");
	r = poll_until(t, 1, &problem);
	bad |= poll_ck(t, problem, 1);
	CK(r == 0, "POLL of the finished flush is %lld, not 0", r);
	CK(__atomic_load_n(&host_syncs_done, __ATOMIC_SEQ_CST) == 1, "%d fsyncs done, not 1", host_syncs_done);
	run_bad = bad;
}
static int disk_sync_slow_after(void)
{
	int bad = run_bad;

	CK(host_syncs == 1, "a slow flush: %d fsyncs, not 1", host_syncs);
	return bad;
}
static int c_disk_sync_slow(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_slow_in_run;
	return insmod(0, disk_sync_slow_after);
}

/* a failed fsync's errno is its ticket's answer, and a later successful fsync does not clear it */
static void disk_sync_eio_in_run(void)
{
	unsigned long t1, t2;
	long long r;
	int bad = 0, problem;

	host_sync = -5; sync_delay_ms = 7;
	t1 = start_sync();
	CK(t1 == 1, "the first flush's ticket is %lu, not 1", t1);
	r = poll_until(t1, 1, &problem);
	bad |= poll_ck(t1, problem, 1);
	CK(r == -5, "POLL of the failed flush is %lld, not -EIO", r);
	host_sync = 0;
	t2 = start_sync();
	CK(t2 == 2, "the second flush's ticket is %lu, not 2", t2);
	r = poll_until(t2, 2, &problem);
	bad |= poll_ck(t2, problem, 2);
	CK(r == 0, "POLL of the successful flush is %lld, not 0", r);
	CK(poll_sync(t1) == -5, "the first ticket's -EIO is %lld after a later fsync succeeded", poll_sync(t1));
	run_bad = bad;
}
static int disk_sync_eio_after(void)
{
	int bad = run_bad;

	CK(host_syncs == 2, "two flushes: %d fsyncs, not 2", host_syncs);
	CK(host_worker_slept == 14, "sync_delay_ms made the flush thread sleep %lu ms, not 14", host_worker_slept);
	return bad;
}
static int c_disk_sync_eio(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_eio_in_run;
	return insmod(0, disk_sync_eio_after);
}

/* a write-back error belongs to every ticket given out before the failing fsync returned */
static void disk_sync_eio_covered_in_run(void)
{
	unsigned long t1, t2, t3;
	long long r;
	int bad = 0, problem;

	host_sync_hold = 1; host_sync = -5;
	t1 = start_sync();
	CK(t1 == 1, "the first flush's ticket is %lu, not 1", t1);
	CK(wait_count(&host_syncs, 1), "the first fsync did not begin");
	t2 = start_sync();
	CK(t2 == 2, "the ticket taken during the failing fsync is %lu, not 2", t2);
	release_sync(1);
	r = poll_until(t1, 1, &problem);
	bad |= poll_ck(t1, problem, 1);
	CK(r == -5, "POLL of the failed flush is %lld, not -EIO", r);
	CK(wait_count(&host_syncs, 2), "the second fsync did not begin");
	__atomic_store_n(&host_sync, 0, __ATOMIC_SEQ_CST);
	release_sync(2);
	r = poll_until(t2, 2, &problem);
	bad |= poll_ck(t2, problem, 2);
	CK(r == -5, "POLL of the ticket taken during the failing fsync is %lld, not -EIO", r);
	t3 = start_sync();
	CK(t3 == 3, "the ticket taken after the failure returned is %lu, not 3", t3);
	CK(wait_count(&host_syncs, 3), "the third fsync did not begin");
	release_sync(3);
	r = poll_until(t3, 3, &problem);
	bad |= poll_ck(t3, problem, 3);
	CK(r == 0, "POLL of the ticket taken after the failure returned is %lld, not 0", r);
	CK(poll_sync(t1) == -5, "the first ticket's -EIO is %lld after a later fsync succeeded", poll_sync(t1));
	run_bad = bad;
}
static int disk_sync_eio_covered_after(void)
{
	int bad = run_bad;

	CK(host_syncs == 3, "the covered-error flush: %d fsyncs, not 3", host_syncs);
	return bad;
}
static int c_disk_sync_eio_covered(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_eio_covered_in_run;
	return insmod(0, disk_sync_eio_covered_after);
}

/* sync_delay_ms is clamped and slept in steps, and a stop ends the delay but not the flush it delayed */
static void disk_sync_delay_clamped_in_run(void)
{
	unsigned long t = start_sync();
	long long r;
	int bad = 0, problem;

	r = poll_until(t, 1, &problem);
	bad |= poll_ck(t, problem, 1);
	CK(r == 0, "POLL of the delayed flush is %lld, not 0", r);
	run_bad = bad;
}
static int disk_sync_delay_clamped_after(void)
{
	int bad = run_bad;

	CK(host_worker_slept == 60000, "sync_delay_ms of 2147483647 made the flush thread sleep %lu ms, not 60000", host_worker_slept);
	CK(host_msleep_largest <= 100, "the largest sleep step is %d ms, not at most 100", host_msleep_largest);
	return bad;
}
static int c_disk_sync_delay_clamped(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; sync_delay_ms = 2147483647;
	in_run = disk_sync_delay_clamped_in_run;
	return insmod(0, disk_sync_delay_clamped_after);
}
static void disk_sync_delay_stop_in_run(void)
{
	unsigned long t = start_sync();
	int bad = 0;

	CK(t == 1, "the stopped delay flush's ticket is %lu, not 1", t);
	CK(wait_count(&host_msleep_steps, 3), "the flush thread did not reach the third sleep step");
	run_bad = bad;
}
static int disk_sync_delay_stop_after(void)
{
	int bad = run_bad;

	CK(host_msleep_steps == 3, "%d sleep steps after the stop, not exactly 3", host_msleep_steps);
	CK(host_syncs == 1 && host_syncs_done == 1, "the stopped delay: %d fsyncs begun and %d done, not 1 and 1", host_syncs, host_syncs_done);
	return bad;
}
static int c_disk_sync_delay_stop(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; sync_delay_ms = 2147483647; host_msleep_stop_after = 3;
	in_run = disk_sync_delay_stop_in_run;
	return insmod(0, disk_sync_delay_stop_after);
}

/* a failure after the helpers start stops them too: the flush thread is joined before the load unwinds */
static int c_fault_register_stops_workers(void)
{
	int bad;

	small(); sym("_linux64_kernel_fault", TARGET); firmware[0].size = st->stroff + st->strsize;
	host_files = 1; disk = "/var/tmp/disk.img"; host_fault_err = -7;
	bad = insmod(-7, 0);
	CK(host_workers == 0, "%d flush threads still running after the failed load", host_workers);
	CK(host_syncs == 0, "%d fsyncs after the failed load", host_syncs);
	return bad;
}

/* a failure after XNU's fault handler is registered unregisters it before the load unwinds */
static int fault_unregistered(void)
{
	int bad = 0;

	CK(host_fault_registers == 1, "XNU's fault handler was registered %d times, not once", host_fault_registers);
	CK(host_fault_unregisters == 1, "XNU's fault handler was unregistered %d times, not once", host_fault_unregisters);
	CK(!host_fault_registered, "XNU's fault handler is still registered after the failed load");
	return bad;
}
static xpd_u32 xpd_crc32_bitwise_ref(xpd_u32 crc, const void *p, unsigned long n)
{
	const unsigned char *b = p;

	crc = ~crc;
	while (n--) {
		crc ^= *b++;
		for (int k = 0; k < 8; k++)
			crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
	}
	return ~crc;
}
static void xpd_crc_random(unsigned char *b, unsigned long n, xpd_u32 x)
{
	for (unsigned long i = 0; i < n; i++) {
		x ^= x << 13; x ^= x >> 17; x ^= x << 5;
		b[i] = (unsigned char)x;
	}
}
static int c_xpd_crc32_table(void)
{
	static const unsigned long lens[] = { 0, 1, 2, 3, 7, 8, 9, 31, 32, 33, 255, 256, 511, 512, 513, 4095, 4096, 16384 };
	static unsigned char bytes[16 * 1024];
	int bad = 0;

	CK(xpd_crc32_add(0, "123456789", 9) == 0xcbf43926u, "CRC32 of \"123456789\" is %#x, not zlib's 0xcbf43926",
	    xpd_crc32_add(0, "123456789", 9));
	for (unsigned t = 0; t < sizeof(lens) / sizeof(lens[0]); t++) {
		unsigned long len = lens[t], split = len / 2;
		xpd_u32 want, got;

		for (unsigned long i = 0; i < len; i++) bytes[i] = (unsigned char)(i * 37 + len * 11 + 5);
		want = xpd_crc32_bitwise_ref(0, bytes, len);
		got = xpd_crc32_add(0, bytes, len);
		CK(got == want, "fixed block of %lu bytes: table CRC %#x, bitwise %#x", len, got, want);
		got = xpd_crc32_add(xpd_crc32_add(0, bytes, split), bytes + split, len - split);
		CK(got == want, "fixed block of %lu bytes in two parts: table CRC %#x, bitwise %#x", len, got, want);
		xpd_crc_random(bytes, len, 0x9e3779b9u ^ (xpd_u32)(len + 1));
		want = xpd_crc32_bitwise_ref(0, bytes, len);
		got = xpd_crc32_add(0, bytes, len);
		CK(got == want, "pseudo-random block of %lu bytes: table CRC %#x, bitwise %#x", len, got, want);
		got = xpd_crc32_add(0x12345678u, bytes, len);
		CK(got == xpd_crc32_bitwise_ref(0x12345678u, bytes, len), "pseudo-random block of %lu bytes from CRC 0x12345678: table %#x, bitwise %#x",
		    len, got, xpd_crc32_bitwise_ref(0x12345678u, bytes, len));
	}
	return bad;
}

#define XPD_TEST_MAP_VA (KV + 4 * PG)
#define XPD_TEST_RING_VA (XPD_TEST_MAP_VA + LINUX64_CPU_SLOTS)
#define XPD_TEST_RING_SPACE ((u64_t)LINUX64_CPU_SLOTS * LINUX64_XPD_RING_BYTES)
_Static_assert(LINUX64_XPD_RING_NREC == 2048, "the XPD rings hold 2048 records");
_Static_assert(LINUX64_XPD_RINGS == 3, "XPD tracing has three rings");
_Static_assert(LINUX64_XPD_RINGS * LINUX64_XPD_RING_BYTES == 0x300c0, "the XPD buffer is 3 x (64 + 2048 * 32) bytes");
_Static_assert(sizeof(xpd_stage) == 64 * 1024, "xnu.ko's XPD staging buffer is one whole 2048-record ring");

static struct seg64 *xpd_image(void)
{
	struct seg64 *xpd;

	small();
	xpd = seg("__XPD", 4 * PG, 0, 3);
	xpd->vmaddr = XPD_TEST_MAP_VA;
	xpd->vmsize = LINUX64_CPU_SLOTS + XPD_TEST_RING_SPACE;
	sym("_linux64_xpd", XPD_TEST_RING_VA);
	sym("_linux64_xpd_map", XPD_TEST_MAP_VA);
	xpd_log = (char *)"xpd.log";
	return xpd;
}
static void xpd_image_done(void)
{
	firmware[0].size = st->stroff + st->strsize;
	if (firmware[0].size < 4 * PG)
		firmware[0].size = 4 * PG;
}
static void xpd_image_backed(struct seg64 *xpd)
{
	xpd->fileoff = 4 * PG;
	xpd->filesize = 512;
	xpd_image_done();
	if (firmware[0].size < 4 * PG + 512)
		firmware[0].size = 4 * PG + 512;
}

static int c_xpd_cpu_change_unregisters_fault(void)
{
	int bad;

	xpd_image(); cpus = 2;
	sym("_linux64_kernel_fault", TARGET);
	xpd_image_done();
	bad = insmod(-22, 0);	/* no linux64_cpu_entry: ring initialization saw two CPUs, the kernel runs one */
	return bad | fault_unregistered();
}

static fki_u64 mpidr_xpd_sparse(int cpu)
{
	static const fki_u64 m[3] = { 0x201, 0x004, 0x100 };

	return 0x80000000ULL | m[cpu];
}
static int xpd_map_sparse_loaded(void)
{
	static const unsigned char slots[3] = { 0x21, 0x04, 0x10 };
	unsigned char *map = (unsigned char *)macho_sym(&img, "_linux64_xpd_map");
	unsigned char *rings = (unsigned char *)macho_sym(&img, "_linux64_xpd");
	int bad = 0;

	CK(map && rings, "the XPD symbols are missing after a successful load");
	if (!map || !rings) return 1;
	for (unsigned s = 0; s < LINUX64_CPU_SLOTS; s++) {
		unsigned want = 0;

		for (unsigned c = 0; c < 3; c++)
			if (slots[c] == s) want = c + 1;
		CK(map[s] == want, "XPD map slot %u is %u, not %u", s, map[s], want);
	}
	for (unsigned c = 0; c < 3; c++) {
		struct xpd_hdr *h = (struct xpd_hdr *)(rings + (u64_t)c * LINUX64_XPD_RING_BYTES);

		CK(h->magic == XPD_MAGIC && h->nrec == LINUX64_XPD_RING_NREC && h->cpu == slots[c] && h->hz == host_hz,
		    "XPD ring %u: magic %#x, nrec %u, cpu %u, hz %llu", c, h->magic, h->nrec, h->cpu, (unsigned long long)h->hz);
	}
	return bad;
}
static int c_xpd_map_sparse(void)
{
	xpd_image();
	host_mpidr = mpidr_xpd_sparse;
	cpus = 3;
	sym("_linux64_cpu_entry", TARGET);
	xpd_image_done();
	return insmod(0, xpd_map_sparse_loaded);
}
static int xpd_g6_cpus;
static void xpd_g6_in_run(void) { xpd_g6_cpus = xpd_cpus; }
static int xpd_g6_loaded(void)
{
	unsigned char *map = (unsigned char *)macho_sym(&img, "_linux64_xpd_map");
	unsigned char *rings = (unsigned char *)macho_sym(&img, "_linux64_xpd");
	int bad = 0;

	CK(map && rings, "the G6 XPD symbols are missing after a successful load");
	if (!map || !rings) return 1;
	CK(xpd_g6_cpus == 3, "the G6 geometry initialized XPD for %d CPUs, not 3", xpd_g6_cpus);
	for (unsigned s = 0; s < LINUX64_CPU_SLOTS; s++) {
		unsigned want = s < 3 ? s + 1 : 0;

		CK(map[s] == want, "G6 XPD map slot %u is %u, not %u", s, map[s], want);
	}
	for (unsigned c = 0; c < 3; c++) {
		struct xpd_hdr *h = (struct xpd_hdr *)(rings + (u64_t)c * LINUX64_XPD_RING_BYTES);

		CK(xpd_ring_geometry(h, c, host_hz), "G6 XPD ring %u failed its 2048-record geometry check", c);
	}
	return bad;
}
static int c_xpd_g6_geometry(void)
{
	xpd_image();
	cpus = 3;
	sym("_linux64_cpu_entry", TARGET);
	xpd_image_done();
	in_run = xpd_g6_in_run;
	return insmod(0, xpd_g6_loaded);
}
static int xpd_host_cpu3_loaded(void)
{
	int bad = 0;

	CK(host_xpd_cpu == 3 && host_xpd_rt == 1 && !host_xpd_fallback,
	    "xnu-xpd is on CPU %d (rt %d), not CPU 3 (rt 1)", host_xpd_cpu, host_xpd_rt);
	CK(!strcmp(host_xpd_line, "xnu: xnu-xpd on cpu 3 rt 1"), "the xnu-xpd CPU log line is \"%s\"", host_xpd_line);
	return bad;
}
static int c_xpd_host_cpu(void)
{
	xpd_image();
	host_cpus = 4; host_claimed = 3; cpus = 3;
	sym("_linux64_cpu_entry", TARGET);
	xpd_image_done();
	return insmod(0, xpd_host_cpu3_loaded);
}
static int xpd_host_cpu8_loaded(void)
{
	int bad = 0;

	CK(host_xpd_cpu == 7 && host_xpd_rt == 1 && !host_xpd_fallback,
	    "xnu-xpd is on CPU %d (rt %d), not CPU 7 (rt 1)", host_xpd_cpu, host_xpd_rt);
	CK(!strcmp(host_xpd_line, "xnu: xnu-xpd on cpu 7 rt 1"), "the xnu-xpd CPU log line is \"%s\"", host_xpd_line);
	return bad;
}
static int c_xpd_host_cpu8(void)
{
	xpd_image();
	host_cpus = 8; host_claimed = 3; cpus = 3;
	sym("_linux64_cpu_entry", TARGET);
	xpd_image_done();
	return insmod(0, xpd_host_cpu8_loaded);
}
static int xpd_host_cpu_all_loaded(void)
{
	int bad = 0;

	CK(host_xpd_cpu == 2 && host_xpd_rt == 0 && host_xpd_fallback == 1,
	    "xnu-xpd is on CPU %d (rt %d, fallback %d), not CPU 2 (rt 0, fallback 1)", host_xpd_cpu, host_xpd_rt, host_xpd_fallback);
	return bad;
}
static int c_xpd_host_cpu_all(void)
{
	xpd_image();
	host_cpus = 3; host_claimed = 3; cpus = 3;
	sym("_linux64_cpu_entry", TARGET);
	xpd_image_done();
	return insmod(0, xpd_host_cpu_all_loaded);
}
static int c_xpd_too_many_cpus(void)
{
	int bad;

	xpd_image();
	xpd_image_done();
	xpd_cpus_inflate = 1;
	bad = insmod(-22, 0);
	CK(cpus == 4, "with three XPD rings the refusal case used %d CPUs, not 4", cpus);
	CK(!strcmp(last_log, "xnu: XPD tracing refuses more CPUs than its rings"), "the four-CPU refusal's last log line is \"%s\"", last_log);
	return bad;
}

/* r1's worst measured drain-interval bursts, spread over 10 us steps as the research model spreads records whose exact
 * times a drop hid: cpu0 6721, cpu1 5918 and cpu2 4650 attempts in 3.5 ms. The drain thread really runs; its sleep is
 * the test's clocked release point, so there are no wall-clock sleeps or timing assumptions. */
#define XPD_BURST_US 3500u
#define XPD_BURST_STEP_US 10u
#define XPD_BURST_STEPS (XPD_BURST_US / XPD_BURST_STEP_US)
static void xpd_burst_in_run(void)
{
	static const unsigned int total[LINUX64_XPD_RINGS] = { 6721, 5918, 4650 };
	unsigned char *rings = (unsigned char *)macho_sym(&img, "_linux64_xpd");
	struct host_thread *th = (struct host_thread *)xpd_thread;
	unsigned int min_us = 0, max_us = 0, fed[LINUX64_XPD_RINGS] = { 0 };
	unsigned long period_us, passes = 0, seq = 1;
	xpd_u64 dropped[LINUX64_XPD_RINGS] = { 0 }, all_dropped = 0;
	int kind = 0, awake, bad = 0;

	CK(rings && th && th != (struct host_thread *)&held, "the XPD burst case has no rings or no running drain thread");
	if (!rings || !th || th == (struct host_thread *)&held) { run_bad = 1; return; }
	awake = xpd_wait_sleep(th, seq, &min_us, &max_us, &kind);
	CK(awake, "the XPD drain thread exited before its first sleep");
	if (!awake) { run_bad = 1; return; }
	period_us = kind == XPD_SLEEP_US ? max_us : 3500;	/* fki_msleep(1): the measured jiffy-rounded cadence */
	__atomic_store_n(&host_counter, 0, __ATOMIC_RELAXED);
	for (unsigned int step = 1; step <= XPD_BURST_STEPS; step++) {
		unsigned long t_us = step * XPD_BURST_STEP_US;

		__atomic_store_n(&host_counter, (fki_u64)t_us * 1000, __ATOMIC_RELAXED);
		for (unsigned int c = 0; c < LINUX64_XPD_RINGS; c++) {
			struct xpd_hdr *h = (struct xpd_hdr *)(rings + (u64_t)c * LINUX64_XPD_RING_BYTES);
			unsigned int want = (unsigned int)((xpd_u64)total[c] * step / XPD_BURST_STEPS);

			while (fed[c] < want) {
				fed[c]++;
				xpd_host_emit(h, XPD_K_LOCK_ACQ, 0x1000 + c, step, 0);
			}
		}
		if (t_us % period_us)
			continue;
		xpd_release_sleep();
		passes++;
		seq++;
		awake = xpd_wait_sleep(th, seq, &min_us, &max_us, &kind);
		CK(awake, "the XPD drain thread exited after drain pass %lu", passes);
		if (!awake)
			break;
	}
	for (unsigned int c = 0; c < LINUX64_XPD_RINGS; c++) {
		struct xpd_hdr *h = (struct xpd_hdr *)(rings + (u64_t)c * LINUX64_XPD_RING_BYTES);

		dropped[c] = READ_ONCE(h->dropped);
		all_dropped += dropped[c];
		CK(fed[c] == total[c], "cpu%u was fed %u attempts, not the measured %u", c, fed[c], total[c]);
		CK(READ_ONCE(h->tail) == READ_ONCE(h->head), "cpu%u drain tail %llu is behind head %llu after the last pass",
		    c, X(READ_ONCE(h->tail)), X(READ_ONCE(h->head)));
	}
	CK(passes == XPD_BURST_US / period_us, "%lu drain passes in %u us at a %lu us cadence, not %lu",
	    passes, XPD_BURST_US, period_us, XPD_BURST_US / period_us);
	CK(kind == XPD_SLEEP_US && min_us == 400 && max_us == 500,
	    "the XPD drain uses %s, not fki_usleep(400, 500)",
	    kind == XPD_SLEEP_MS ? "fki_msleep(1) (the measured 3.5 ms jiffy cadence)" : "an unexpected microsecond sleep");
	CK(all_dropped == 0, "the measured burst at a %lu us drain cadence dropped %llu records (cpu0..2 %llu, %llu, %llu), not 0",
	    period_us, X(all_dropped), X(dropped[0]), X(dropped[1]), X(dropped[2]));
	run_bad = bad;
}
static int xpd_burst_after(void) { return run_bad; }
static int c_xpd_burst_drain_cadence(void)
{
	xpd_image();
	cpus = 3;
	host_hz = 1000000000;
	host_counter_step = 0;
	host_files = 1;
	host_xpd_run = 1;
	sym("_linux64_cpu_entry", TARGET);
	xpd_image_done();
	in_run = xpd_burst_in_run;
	return insmod(0, xpd_burst_after);
}
static int c_xpd_map_nonzero(void)
{
	xpd_image_backed(xpd_image());
	file[4 * PG] = 1;
	return insmod(-22, 0);
}
static int c_xpd_ring_nonzero(void)
{
	xpd_image_backed(xpd_image());
	file[4 * PG + LINUX64_CPU_SLOTS] = 1;
	return insmod(-22, 0);
}
static struct xpd_hdr *xpd_guard_ring;
static unsigned char *xpd_guard;
static void xpd_guard_in_run(void)
{
	unsigned char *rings = (unsigned char *)macho_sym(&img, "_linux64_xpd");
	unsigned char *map = (unsigned char *)macho_sym(&img, "_linux64_xpd_map");
	struct xpd_hdr *h = (struct xpd_hdr *)rings;
	xpd_u64 idx = ((xpd_u64)LINUX64_XPD_RINGS * LINUX64_XPD_RING_BYTES - XPD_HDR) / XPD_REC;
	xpd_u64 base = 0x4000000000000000ULL;
	int bad = 0;

	CK(rings && map, "the XPD guard case is missing a ring or map symbol");
	if (!rings || !map) { run_bad = 1; return; }
	memset(map, 0, LINUX64_CPU_SLOTS);
	xpd_guard = rings + (u64_t)LINUX64_XPD_RINGS * LINUX64_XPD_RING_BYTES;
	memset(xpd_guard, 0xa5, 64);
	h->nrec = 0x40000000;
	h->tail = base + idx - 2;
	h->head = base + idx;
	for (unsigned i = 0; i < LINUX64_XPD_RING_NREC; i++)
		xnu_xpd(XPD_K_RELAX, 0, 0);
	CK(h->head == base + idx + LINUX64_XPD_RING_NREC - 2, "%u XPD emits advanced head to %llx, not %llx",
	    LINUX64_XPD_RING_NREC, (unsigned long long)h->head, (unsigned long long)(base + idx + LINUX64_XPD_RING_NREC - 2));
	xpd_guard_ring = h;
	run_bad = bad;
}
static int xpd_guard_loaded(void)
{
	struct xpd_logw w = { 0 };
	unsigned bad_geometry = 0, gi;
	int bad = 0;

	CK(xpd_guard_ring && xpd_guard, "the XPD guard case did not run before the halt");
	if (!xpd_guard_ring || !xpd_guard) return 1;
	w.file = &w;
	w.size = 1 << 20;
	w.status = XPDL_ST_RUNNING;
	xpd_drain_slot(&w, xpd_guard_ring, 0, 0, 1, XPDL_BLK, host_hz, &bad_geometry);
	CK(xpd_guard_ring->tail == xpd_guard_ring->head, "the bounded XPD drain left tail %llu at head %llu",
	    (unsigned long long)xpd_guard_ring->tail, (unsigned long long)xpd_guard_ring->head);
	for (gi = 0; gi < 64 && xpd_guard[gi] == 0xa5; gi++) ;
	CK(gi == 64, "XPD guard byte %u is %#x, not 0xa5", gi, gi < 64 ? xpd_guard[gi] : 0);
	return bad | run_bad;
}
static int c_xpd_guarded_ring_end(void)
{
	xpd_image();
	xpd_image_done();
	in_run = xpd_guard_in_run;
	return insmod(0, xpd_guard_loaded);
}

static struct xpd_hdr *xpd_hcall_ring;
static xpd_u64 xpd_hcall_start, xpd_hcall_dropped0, xpd_hcall_flush_tc, xpd_hcall_lone_tc;
static void xpd_hcall_storm_in_run(void)
{
	unsigned char *rings = (unsigned char *)macho_sym(&img, "_linux64_xpd");
	struct xpd_hdr *h = (struct xpd_hdr *)rings;
	const xpd_u64 t0 = 1000000000;
	int bad = 0, net_bad = 0, disk_bad = 0, flush_bad = 0, lone_bad = 0;

	CK(rings, "the XPD host-call storm case is missing its ring symbol");
	if (!rings) { run_bad = 1; return; }
	CK(this_slot() == 0, "the XPD host-call storm runs on slot %u, not 0", this_slot());
	CK(xpd_ring_of_slot[0] == 1, "XPD slot 0 uses ring %u, not ring 0", xpd_ring_of_slot[0] ? xpd_ring_of_slot[0] - 1 : 0);
	if (this_slot() != 0 || xpd_ring_of_slot[0] != 1) { run_bad = 1; return; }
	h->tail = h->head;
	xpd_hcall_start = h->head;
	xpd_hcall_dropped0 = h->dropped;
	for (unsigned i = 0; i < 1600; i++) {
		xpd_u64 t = t0 + (xpd_u64)i * 4500000 / 1600;

		__atomic_store_n(&host_counter, t, __ATOMIC_RELAXED);
		if (xnu_hook(LINUX64_CALL_NET_RECV, 0, 0)) net_bad++;
		if ((i & 7) == 7) {
			__atomic_store_n(&host_counter, t + 1, __ATOMIC_RELAXED);
			if (xnu_hook(LINUX64_CALL_DISK_RW_PHYS, 0, 0)) disk_bad++;
		}
	}
	xpd_hcall_flush_tc = t0 + 4500000 + 1000000;
	__atomic_store_n(&host_counter, xpd_hcall_flush_tc, __ATOMIC_RELAXED);
	if (xnu_hook(LINUX64_CALL_NET_RECV, 0, 0)) flush_bad++;
	xpd_hcall_lone_tc = xpd_hcall_flush_tc + 1000000;
	__atomic_store_n(&host_counter, xpd_hcall_lone_tc, __ATOMIC_RELAXED);
	if (xnu_hook(LINUX64_CALL_NET_RECV, 0, 0)) lone_bad++;
	CK(net_bad == 0, "%d of 1600 storm NET_RECV calls did not return 0", net_bad);
	CK(disk_bad == 0, "%d of 200 DISK_RW_PHYS calls did not return 0", disk_bad);
	CK(flush_bad == 0, "the flush NET_RECV call did not return 0");
	CK(lone_bad == 0, "the lone NET_RECV call did not return 0");
	xpd_hcall_ring = h;
	run_bad = bad;
}
static int xpd_hcall_storm_after(void)
{
	struct xpd_hdr *h = xpd_hcall_ring;
	xpd_u64 end, storm_a1 = 0, flush_a1 = 0, lone_a1 = 0, last_net_tc = 0, last_net_a1 = 1;
	xpd_u64 prev_storm_tc = 0, max_storm_gap = 0;
	unsigned disk_in = 0, disk_out = 0, net_in = 0, net_out = 0, halt_in = 0, other_kind = 0, other_call = 0;
	unsigned disk_pair_bad = 0, net_pair_bad = 0, out_a1_bad = 0, disk_a1_bad = 0, storm_gap_bad = 0;
	unsigned storm_in = 0, flush_in = 0, lone_in = 0, first_other_kind = 0;
	xpd_u64 first_other = 0;
	int bad = 0;

	CK(h, "the XPD host-call storm case did not run before the halt");
	if (!h) return 1;
	end = READ_ONCE(h->head);
	CK(h->dropped - xpd_hcall_dropped0 == 0,
	    "the host-call storm dropped %llu records (start %llu, head %llu, %llu records), not 0",
	    X(h->dropped - xpd_hcall_dropped0), X(xpd_hcall_start), X(end), X(end - xpd_hcall_start));
	for (xpd_u64 i = xpd_hcall_start; i < end; i++) {
		struct xpd_rec *r = xpd_host_rec(h, i);
		struct xpd_rec *out = i + 1 < end ? xpd_host_rec(h, i + 1) : 0;

		if (r->kind != XPD_K_HCALL_IN && r->kind != XPD_K_HCALL_OUT) {
			if (!other_kind) { first_other = i; first_other_kind = r->kind; }
			other_kind++;
			continue;
		}
		if (r->kind == XPD_K_HCALL_OUT) {
			if (r->a1) out_a1_bad++;
			if (r->a0 == LINUX64_CALL_DISK_RW_PHYS) disk_out++;
			else if (r->a0 == LINUX64_CALL_NET_RECV) net_out++;
			continue;
		}
		if (r->a0 == LINUX64_CALL_DISK_RW_PHYS) {
			disk_in++;
			if (r->a1) disk_a1_bad++;
			if (!out || out->kind != XPD_K_HCALL_OUT || out->a0 != r->a0) disk_pair_bad++;
		} else if (r->a0 == LINUX64_CALL_NET_RECV) {
			net_in++;
			last_net_tc = r->tc;
			last_net_a1 = r->a1;
			if (!out || out->kind != XPD_K_HCALL_OUT || out->a0 != LINUX64_CALL_NET_RECV) net_pair_bad++;
			if (r->tc < xpd_hcall_flush_tc) {
				if (prev_storm_tc) {
					xpd_u64 gap = r->tc - prev_storm_tc;
					if (gap > max_storm_gap) max_storm_gap = gap;
					if (gap > 500000 + 2813) storm_gap_bad++;
				}
				prev_storm_tc = r->tc;
				storm_in++;
				storm_a1 += r->a1;
			} else if (r->tc == xpd_hcall_flush_tc) {
				flush_in++;
				flush_a1 = r->a1;
			} else if (r->tc == xpd_hcall_lone_tc) {
				lone_in++;
				lone_a1 = r->a1;
			}
		} else {
			other_call++;
			if (r->a0 == LINUX64_CALL_HALT) halt_in++;
		}
	}
	CK(other_kind == 0, "%u records in the host-call storm span are not HCALL_IN or HCALL_OUT (first kind %u at record %llu)",
	    other_kind, first_other_kind, X(first_other));
	CK(disk_in == 200 && disk_out == 200, "DISK_RW_PHYS has %u IN and %u OUT records, not 200 and 200", disk_in, disk_out);
	CK(disk_pair_bad == 0, "%u DISK_RW_PHYS IN records are not immediately followed by their OUT", disk_pair_bad);
	CK(disk_a1_bad == 0, "%u DISK_RW_PHYS IN records have a non-zero a1", disk_a1_bad);
	CK(net_in == net_out, "NET_RECV has %u IN and %u OUT records", net_in, net_out);
	CK(net_pair_bad == 0, "%u NET_RECV IN records are not immediately followed by their OUT", net_pair_bad);
	CK(out_a1_bad == 0, "%u HCALL_OUT records have a non-zero a1", out_a1_bad);
	CK(storm_in <= 4500 / 500 + 1, "%u storm NET_RECV IN records in 4.5 ms, more than one per 500 us plus the first", storm_in);
	CK(storm_gap_bad == 0, "%u storm NET_RECV IN gaps are over 502813 ns (largest %llu)", storm_gap_bad, X(max_storm_gap));
	CK(flush_in == 1, "%u flush NET_RECV IN records, not 1", flush_in);
	CK(lone_in == 1, "%u lone NET_RECV IN records, not 1", lone_in);
	CK(storm_a1 + flush_a1 + storm_in == 1600,
	    "storm accounting: %llu suppressed before storm INs + flush a1 %llu + %u storm INs is %llu, not 1600",
	    X(storm_a1), X(flush_a1), storm_in, X(storm_a1 + flush_a1 + storm_in));
	CK(lone_a1 == 0, "the lone NET_RECV IN has a1 %llu, not 0", X(lone_a1));
	CK(last_net_tc == xpd_hcall_lone_tc && last_net_a1 == 0,
	    "the last NET_RECV IN is at tc %llu with a1 %llu, not the lone call at tc %llu with a1 0",
	    X(last_net_tc), X(last_net_a1), X(xpd_hcall_lone_tc));
	CK(other_call == halt_in, "%u IN records of calls other than NET_RECV, DISK_RW_PHYS and HALT", other_call - halt_in);
	return bad | run_bad;
}
static int c_xpd_hcall_storm(void)
{
	xpd_image();
	host_hz = 1000000000;
	host_counter_step = 0;
	xpd_image_done();
	in_run = xpd_hcall_storm_in_run;
	return insmod(0, xpd_hcall_storm_after);
}
static int c_empty_ttbr0_unregisters_fault(void)
{
	int bad;

	small(); host_page_shift = 14;
	sym("_linux64_kernel_fault", TARGET); firmware[0].size = st->stroff + st->strsize;
	bad = insmod(-12, 0);	/* the host's contiguous allocation always fails here */
	return bad | fault_unregistered();
}

/* STARTs that find the flush already wanted do not wake its thread again */
static void disk_sync_wake_once_in_run(void)
{
	unsigned long t = 0, t1;
	long long r;
	int bad = 0, problem, w0;

	host_sync_hold = 1;
	t1 = start_sync();
	CK(t1 == 1, "the wake coalescing flush's first ticket is %lu, not 1", t1);
	CK(wait_count(&host_syncs, 1), "the first fsync did not begin");
	w0 = __atomic_load_n(&host_wakes, __ATOMIC_RELAXED);
	for (int i = 0; i < 50; i++) t = start_sync();
	CK(t == 51, "the fiftieth START's ticket is %lu, not 51", t);
	CK(host_wakes - w0 == 1, "%d wakes for 50 STARTs made while the flush thread was busy, not 1", host_wakes - w0);
	release_sync(1);
	release_sync(2);
	r = poll_until(t, 2, &problem);
	bad |= poll_ck(t, problem, 2);
	CK(r == 0, "POLL of the fiftieth START is %lld, not 0", r);
	run_bad = bad;
}
static int disk_sync_wake_once_after(void)
{
	int bad = run_bad;

	CK(host_syncs == 2, "the wake coalescing flush: %d fsyncs, not 2", host_syncs);
	return bad;
}
static int c_disk_sync_wake_once(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_wake_once_in_run;
	return insmod(0, disk_sync_wake_once_after);
}

/* the worker's snapshot is taken only after the wake flag is cleared: a START meanwhile gets the next fsync */
static void disk_sync_snapshot_in_run(void)
{
	unsigned long t1, t2;
	int bad = 0, p0;

	host_sync_ms = 1;
	hold_arm(&dk_sync_asked);
	t1 = start_sync();
	CK(t1 == 1, "the snapshot flush's first ticket is %lu, not 1", t1);
	CK(wait_held(), "the flush thread did not reach its snapshot");
	t2 = start_sync();
	CK(t2 == 2, "the START during the snapshot's ticket is %lu, not 2", t2);
	p0 = __atomic_load_n(&host_worker_parked, __ATOMIC_SEQ_CST);
	hold_release();
	CK(wait_count(&host_worker_parked, p0 + 1), "the flush thread did not park again after its snapshot");
	CK(poll_sync(t2) == 0, "a START during the flush thread's snapshot was lost: ticket %lu still %lld with the thread asleep", t2, poll_sync(t2));
	run_bad = bad;
}
static int disk_sync_snapshot_after(void)
{
	int bad = run_bad;

	CK(host_syncs == 2, "the snapshot flush: %d fsyncs, not 2", host_syncs);
	return bad;
}
static int c_disk_sync_snapshot(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_snapshot_in_run;
	return insmod(0, disk_sync_snapshot_after);
}

/* the error of a failed fsync is visible before the fsync's ticket can finish */
static void disk_sync_error_first_in_run(void)
{
	unsigned long t;
	int bad = 0;

	host_sync = -5;
	hold_arm(&dk_sync_done);
	t = start_sync();
	CK(t == 1, "the error-publication flush's ticket is %lu, not 1", t);
	CK(wait_held(), "the flush thread did not finish its fsync");
	CK(poll_sync(t) == -5, "POLL saw the flush done before its error: %lld", poll_sync(t));
	hold_release();
	run_bad = bad;
}
static int disk_sync_error_first_after(void)
{
	int bad = run_bad;

	CK(host_syncs == 1, "the error-publication flush: %d fsyncs, not 1", host_syncs);
	return bad;
}
static int c_disk_sync_error_first(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_error_first_in_run;
	return insmod(0, disk_sync_error_first_after);
}

/* STARTs made while one fsync runs are all for the next one: the running fsync answers none of them */
static void disk_sync_shared_in_run(void)
{
	unsigned long t1, t2, t3;
	long long r;
	int bad = 0, problem;

	host_sync_hold = 1;
	t1 = start_sync();
	CK(wait_count(&host_syncs, 1), "the first fsync did not begin");
	t2 = start_sync(); t3 = start_sync();
	CK(t1 == 1 && t2 == 2 && t3 == 3, "the three tickets are %lu, %lu, %lu, not 1, 2, 3", t1, t2, t3);
	CK(poll_sync(t1) == 1 && poll_sync(t2) == 1 && poll_sync(t3) == 1, "a ticket whose fsync has not finished is not 1");
	CK(poll_sync(0) == -22 && poll_sync(4) == -22, "POLL of a ticket the host did not give is not -EINVAL");
	release_sync(1);
	r = poll_until(t1, 1, &problem);
	bad |= poll_ck(t1, problem, 1);
	CK(r == 0, "POLL of the first ticket is %lld, not 0", r);
	CK(poll_sync(t2) == 1 && poll_sync(t3) == 1, "the running fsync answered a START made while it ran");
	CK(wait_count(&host_syncs, 2), "the second fsync did not begin");
	CK(poll_sync(t2) == 1 && poll_sync(t3) == 1, "the held second fsync answered a ticket early");
	release_sync(2);
	r = poll_until(t2, 2, &problem);
	bad |= poll_ck(t2, problem, 2);
	CK(r == 0, "POLL of the second ticket is %lld, not 0", r);
	r = poll_until(t3, 2, &problem);
	bad |= poll_ck(t3, problem, 2);
	CK(r == 0, "POLL of the third ticket is %lld, not 0", r);
	run_bad = bad;
}
static int disk_sync_shared_after(void)
{
	int bad = run_bad;

	CK(host_syncs == 2, "three flushes with two during the first: %d fsyncs, not 2", host_syncs);
	return bad;
}
static int c_disk_sync_shared(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_shared_in_run;
	return insmod(0, disk_sync_shared_after);
}

/* four threads as XNU's CPUs: tickets are distinct, each answered by an fsync begun after its START */
struct cpu_flush { int bad, created; unsigned long ticket[50]; };
static void *cpu_flush(void *p)
{
	struct cpu_flush *a = p;

	for (int i = 0; i < 50; i++) {
		int begun = __atomic_load_n(&host_syncs, __ATOMIC_SEQ_CST), problem;
		unsigned long t = start_sync();
		long long r = poll_until(t, begun + 1, &problem);

		a->ticket[i] = t;
		if (problem || r) a->bad++;
	}
	return 0;
}
static void disk_sync_cpus_in_run(void)
{
	struct cpu_flush a[4];
	pthread_t th[4];
	int bad = 0, seen[201] = { 0 }, range = 0, repeated = 0, distinct = 0;

	host_sync_ms = 1;
	memset(a, 0, sizeof(a));
	for (int i = 0; i < 4; i++) {
		if (!pthread_create(&th[i], 0, cpu_flush, &a[i])) a[i].created = 1;
		else CK(0, "could not make CPU flusher %d", i);
	}
	for (int i = 0; i < 4; i++)
		if (a[i].created) pthread_join(th[i], 0);
	for (int i = 0; i < 4; i++)
		CK(!a[i].bad, "CPU flusher %d had %d bad rounds", i, a[i].bad);
	for (int i = 0; i < 4; i++)
		for (int j = 0; j < 50; j++) {
			unsigned long t = a[i].ticket[j];

			if (t < 1 || t > 200) { range++; continue; }
			seen[t]++;
		}
	for (int i = 1; i <= 200; i++) {
		if (seen[i] == 1) distinct++;
		else if (seen[i] > 1) repeated++;
	}
	CK(!range && distinct == 200 && !repeated, "the tickets are not exactly 1..200 each once (%d out of range, %d distinct, %d repeated)",
	    range, distinct, repeated);
	run_bad = bad;
}
static int disk_sync_cpus_after(void)
{
	int bad = run_bad;

	CK(host_syncs >= 1 && host_syncs <= 200, "%d fsyncs for 200 tickets, not between 1 and 200", host_syncs);
	return bad;
}
static int c_disk_sync_cpus(void)
{
	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_cpus_in_run;
	return insmod(0, disk_sync_cpus_after);
}

/* without a disk there is no flush thread; START's ticket is 0 and POLL is -ENXIO */
static void disk_sync_start_none_in_run(void)
{
	u64_t t = 77;
	int bad = 0;

	xnu_call(LINUX64_CALL_DISK_SYNC_START, (unsigned long)&t, 0);
	CK(t == 0, "START without a disk left ticket %llu, not 0", X(t));
	CK(poll_sync(0) == -6 && poll_sync(1) == -6, "POLL without a disk is not -ENXIO");
	CK(host_syncs == 0, "%d fsyncs without a disk", host_syncs);
	CK(host_workers == 0, "%d flush threads without a disk", host_workers);
	run_bad = bad;
}
static int disk_sync_start_none_after(void) { return run_bad; }
static int c_disk_sync_start_none(void)
{
	small(); in_run = disk_sync_start_none_in_run;
	return insmod(0, disk_sync_start_none_after);
}

/* ending the run waits for the flush's thread, so its file is not closed under a running fsync */
static void disk_sync_unload_in_run(void)
{
	unsigned long t;
	int bad = 0;

	host_sync_ms = 300;
	t = start_sync();
	CK(t == 1, "the flush's ticket is %lu, not 1", t);
	CK(wait_count(&host_syncs, 1), "the slow fsync did not begin");
	run_bad = bad;
}
static int disk_sync_unload_after(void) { return run_bad; }
static int c_disk_sync_unload(void)
{
	int bad;

	small(); host_files = 1; disk = "/var/tmp/disk.img"; in_run = disk_sync_unload_in_run;
	bad = insmod(0, disk_sync_unload_after);
	CK(host_syncs == 1, "the unload flush: %d fsyncs begun, not 1", host_syncs);
	CK(host_syncs_done == 1, "the unload flush: %d fsyncs done, not 1", host_syncs_done);
	CK(!host_closed_syncing, "the disk was closed with its fsync still running");
	return bad;
}

/* input_in: whole records appended since the load, then 0 while none wait, a read error as it is (the next read starts
 * where it would have); without it, -ENODEV */
static long input_read(void *buf, unsigned long len)
{
	struct linux64_buf_req q = { .buf = buf, .len = len, .result = 1 };

	xnu_call(LINUX64_CALL_INPUT_READ, (unsigned long)&q, 0);
	return (long)q.result;
}
static int input_events(void)
{
	static const struct { unsigned short type, code; int value; } ev[] = { { 1, 30, 1 }, { 0, 0, 0 }, { 1, 30, 0 } };
	unsigned char buf[20];
	long n;
	int bad = 0;

	host_in = ev; host_in_len = sizeof(ev) - 4;	/* the third record half written */
	n = input_read(buf, sizeof(buf));
	CK(n == 16 && !memcmp(buf, ev, 16), "the first read: %ld bytes, not the first two records", n);
	n = input_read(buf, sizeof(buf));
	CK(n == 0, "with half a record waiting: %ld, not 0", n);
	host_in_len = sizeof(ev);
	n = input_read(buf, sizeof(buf));
	CK(n == 8 && !memcmp(buf, &ev[2], 8), "the third record once whole: %ld bytes", n);
	CK(input_read(buf, sizeof(buf)) == 0, "with none waiting: not 0");
	host_in_len = sizeof(ev) + sizeof(ev);	/* three more records (the same again) */
	host_in = memcpy(malloc(host_in_len), ev, sizeof(ev)); memcpy((char *)host_in + sizeof(ev), ev, sizeof(ev));
	host_in_err = -12;			/* the host's read fails for once (-ENOMEM) */
	CK((n = input_read(buf, sizeof(buf))) == -12, "a read error: %ld, not -12", n);
	host_in_err = 0;
	n = input_read(buf, sizeof(buf));
	CK(n == 16 && !memcmp(buf, ev, 16), "after the read error, the records it did not read: %ld bytes", n);
	free((void *)host_in);
	return bad;
}
static int c_input(void) { small(); host_files = 1; input_in = "/var/tmp/input"; return insmod(0, input_events); }
static int no_input(void)
{
	unsigned char buf[64];
	long n = input_read(buf, sizeof(buf));
	int bad = 0;

	CK(n == -19, "without input_in: %ld, not -ENODEV", n);
	return bad;
}
static int c_input_none(void) { small(); return insmod(0, no_input); }

/*
 * The console's input is what a host process wrote to channel 0 (the module's own end of it, open from the load to the
 * unload): as much as is asked for, then the rest, then 0. One process after another writes there, each one's close the
 * end of a stream: the module, having read all of one, begins again without closing its end, and only then does the next
 * process's write go. XNU does not get at that channel.
 */
static long chan_op(unsigned int chan, unsigned int op, void *buf, unsigned long len, struct linux64_chan_req *state)
{
	struct linux64_chan_req q = { .chan = chan, .op = op, .buf = buf, .len = len, .result = 1 };

	xnu_call(LINUX64_CALL_CHAN, (unsigned long)&q, 0);
	if (state) *state = q;
	return (long)q.result;
}
static long console_read(void *buf, unsigned long len)
{
	struct linux64_buf_req q = { .buf = buf, .len = len, .result = 1 };

	xnu_call(LINUX64_CALL_CONSOLE_READ, (unsigned long)&q, 0);
	return (long)q.result;
}
static int console_typed(void)
{
	char buf[8];
	long n;
	int bad = 0;

	CK(host_chan[0].foreign, "the module has not opened channel 0");
	host_chan[0].closes = 0;
	CK((n = console_read(buf, sizeof(buf))) == 0, "nothing typed yet: %ld, not 0", n);
	dev_open(0, 1); dev_writes(0, "ls\n"); dev_open(0, 0);	/* as `printf 'ls\n' > /dev/xnu-chan0` leaves it */
	CK((n = console_read(buf, 2)) == 2 && !memcmp(buf, "ls", 2), "two bytes asked of three typed: %ld", n);
	CK((n = console_read(buf, sizeof(buf))) == 1 && buf[0] == '\n', "the third: %ld", n);
	dev_open(0, 1);			/* the next process is there before the module has read the end of the first one's stream */
	CK(host_chan[0].hup && !dev_writes(0, "ps\n"), "its write goes while the first stream's end is not read");
	CK((n = console_read(buf, sizeof(buf))) == 0, "none left: %ld, not 0", n);
	CK(!host_chan[0].hup && host_chan[0].foreign && !host_chan[0].closes && !host_chan[0].dev_hup,
	    "having read the end of the stream, the module did not begin again in one step (%d closes)", host_chan[0].closes);
	for (int i = 0; i < 3; i++) {	/* and so on, one process after another */
		CK(dev_writes(0, "ps\n"), "process %d's write does not go", i);
		dev_open(0, 0);
		dev_open(0, 1);
		CK((n = console_read(buf, sizeof(buf))) == 3 && !memcmp(buf, "ps\n", 3), "what process %d typed: %ld", i, n);
		CK(host_chan[0].hup, "with its bytes read but not yet the end of its stream, the module began again");
		CK((n = console_read(buf, sizeof(buf))) == 0 && !host_chan[0].hup && !host_chan[0].closes, "the end of process %d's stream: %ld", i, n);
	}
	CK((n = chan_op(0, LINUX64_CHAN_OP_OPEN, 0, 0, 0)) == -16, "XNU opening the console's channel: %ld, not -EBUSY", n);
	CK(dev_writes(0, "x"), "the write does not go");
	CK((n = chan_op(0, LINUX64_CHAN_OP_READ, buf, sizeof(buf), 0)) == -9 && host_chan[0].in_len == 1, "XNU reading it: %ld, not -EBADF", n);
	dev_open(0, 0);
	return bad;
}
static int c_console(void)
{
	int bad;

	small(); bad = insmod(0, console_typed);
	if (host_chan[0].foreign) { printf("test: channel 0 is still open after the unload\n"); bad = 1; }
	return bad;
}

/*
 * One of XNU's channels (LINUX64_CALL_CHAN on channel 1), the host answering as fki does: its ops' results are fki's,
 * a write that only partly fits and one that does not at all included; the device's open, close and open again are in
 * its state; a channel is XNU's from its open to its close, and what XNU left open is closed with the module.
 */
static int chan_ops(void)
{
	struct linux64_chan_req st;
	char buf[16];
	long n;
	int bad = 0;

	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, 0)) == -9, "the state of a channel XNU has not opened: %ld, not -EBADF", n);
	CK((n = chan_op(FKI_CHANNELS, LINUX64_CHAN_OP_OPEN, 0, 0, 0)) == -19, "opening a channel the host has not: %ld, not -ENODEV", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_OPEN, 0, 0, 0)) == 0 && host_chan[1].foreign, "open: %ld", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_OPEN, 0, 0, 0)) == -16, "a second open: %ld, not -EBUSY", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_WRITE, "abc", 3, 0)) == -32, "a write before the device is open: %ld, not -EPIPE", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == 0 && !st.in && !st.out, "the state then: %ld, in %llu out %llu", n, X(st.in), X(st.out));
	dev_open(1, 1);
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == LINUX64_CHAN_OPEN && !st.in && st.out == 8,
	    "the state with the device open: %ld, in %llu out %llu", n, X(st.in), X(st.out));
	CK((n = chan_op(1, LINUX64_CHAN_OP_WRITE, "01234", 5, 0)) == 5, "5 bytes into room for 8: %ld", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_WRITE, "56789", 5, 0)) == 3, "5 more into room for 3: %ld, not the 3 that fit", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_WRITE, "89", 2, 0)) == 0, "into a full ring: %ld, not 0", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == LINUX64_CHAN_OPEN && st.out == 0, "its state: %ld, out %llu", n, X(st.out));
	CK(host_chan[1].out_len == 8 && !memcmp(host_chan[1].out, "01234567", 8), "the device has not the 8 bytes written, in order");
	host_chan[1].out_len = 6;	/* the device read two */
	CK((n = chan_op(1, LINUX64_CHAN_OP_WRITE, "89a", 3, 0)) == 2, "3 bytes into room for 2: %ld", n);
	dev_writes(1, "hello");
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == LINUX64_CHAN_OPEN && st.in == 5, "5 bytes waiting: state %ld, in %llu", n, X(st.in));
	CK((n = chan_op(1, LINUX64_CHAN_OP_READ, buf, 2, 0)) == 2 && !memcmp(buf, "he", 2), "a read of 2: %ld", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_READ, buf, sizeof(buf), 0)) == 3 && !memcmp(buf, "llo", 3), "a read of the rest: %ld", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_READ, buf, sizeof(buf), 0)) == 0, "a read with none waiting: %ld, not 0", n);
	dev_writes(1, "bye"); dev_open(1, 0);	/* the device's last words, and its close */
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == LINUX64_CHAN_HUP && st.in == 3 && !st.out,
	    "the device closed with 3 bytes unread: state %ld, in %llu out %llu", n, X(st.in), X(st.out));
	CK((n = chan_op(1, LINUX64_CHAN_OP_WRITE, "x", 1, 0)) == -32, "a write to the closed device: %ld, not -EPIPE", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_READ, buf, sizeof(buf), 0)) == 3 && !memcmp(buf, "bye", 3), "what it wrote before it closed: %ld", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == LINUX64_CHAN_HUP && !st.in, "the end of the stream: state %ld, in %llu", n, X(st.in));
	dev_open(1, 1);			/* the host's process is back: the stream that is over stays over */
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == (LINUX64_CHAN_OPEN | LINUX64_CHAN_HUP) && !st.in && !st.out,
	    "the device open again: state %ld, in %llu out %llu", n, X(st.in), X(st.out));
	CK((n = chan_op(1, LINUX64_CHAN_OP_WRITE, "x", 1, 0)) == -32, "a write then: %ld, not -EPIPE", n);
	CK((n = chan_op(1, 99, 0, 0, 0)) == -22, "an op that is none: %ld, not -EINVAL", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_CLOSE, 0, 0, 0)) == 0 && !host_chan[1].foreign, "close: %ld", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_READ, buf, sizeof(buf), 0)) == -9, "a read after the close: %ld, not -EBADF", n);
	CK((n = chan_op(1, LINUX64_CHAN_OP_OPEN, 0, 0, 0)) == 0, "open again: %ld", n);	/* and left open */
	CK((n = chan_op(1, LINUX64_CHAN_OP_STATE, 0, 0, &st)) == LINUX64_CHAN_OPEN && st.out == 8, "a new stream with the process that is back: state %ld, out %llu",
	    n, X(st.out));
	return bad;
}
static int c_chan(void)
{
	int bad;

	small(); bad = insmod(0, chan_ops);
	if (host_chan[1].foreign) { printf("test: the channel XNU left open is still open after the unload\n"); bad = 1; }
	return bad;
}

/*
 * The host's events (fki_events()) reach XNU at the return of a call on its CPU 0, while it runs: the events of the
 * channels XNU has open, in its linux64_host_events, with that CPU's linux64_ipi_pending word, after whatever call it
 * was. Nothing is written where there is no event, or none of XNU's. The run over, XNU's channels are closed.
 */
static void events_in_run(void)
{
	volatile unsigned int *events = (void *)(region.va + EVENTS), *pending = (void *)(region.va + PENDING);
	long long r;
	struct linux64_chan_req q = { .chan = 1, .op = LINUX64_CHAN_OP_OPEN, .result = 1 };
	int bad = 0;

	host_events = FKI_EVENT_CHAN(1);
	xnu_hook(LINUX64_CALL_IDLE, 0, 0);
	CK(!*events && !pending[0], "an event of a channel XNU has not opened: events %#x, pending %u", *events, pending[0]);
	CK(!host_events, "... and it was left pending in the host (it is nobody's: taken and dropped)");
	xnu_hook(LINUX64_CALL_CHAN, (unsigned long)&q, 0);
	CK(q.result == 0 && !*events && !pending[0], "the open, with no event: result %lld, events %#x, pending %u", (long long)q.result, *events, pending[0]);
	host_events = FKI_EVENT_CHAN(0) | FKI_EVENT_CHAN(1);	/* the console's channel too: the module's own */
	xnu_hook(LINUX64_CALL_IDLE, 0, 0);
	CK(*events == LINUX64_EVENT_CHAN(1) && pending[0] == 1, "after an idle call: events %#x, pending %u", *events, pending[0]);
	*events = 0; pending[0] = 0;	/* XNU took them */
	host_events = FKI_EVENT_CHAN(1);
	xnu_hook(LINUX64_CALL_PREEMPTED, 1, 0);
	CK(*events == LINUX64_EVENT_CHAN(1) && pending[0] == 1, "after a preempted call: events %#x, pending %u", *events, pending[0]);
	pending[0] = 0;			/* an event XNU has not taken yet stays */
	host_events = FKI_EVENT_CHAN(0);
	xnu_hook(LINUX64_CALL_DISK_SYNC, (unsigned long)&r, 0);
	CK(*events == LINUX64_EVENT_CHAN(1) && !pending[0], "the console's event alone: events %#x, pending %u", *events, pending[0]);
	*events = 0;
	host_events = FKI_EVENT_CHAN(1);
	xnu_hook(LINUX64_CALL_DISK_SYNC, (unsigned long)&r, 0);	/* a call that lets Linux run: what raised the event may have run then */
	CK(*events == LINUX64_EVENT_CHAN(1) && pending[0] == 1, "after a disk call: events %#x, pending %u", *events, pending[0]);
	*events = 0; pending[0] = 0;
	xnu_hook(LINUX64_CALL_DISK_SYNC, (unsigned long)&r, 0);
	CK(!*events && !pending[0], "a call with no event: events %#x, pending %u", *events, pending[0]);
	run_bad = bad;
}
static int events_after(void)
{
	int bad = run_bad;

	CK(!host_chan[1].foreign, "the run is over and XNU's channel is still open");
	return bad;
}
static int c_events(void) { small(); in_run = events_in_run; return insmod(0, events_after); }
static int c_no_events(void)
{
	small();
	for (char *n = (char *)file + st->stroff; n < (char *)file + st->stroff + st->strsize; n += strlen(n) + 1)
		if (!strcmp(n, "_linux64_host_events")) n[1] = 'L';
	return insmod(-22, 0) || !strstr(last_log, "_linux64_host_events");
}

/*
 * A CPU ending the run via LINUX64_CALL_PANIC sets stop_run, commits the stop, and kicks every other running CPU so
 * another CPU's next upcall (such as linux64_spin_relax's LINUX64_CALL_PREEMPTED) returns 1 immediately.
 */
static void panic_stops_all_in_run(void)
{
	int bad = 0;

	cpu_running[1] = 1;
	cpu_running[2] = 1;
	host_kicked_mask = 0;
	CK(xnu_hook(LINUX64_CALL_PANIC, (unsigned long)"test panic", 0) == 1, "panic upcall did not return 1");
	CK(stop_run == 1, "panic did not set stop_run");
	CK((stop_state & STOP_COMMIT) != 0, "panic did not set STOP_COMMIT");
	CK(host_kicked_mask == ((1u << 1) | (1u << 2)), "panic kicked mask %#x, expected 0x6", host_kicked_mask);
	CK(xnu_hook(LINUX64_CALL_PREEMPTED, 1, 0) == 1, "subsequent preempted upcall after panic did not return 1");
	cpu_running[1] = 0;
	cpu_running[2] = 0;
	run_bad = bad;
}
static int panic_stops_all_after(void) { return run_bad; }
static int c_panic_stops_all(void)
{
	small(); sym("_linux64_cpu_entry", TARGET); firmware[0].size = st->stroff + st->strsize;
	host_cpus = 4; cpus = 4; in_run = panic_stops_all_in_run;
	return insmod(0, panic_stops_all_after);
}

/* what a load is refused for, with nothing left held: no image; a kernel without the hook; one built for another linux64_abi.h */
static int c_no_image(void) { small(); blobs(4096, 4096); firmware[0].name = "elsewhere"; return insmod(-2, 0); }
static int c_no_hook(void)
{
	small();
	for (char *n = (char *)file + st->stroff; n < (char *)file + st->stroff + st->strsize; n += strlen(n) + 1)
		if (!strcmp(n, "_linux64_hook")) n[1] = 'L';
	return insmod(-2, 0);
}
static int c_abi(void)
{
	small(); *(u32_t *)(file + PG + 0x100) = LINUX64_ABI_VERSION + 1;
	return insmod(-22, 0) || strncmp(last_log, "xnu: LINUX64_ABI_VERSION expected by host", 41) != 0;
}
_Static_assert(LINUX64_ABI_VERSION == 13, "linux64_abi.h's ABI is 13");
static int c_abi_12(void)
{
	small(); *(u32_t *)(file + PG + 0x100) = 12;
	return insmod(-22, 0) || strncmp(last_log, "xnu: LINUX64_ABI_VERSION expected by host", 41) != 0;
}
static int c_abi_9(void)
{
	small(); *(u32_t *)(file + PG + 0x100) = 9;
	return insmod(-22, 0) || strncmp(last_log, "xnu: LINUX64_ABI_VERSION expected by host", 41) != 0;
}

/* the framebuffer; the VM page size; the counter's rate; the user's boot-args */
static int c_fb_none(void) { small(); fb_height = want.fb_h = 0; return insmod(0, handed); }
static int c_fb_odd(void) { small(); fb_width = want.fb_w = 1366; fb_height = want.fb_h = 767; return insmod(0, handed); }
static int c_fb_neg(void) { small(); fb_width = want.fb_w = -1280; return insmod(0, handed); }
static int c_vm4k(void) { small(); vm16k = want.vm16k = 0; return insmod(0, handed); }
static int c_hz(void) { small(); host_hz = 1000000000; return insmod(0, handed); }	/* Armv8.6's 1 GHz counter */
static int c_args(void)
{
	small(); bootargs = (char *)(want.args = "amfi_get_out_of_my_way=1 debug=0x14e serial=3 lp-sip0=2050");
	return insmod(0, handed);
}
static int c_args_edge(void)	/* the longest bootargs that fit: the line's 1023 characters used to the last */
{
	static char a[1024];
	int err;

	small();
	memset(a, 'a', sizeof(a) - 1);
	for (int n = 1023; n > 800; n--) {	/* the first length the module takes */
		a[n] = 0; bootargs = (char *)(want.args = a);
		if ((err = xnu_init()) == 0) {
			unsigned long len = strlen((const char *)entered.arg + XR_BA_COMMANDLINE);
			int r = handed() || len != XR_BOOT_LINE_LENGTH - 1;

			if (r) printf("test: bootargs of %d characters were taken, and the command line is %lu long\n", n, len);
			xnu_exit();
			return r || held;
		}
		if (err != -22 || held) { printf("test: xnu_init returned %d for bootargs of %d characters (%d held)\n", err, n, held); return 1; }
	}
	return 1;
}

/* an EL0 host (FKI_CAP_EL0): the kernel is told so, its upcall is the EL0 one, and its EL1-only instructions are gone */
static int el0_words(void)
{
	const u32_t *w = (const u32_t *)(region.va + PG + 0x40);
	int r = handed();

	if (w[0] == 0xd503201f && w[1] == 0xd2800009) return r;
	printf("test: the kernel's brk #0xff00 and mrs x9, ID_AA64PFR0_EL1 are %#x and %#x on an EL0 host\n", w[0], w[1]);
	return 1;
}
static int c_el0_handed(void)
{
	small(); host_caps = FKI_CAP_EL0 | FKI_CAP_PAC | FKI_CAP_EXEC_ONLY;
	*(u32_t *)(file + PG + 0x40) = 0xd43fe000; *(u32_t *)(file + PG + 0x44) = 0xd5380409;	/* brk #0xff00; mrs x9, ID_AA64PFR0_EL1 */
	return insmod(0, el0_words);
}
static int c_el0_nopac(void) { small(); host_caps = FKI_CAP_EL0; return insmod(-95, 0); }

/* ram_mb: XNU's memory after the image and the boot data, as much as XNU can manage */
static int c_ram_bad(void)
{
	static const int no[] = { 0, -1, 65537, 0x7fffffff, (int)0x80000000 };

	for (unsigned i = 0; i < sizeof(no) / sizeof(no[0]); i++) {
		small(); ram_mb = no[i];
		if (insmod(-22, 0)) { printf("test: (ram_mb=%d)\n", no[i]); return 1; }
	}
	return 0;
}
static int c_ram_55g(void) { small(); ram_mb = 55 << 10; host_head = 8 << 20; return insmod(0, handed); }
static int said_ram(void)
{
	if (!strstr(last_log, "ram_mb")) { printf("test: the last log line does not name ram_mb: \"%s\"\n", last_log); return 1; }
	return 0;
}
static int c_ram_56g(void)	/* arm_vm_init's limit: half of the kernel's address window */
{
	small(); ram_mb = 56 << 10; host_head = 8 << 20;
	return insmod(-22, handed) || said_ram();
}
static int c_ram_56g_less(void)	/* 1 MB below it: over it with the image and the boot data */
{
	small(); ram_mb = (56 << 10) - 1; host_head = 8 << 20;
	return insmod(-22, handed) || said_ram();
}

/*
 * Mode 3's boot data: build_boot as run_m2b and run_m2b_el0 call it, for an image at its link address in a window that
 * starts on the 2 MiB boundary below it, on memory with a physical address of its own. (Not through xnu_init: the window
 * is at the kernel's own addresses.) The memory behind it is what mode 3 asks the host for without ram_mb: the image, the
 * boot data's room and what the RAM disk, the trust cache and the framebuffer take, each in whole 16 KB pages.
 */
static unsigned long pages16k(unsigned long n) { return (n + 0x3fff) & ~0x3fffUL; }
static int c_mode3_data(void)
{
	const unsigned long image_off = KV & 0x1fffff, image_size = 3 * PG;
	unsigned long head;
	struct boot_args_v2 *ba;

	blobs(3 * 4096, 777); cpus = want.cpus = 2;
	rd_data = firmware[1].data; rd_size = firmware[1].size; tc_data = firmware[2].data; tc_size = firmware[2].size;	/* as xnu_init reads them */
	head = image_off + image_size + 0x60000 + pages16k(rd_size) + pages16k(tc_size + 8) + pages16k(1280 * 800 * 4);
	region.va = calloc(1, head); region.size = head + (2048UL << 20);
	ba = build_boot(region.va, 0x8c0000000ULL, region.size, image_off, image_size);
	entered.arg = (unsigned long)ba;
	if (!ba || xr_ba64(ba, XR_BA_PHYSBASE) != 0x8c0000000ULL) { printf("test: build_boot: no boot arguments for memory at 0x8c0000000\n"); return 1; }
	return boot_data(image_off + image_size);
}

/* mode 3 through xnu_init, as far as its memory: what it asks the host for (the test's host has none) */
static int mode3(int el0, int mb, int err, u64_t ask)
{
	unsigned long n = collection();

	firmware[0].name = image; firmware[0].data = file; firmware[0].size = n;
	mode = 3; ram_mb = mb; fb_width = 0; asked = 0;
	if (el0) host_caps = FKI_CAP_EL0 | FKI_CAP_PAC;
	if (insmod(err, 0)) return 1;
	if (asked != ask) { printf("test: mode 3 asked the host for %#llx bytes, not %#llx\n", X(asked), X(ask)); return 1; }
	return 0;
}
#define M3_HEAD ((KV & 0x1fffff) + 4 * PG + 0x60000)	/* the collection in its window, the boot data's room */
static int c_mode3_ask(void) { return mode3(0, 4096, -12, M3_HEAD + (4096ULL << 20)); }
static int c_mode3_ask_el0(void) { return mode3(1, 4096, -12, M3_HEAD + (4096ULL << 20)); }
static int c_mode3_56g(void) { return mode3(0, 56 << 10, -22, 0) || said_ram(); }
static int c_mode3_56g_el0(void) { return mode3(1, 56 << 10, -22, 0) || said_ram(); }
static int c_mode3_55g(void) { return mode3(0, 55 << 10, -12, M3_HEAD + (55ULL << 30)); }
static int said(const char *what)	/* the last log line has these words */
{
	if (!strstr(last_log, what)) { printf("test: the last log line is \"%s\", not \"%s\"\n", last_log, what); return 1; }
	return 0;
}
/* the guest slot: attached before XNU's memory is asked for, detached when the load fails after it */
static int slot_case(int slot, int n, const int *list, int err, u64_t ask)
{
	xnu_gslot = slot; cpus = n; cpu_list_n = list ? n : 0;
	for (int i = 0; list && i < n; i++) cpu_list[i] = list[i];
	if (mode3(0, 4096, err, ask)) return 1;
	if (err == -22) return attached.held != 0 || attached.n != 0 ? (printf("test: a refused slot was attached\n"), 1) : 0;
	if (attached.held || attached.slot != slot || attached.n != n || attached.cpu0 != (list ? list[0] : -1) ||
	    attached.lo != XNU_VA_LO || attached.hi != XNU_VA_HI) {
		printf("test: slot %d attached as %d (held %d) on %d CPUs from %d, [%#lx, %#lx)\n", slot, attached.slot, attached.held,
		       attached.n, attached.cpu0, attached.lo, attached.hi);
		return 1;
	}
	return 0;
}
static int c_slot0(void) { return slot_case(0, 3, 0, -12, M3_HEAD + (4096ULL << 20)); }
static int c_slot1(void)
{
	static const int list[] = { 5, 6 };

	if (slot_case(1, 2, list, -12, M3_HEAD + (4096ULL << 20))) return 1;
	if (strncmp(last_log, "g1 xnu: ", 8)) { printf("test: slot 1's last line is \"%s\", not g1's\n", last_log); return 1; }
	return 0;
}
static int c_slot_nolist(void) { return slot_case(2, 2, 0, -22, 0) || said("a slot other than 0 runs on the CPUs in cpu_list"); }
static int c_slot_list_short(void) { static const int list[] = { 5, 6 }; xnu_gslot = 1; cpus = 3; cpu_list_n = 2;
	cpu_list[0] = list[0]; cpu_list[1] = list[1]; return mode3(0, 4096, -22, 0) || said("cpu_list names one Linux CPU for each of cpus"); }

/* ---- a kernel collection: its entries, its symbols, where it is placed, and what an EL0 host patches in it ---- */

/*
 * A collection whose kernel and corecrypto have code of their own. The words an EL0 host must change (a UBSan trap to
 * a nop, a read of ID_AA64ISAR0_EL1 or ID_AA64PFR0_EL1 to a move of 0) and, next to them, the ones it must not: other
 * traps and ID registers, the same words in sections that are not code, in a segment that is not executable, and right
 * outside a code section. corecrypto has two ID register reads and _fipspost_post_integrity. Returns the file's size.
 */
#define BRK 0xd43fe000u		/* brk #0xff00 */
#define NOP 0xd503201fu
static const struct { unsigned long off; u32_t before, after; } words[] = {
	/* the kernel's __TEXT_EXEC,__text: 4 * PG + 0x100, 0x200 bytes */
	{ 4 * PG + 0xfc, BRK, BRK },			/* the word before the section */
	{ 4 * PG + 0x100, BRK, NOP },			/* its first */
	{ 4 * PG + 0x104, 0xd4200000 | 0xff01 << 5, 0xd4200000 | 0xff01 << 5 },	/* brk #0xff01 */
	{ 4 * PG + 0x108, 0xd5380600 | 3, 0xd2800000 | 3 },	/* mrs x3, ID_AA64ISAR0_EL1 */
	{ 4 * PG + 0x10c, 0xd5380400 | 30, 0xd2800000 | 30 },	/* mrs x30, ID_AA64PFR0_EL1 */
	{ 4 * PG + 0x110, 0xd5380620, 0xd5380620 },		/* mrs x0, ID_AA64ISAR1_EL1 */
	{ 4 * PG + 0x114, 0xd5380700, 0xd5380700 },		/* mrs x0, ID_AA64MMFR0_EL1 */
	{ 4 * PG + 0x118, 0xd5180600, 0xd5180600 },		/* msr ID_AA64ISAR0_EL1, x0 (not a read) */
	{ 4 * PG + 0x2fc, BRK, NOP },			/* its last */
	{ 4 * PG + 0x300, BRK, BRK },			/* the word after it */
	{ 4 * PG + 0x400, BRK, BRK },			/* __TEXT_EXEC,__const: not code */
	{ 4 * PG + 0x404, 0xd5380601, 0xd5380601 },
	{ 4 * PG + 0x500, BRK, NOP },			/* __TEXT_EXEC,__stubs: S_ATTR_SOME_INSTRUCTIONS */
	{ 6 * PG + 0x100, BRK, BRK },			/* __DATA,__text: flagged as code in a segment that is not executable */
	{ 6 * PG + 0x104, 0xd5380400, 0xd5380400 },
	/* corecrypto's __TEXT_EXEC,__text: 5 * PG, a page */
	{ 5 * PG + 0x10, 0xd5380600 | 8, 0xd2800000 | 8 },
	{ 5 * PG + 0x20, 0xd5380400 | 9, 0xd2800000 | 9 },
	{ 5 * PG + 0x80, 0xd503237f, 0xd503237f },		/* _fipspost_post_integrity: pacibsp, */
	{ 5 * PG + 0x84, 0xa9bf7bfd, 0xa9bf7bfd },		/* stp x29, x30, [sp, #-16]!, */
	{ 5 * PG + 0x88, 0x910003fd, 0x910003fd },		/* mov x29, sp */
};
#define FIPS (5 * PG + 0x80)
static unsigned long kc(void)
{
	struct seg64 *s;

	memset(file, 0, sizeof(file));
	header(0, MH_FILESET);
	seg("__TEXT", 0, 4 * PG, 1);
	seg("__TEXT_EXEC", 4 * PG, 2 * PG, 5);
	seg("__DATA", 6 * PG, PG, 3);
	entry("com.apple.kernel", PG);
	entry("com.apple.kec.corecrypto", 2 * PG);
	entry("com.apple.kernel.not", 3 * PG);		/* names that only begin, or go on, as the two the module looks for */
	header(3 * PG, 11);
	header(PG, 2);
	seg("__TEXT", PG, PG, 1);
	s = seg("__TEXT_EXEC", 4 * PG, PG, 5);
	sect(s, "__text", KV + 4 * PG + 0x100, 0x200, S_ATTR_PURE_INSTRUCTIONS);
	sect(s, "__const", KV + 4 * PG + 0x400, 0x100, 0);
	sect(s, "__stubs", KV + 4 * PG + 0x500, 0x10, S_ATTR_SOME_INSTRUCTIONS);
	sect(seg("__DATA", 6 * PG, PG, 3), "__text", KV + 6 * PG + 0x100, 0x100, S_ATTR_PURE_INSTRUCTIONS);
	symtab(7 * PG);
	sym("_arm_init_tramp", KV + 4 * PG + 0x200);
	sym("_arm_init", KV + 4 * PG + 0x100);
	sym("_arm", KV + 4 * PG + 0x280);
	sym("_linux64_hook", KV + 6 * PG);
	sym("_outside", KV + 9 * PG);			/* a value past the image */
	sym("_undefined", KV + 6 * PG + 8);
	((struct nlist64 *)(file + st->symoff))[st->nsyms - 1].n_type = 0x01;	/* N_UNDF | N_EXT */
	sym("_last", KV + 7 * PG - 1);			/* the image's last byte */
	{
		const unsigned long end = st->stroff + st->strsize;

		header(2 * PG, 11);	/* MH_KEXT_BUNDLE */
		seg("__TEXT", 2 * PG, PG, 1);
		sect(seg("__TEXT_EXEC", 5 * PG, PG, 5), "__text", KV + 5 * PG, PG, S_ATTR_PURE_INSTRUCTIONS);
		symtab(7 * PG + 0x800);
		sym("_fipspost_post_integrity", KV + FIPS);
		for (unsigned i = 0; i < sizeof(words) / sizeof(words[0]); i++) *(u32_t *)(file + words[i].off) = words[i].before;
		for (unsigned i = 0; i < PG; i += 4) if (!*(u32_t *)(file + 5 * PG + i)) *(u32_t *)(file + 5 * PG + i) = 0x91000400 + i;	/* add x0, x0, #... */
		return end > st->stroff + st->strsize ? end : st->stroff + st->strsize;
	}
}

/* the collection parsed and placed as mode 3 places it (macho_load, then macho_copy to where its lowest address is to live) */
static unsigned char *kc_at;
#define KC_SIZE (7 * PG)
static int kc_place(unsigned long n)
{
	if (macho_load(&img, memcpy(malloc(n), file, n), n, ~0UL)) { printf("test: macho_load refused the collection\n"); return 1; }
	kc_at = malloc(KC_SIZE); memset(kc_at, 0xa5, KC_SIZE);	/* what no segment's file bytes cover stays as it was */
	img.slide = (u64_t)kc_at - img.vmlow;
	if (macho_copy(&img, kc_at)) { printf("test: macho_copy refused the collection\n"); return 1; }
	return 0;
}
static int c_kc(void)
{
	static const struct { const char *name; long off; } syms[] = {	/* -1: not a symbol of the kernel's that has an address in the image */
		{ "_arm_init", 4 * PG + 0x100 }, { "_arm_init_tramp", 4 * PG + 0x200 }, { "_arm", 4 * PG + 0x280 }, { "_linux64_hook", 6 * PG },
		{ "_last", 7 * PG - 1 }, { "_outside", -1 }, { "_undefined", -1 }, { "_arm_ini", -1 }, { "", -1 }, { "_fipspost_post_integrity", -1 },
	};
	unsigned long n = kc();

	bad = 0;
	if (kc_place(n)) return 1;
	CK(img.filetype == MH_FILESET && img.vmlow == KV && img.vmhigh == KV + KC_SIZE, "the collection is taken for %#llx to %#llx, type %u", X(img.vmlow),
	    X(img.vmhigh), img.filetype);
	CK(img.kernel_mh == KV + PG, "the kernel's header is taken to be at %#llx: com.apple.kernel's entry is at %#llx", X(img.kernel_mh), X(KV + PG));
	CK(!memcmp(kc_at, file, KC_SIZE), "the placed collection is not its segments' file bytes, each at its address");
	for (unsigned i = 0; i < sizeof(syms) / sizeof(syms[0]); i++) {
		u64_t a = macho_sym(&img, syms[i].name), is = syms[i].off < 0 ? 0 : (u64_t)kc_at + syms[i].off;

		CK(a == is, "macho_sym(\"%s\") is %#llx, not %#llx", syms[i].name, X(a), X(is));
	}
	return bad;
}

/* el0_patch_image on the placed collection: every word is what the file has, but for the ones in `words` and (fips) the function's three */
static int patched(int fips, const char *log)
{
	static unsigned char is[KC_SIZE];
	static const u32_t ret0[3] = { 0xd503245f, 0x52800000, 0xd65f03c0 };	/* bti c; mov w0, #0; ret */

	bad = 0;
	memcpy(is, file, KC_SIZE);
	for (unsigned i = 0; i < sizeof(words) / sizeof(words[0]); i++) *(u32_t *)(is + words[i].off) = words[i].after;
	if (fips) memcpy(is + FIPS, ret0, sizeof(ret0));
	for (unsigned long o = 0; o < KC_SIZE; o += 4)
		if (*(u32_t *)(kc_at + o) != *(u32_t *)(is + o)) {
			CK(0, "the word at %#lx (%#x in the file) is %#x after the patching, not %#x", o, *(u32_t *)(file + o), *(u32_t *)(kc_at + o), *(u32_t *)(is + o));
			break;
		}
	CK(!strncmp(last_log, log, strlen(log)), "the last log line is \"%s\", not \"%s...\"", last_log, log);
	return bad;
}
static int c_patch(void)
{
	unsigned long n = kc();
	unsigned char both[2 * PG], sum[32];
	char hex[65], wrong[66];

	/* the digest it logs: SHA-256 of corecrypto's segments as loaded, before any patch (what el0_fips_sha256 is compared with) */
	memcpy(both, file + 2 * PG, PG); memcpy(both + PG, file + 5 * PG, PG);
	xr_sha256(both, sizeof(both), sum);
	for (int i = 0; i < 32; i++) snprintf(hex + 2 * i, 3, "%02x", sum[i]);
	if (kc_place(n)) return 1;
	el0_patch_image(&img);
	if (patched(0, "xnu: preserving _fipspost_post_integrity (el0_fips_sha256 not set)")) return 1;
	if (strcmp(cc_sha, hex)) { printf("test: the module logged %s for corecrypto, whose SHA-256 is %s\n", cc_sha, hex); return 1; }
	/* given that digest: _fipspost_post_integrity returns 0, and nothing else changes */
	el0_fips_sha256 = hex;
	if (kc_place(n)) return 1;
	el0_patch_image(&img);
	if (patched(1, "xnu: EL0 verified sha256 and patched _fipspost_post_integrity at")) return 1;
	/* given another, or that one with something after it: as with none */
	strcpy(wrong, hex); wrong[63] = wrong[63] == '0' ? '1' : '0'; el0_fips_sha256 = wrong;
	if (kc_place(n)) return 1;
	el0_patch_image(&img);
	if (patched(0, "xnu: preserving _fipspost_post_integrity (el0_fips_sha256 mismatch or invalid hex)")) return 1;
	strcpy(wrong, hex); strcat(wrong, "0");
	if (kc_place(n)) return 1;
	el0_patch_image(&img);
	return patched(0, "xnu: preserving _fipspost_post_integrity (el0_fips_sha256 mismatch or invalid hex)");
}

/* reader.c itself, on what is known of each of its readers */
static int c_reader(void)
{
	static const struct { const char *line, *name, *is; } args[] = {	/* pexpert/gen/bootargs.c, parse_boot_arg_test's own cases */
		{ "-x -a b=3 y=42", "-a", "1" }, { "-x -a b=3 y=42", "b", "3" }, { "-x -a b=2 ba=3 y=42", "b", "2" }, { "-x -a ba=3 b=2 y=42", "b", "2" },
		{ "-x -a b=2 ba=3 y=42", "ba", "3" }, { "-x -ab -aa y=42", "-a", 0 }, { "-x b=96 y=42", "bx", 0 }, { "-x ab=96 y=42", "a", 0 },
		{ "hello=world -foobar abc debug=0xBAADF00D", "notarealthing", 0 }, { "hello=world -foobar abc debug=0xBAADF00D", "hello", "world" },
		{ "hello=world -foobar abc debug=0xBAADF00D", "debug", "0xBAADF00D" }, { "hello=world -foobar abc debug=0xBAADF00D", "-foobar", "1" },
		{ "hello=world -foobar abc debug=0xBAADF00D", "abc", "1" }, { "debug=0x8 -v\tdebug=0x14e", "debug", "0x14e" }, { "", "debug", 0 },
	};
	static const unsigned char abc[32] = { 0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea, 0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22, 0x23,
		0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c, 0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00, 0x15, 0xad };	/* FIPS 180-4's example */
	struct { uint32_t np, nc; char name[32]; uint32_t len; char val[8]; uint32_t np2, nc2; char name2[32]; uint32_t len2; char val2[4]; } tree =
	    { 1, 1, "name", 5, "root", 1, 0, "name", 2, "c" };
	unsigned char sum[32];
	struct xr_node *t;
	char v[64], err[200];

	bad = 0;
	for (unsigned i = 0; i < sizeof(args) / sizeof(args[0]); i++) {
		int found = xr_bootarg(args[i].line, args[i].name, v, sizeof(v));

		CK(args[i].is ? found && !strcmp(v, args[i].is) : !found, "xr_bootarg(\"%s\", \"%s\") is %s", args[i].line, args[i].name, found ? v : "not found");
	}
	xr_sha256("abc", 3, sum);
	CK(!memcmp(sum, abc, 32), "xr_sha256(\"abc\") is not FIPS 180-4's");
	t = xr_dt_parse(&tree, sizeof(tree), err, sizeof(err));
	CK(t && xr_lookup(t, "/c") && xr_str_eq(xr_prop(xr_lookup(t, "/c"), "name"), "c"), "a tree of two nodes: %s", err);
	CK(!xr_dt_parse(&tree, sizeof(tree) - 4, err, sizeof(err)), "a tree whose last value is past its length is read");
	CK(!xr_dt_parse(&tree, sizeof(tree) + 4, err, sizeof(err)), "a tree shorter than its length is read");
	tree.len2 = 0x80000002;	/* the flag a bootloader's tree has in a length's top bit: XNU takes the length whole */
	CK(!xr_dt_parse(&tree, sizeof(tree), err, sizeof(err)), "a length with its top bit set is read as XNU does not read it");
	tree.len2 = 2; tree.np2 = 0;
	CK(!xr_dt_parse(&tree, sizeof(tree), err, sizeof(err)), "a node without properties is read");
	tree.np2 = 1; memset(tree.name2, 'n', 32);
	CK(!xr_dt_parse(&tree, sizeof(tree), err, sizeof(err)), "a name that is not terminated is read");
	return bad;
}

static const struct { const char *what; int (*run)(void); } cases[] = {
	{ "mode 2 with the defaults: a bare kernel loads, its threaded fixups applied", c_defaults },
	{ "mode 2, ram_mb=4: the framebuffer is inside the region", c_ram4 },
	{ "mode 2, ram_mb=8 and a 9 MiB RAM disk: the RAM disk is inside the region", c_ramdisk },
	{ "mode 0 (every mode but 1 and 3 boots as 2 does): the boot data is inside the region", c_mode0 },
	{ "boot data and RAM whose sizes wrap are refused", c_wrap },
	{ "a threaded fixup past the image is refused", c_fixup },
	{ "a __thread_starts section outside the image is refused", c_starts },
	{ "load commands that a segment laid over them changed are not slid", c_overlap },
	{ "a Mach-O header outside the image is refused", c_header },
	{ "EL0 host: the log line for corecrypto patches that are not the expected two", c_fips },
	{ "a log key longer than the line is cut", c_logkv },
	{ "bootargs that do not fit XNU's command line are refused, and said", c_bootargs_long },
	{ "bootargs that fit load as before", c_bootargs },
	{ "the reader the next cases read XNU's boot data with: XNU's own boot-arg cases, SHA-256, device trees it must refuse", c_reader },
	{ "what XNU is handed with the defaults: boot arguments, device tree, framebuffer, its entry and its variables", c_handed },
	{ "the same with the default ram_mb", c_handed_256 },
	{ "a fixup chain with an authenticated pointer and a bind", c_chain },
	{ "no image: refused, the RAM disk and the trust cache given back", c_no_image },
	{ "a kernel without linux64_hook is refused", c_no_hook },
	{ "a kernel built for another linux64_abi.h is refused, and said", c_abi },
	{ "a kernel built for ABI 12 (eight 512-record XPD rings) is refused", c_abi_12 },
	{ "a kernel built for ABI 9 (one blocking flush call only) is refused", c_abi_9 },
	{ "cpus=4 ecpus=0xa: four CPU nodes, the second and the fourth efficiency cores", c_cpus4 },
	{ "cpus=0: one CPU", c_cpus0 },
	{ "cpus=-3 ecpus=1: one CPU, an efficiency core", c_cpus_neg },
	{ "cpus=12 on a host of 4: the host's 4", c_cpus_host },
	{ "CPUs told apart by MPIDR affinity 1: each node's reg is its CPU's", c_cpus_aff1 },
	{ "cpus=64 on a host of 64: the 32 XNU's tables hold", c_cpus_max },
	{ "a host CPU whose MPIDR has another's slot: the CPUs below it", c_cpus_slot },
	{ "model, soc_name and gpu_model: in the root, /product and /sgx", c_names },
	{ "soc_name and gpu_model given empty: no property", c_names_empty },
	{ "serial, ecid, dram_type, dram_vendor and disk_medium: in the root and /chosen", c_hardware },
	{ "serial, dram_type, dram_vendor and disk_medium given empty: no property", c_hardware_empty },
	{ "model=xnulinux: listed once in the root's compatible", c_model_own },
	{ "a model of 78 characters: the last that fits the root's compatible", c_model_78 },
	{ "a soc_name the device tree has no room for is refused", c_name_huge },
	{ "root_uuid, boot_uuid and preboot_uuid: root-matching, boot-uuid, apfs-preboot-uuid", c_uuids },
	{ "the three given empty: no property", c_uuids_empty },
	{ "a root_uuid of 35 characters is refused, and said", c_root_uuid_short },
	{ "a boot_uuid of 41 characters is refused, and said", c_boot_uuid_long },
	{ "a preboot_uuid that is not hexadecimal is refused, and said", c_preboot_uuid_bad },
	{ "a RAM disk and a trust cache: in XNU's memory, in /chosen/memory-map, rd=md0", c_blobs },
	{ "a RAM disk of whole sectors, not whole 4 KB pages: md0 holds all of it", c_rd_512 },
	{ "a trust cache that ends on a page, no framebuffer", c_tc_only },
	{ "hostdisk: rd=md0 and no RAMDisk", c_hostdisk },
	{ "disk=: a flush is the host's fsync, -EIO from it as it is", c_disk_sync },
	{ "no disk=: a flush is -ENXIO, no fsync", c_disk_sync_none },
	{ "cpus=2 of 4: the flush thread runs on CPU 2, the first XNU does not", c_disk_worker_cpu },
	{ "monitor_cpu=99 outside the slot: the load succeeds, the flush thread on CPU 2 completes a flush", c_disk_worker_monitor_bad },
	{ "monitor_cpu=-1: the flush thread still runs on CPU 2", c_disk_worker_monitor_none },
	{ "cpus=4 of 4: the flush thread shares CPU 3, XNU's last", c_disk_worker_last_cpu },
	{ "a slow host fsync (3 s): START returns at once, POLL says 1 until the fsync ends, then 0", c_disk_sync_slow },
	{ "the fsync's -EIO through POLL as it is, kept for its ticket after a later fsync succeeds; sync_delay_ms before each fsync", c_disk_sync_eio },
	{ "a START during a failing fsync gets its -EIO even when the next fsync succeeds; a START after the failure does not", c_disk_sync_eio_covered },
	{ "sync_delay_ms of 2147483647 sleeps 60000 ms in steps of at most 100 ms", c_disk_sync_delay_clamped },
	{ "a stop in the third sleep step ends the delay, the fsync still runs, and the unload is clean", c_disk_sync_delay_stop },
	{ "when registering XNU's faults fails after the helpers start, the flush thread is joined and no fsync runs", c_fault_register_stops_workers },
	{ "when the XPD CPU set shrinks after fault forwarding starts, the fault handler is unregistered", c_xpd_cpu_change_unregisters_fault },
	{ "the XPD drain's table CRC32 equals the bitwise CRC32, empty through 16 KiB", c_xpd_crc32_table },
	{ "XPD rings follow the CPU order and the slot map on sparse MPIDRs", c_xpd_map_sparse },
	{ "G6 geometry: cpus=3 loads with XPD tracing on three 2048-record rings", c_xpd_g6_geometry },
	{ "XPD, mode 3's claim of CPUs 0-2 on a 4-CPU host: the drain on CPU 3, at SCHED_FIFO, and said", c_xpd_host_cpu },
	{ "XPD, mode 3's claim of CPUs 0-2 on an 8-CPU host: the drain on CPU 7, at SCHED_FIFO, and said", c_xpd_host_cpu8 },
	{ "XPD, mode 3 claiming every one of 3 CPUs: the drain shares CPU 2, not at SCHED_FIFO", c_xpd_host_cpu_all },
	{ "XPD tracing refuses more CPUs than the dense rings", c_xpd_too_many_cpus },
	{ "the worst measured XPD burst has zero drops at the drain thread's cadence", c_xpd_burst_drain_cadence },
	{ "XPD tracing refuses a non-zero slot map byte", c_xpd_map_nonzero },
	{ "XPD tracing refuses a non-zero ring header", c_xpd_ring_nonzero },
	{ "a corrupt XPD header cannot make host emits or the drain pass the dense rings", c_xpd_guarded_ring_end },
	{ "fast host calls in a storm leave one XPD pair per 500 us, their suppressed count in a1", c_xpd_hcall_storm },
	{ "when XNU's first TTBR0 cannot be allocated after fault forwarding starts, the fault handler is unregistered", c_empty_ttbr0_unregisters_fault },
	{ "50 STARTs while the flush thread is busy wake it once, and one more fsync answers them all", c_disk_sync_wake_once },
	{ "a START during the flush thread's ticket snapshot gets the next fsync, never lost with the thread asleep", c_disk_sync_snapshot },
	{ "a failed fsync's error is visible before its ticket can finish", c_disk_sync_error_first },
	{ "two STARTs during a running fsync: one more fsync for both, neither answered by the fsync that ran when they asked", c_disk_sync_shared },
	{ "four CPUs flushing at once: every ticket distinct, each answered after an fsync that began after it", c_disk_sync_cpus },
	{ "no disk=: START gives ticket 0, POLL -ENXIO, no fsync and no flush thread", c_disk_sync_start_none },
	{ "the run ends during a slow fsync: the flush thread is waited for before the disk is closed", c_disk_sync_unload },
	{ "input_in: whole records appended since the load, 0 while none wait, a read error as it is and then the same records", c_input },
	{ "no input_in: -ENODEV, so XnuInput stops polling", c_input_none },
	{ "the console's input is what the host wrote to channel 0, which is not XNU's to open", c_console },
	{ "XNU's channel: bytes each way, a ring that takes part of a write or none, the device closing and opening again", c_chan },
	{ "the host's events: XNU's channels' only, to XNU's memory at the return of any call on its CPU 0", c_events },
	{ "a kernel without linux64_host_events is refused, and said", c_no_events },
	{ "panic sets stop_run, commits stop, kicks other CPUs, and ends subsequent upcalls", c_panic_stops_all },
	{ "fb_height=0: no framebuffer, no Video, no /arm-io/gpu", c_fb_none },
	{ "fb_width=-1280: none either", c_fb_neg },
	{ "a 1366 x 767 framebuffer", c_fb_odd },
	{ "vm16k=0: 4 KB VM pages on the command line", c_vm4k },
	{ "a 1 GHz counter: timebase-frequency, and the 24 MHz timebase asked of XNU", c_hz },
	{ "bootargs end the command line, and theirs replace the built-in debug= and serial=", c_args },
	{ "the longest bootargs that fit fill the command line to its last character", c_args_edge },
	{ "an EL0 host: the kernel told so, the EL0 upcall, its trap and ID register read patched", c_el0_handed },
	{ "an EL0 host without pointer authentication is refused", c_el0_nopac },
	{ "ram_mb of 0, below 0 and above 65536 is refused", c_ram_bad },
	{ "ram_mb of 55 GiB: memSize and dram-size say so", c_ram_55g },
	{ "ram_mb of 56 GiB, where XNU's arm_vm_init panics, is refused, and said", c_ram_56g },
	{ "mode 3, slot 0 (the single guest): attached on fki's CPUs over XNU's window, detached when the load fails", c_slot0 },
	{ "slot=1 cpu_list=5,6: attached as slot 1 on those CPUs, its log lines \"g1 \" first", c_slot1 },
	{ "a slot other than 0 without cpu_list is refused, and said", c_slot_nolist },
	{ "a cpu_list shorter than cpus is refused, and said", c_slot_list_short },
	{ "ram_mb 1 MiB below that, over it with the image and the boot data, as well", c_ram_56g_less },
	{ "mode 3's boot data: the image in its window, memory at its own physical address", c_mode3_data },
	{ "mode 3 asks the host for the image, the boot data's room and ram_mb", c_mode3_ask },
	{ "mode 3 on an EL0 host asks for the same", c_mode3_ask_el0 },
	{ "mode 3, ram_mb of 55 GiB: asked of the host", c_mode3_55g },
	{ "mode 3, ram_mb of 56 GiB: refused before the host is asked, and said", c_mode3_56g },
	{ "mode 3 on an EL0 host, ram_mb of 56 GiB: the same", c_mode3_56g_el0 },
	{ "a kernel collection: its kernel entry found, its segments placed, its symbols looked up", c_kc },
	{ "EL0 host: the collection's traps and ID register reads patched and no other word; corecrypto's digest and integrity check", c_patch },
};

int main(void)
{
	unsigned failed = 0;

	for (unsigned i = 0; i < sizeof(cases) / sizeof(cases[0]); i++) {
		FILE *out = tmpfile();	/* the case's log, shown when it fails */
		int status = 1, c;
		pid_t pid;

		fflush(stdout);
		if (!out || (pid = fork()) < 0) { perror("test"); return 2; }
		if (!pid) {
			dup2(fileno(out), 1); dup2(fileno(out), 2);
			status = cases[i].run();
			fflush(stdout);
			_exit(status);
		}
		waitpid(pid, &status, 0);
		printf("%s %u - %s\n", status ? "not ok" : "ok", i + 1, cases[i].what);
		if (status) {
			failed++;
			for (rewind(out); (c = getc(out)) != EOF;) putchar(c);
		}
		fclose(out);
	}
	if (failed) printf("xnu.ko loader: %u of %u cases FAILED\n", failed, (unsigned)(sizeof(cases) / sizeof(cases[0])));
	else printf("xnu.ko loader: pass\n");
	return failed != 0;
}
