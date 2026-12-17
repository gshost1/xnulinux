/* SPDX-License-Identifier: GPL-2.0-only WITH Linux-syscall-note */
// Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
/*
 * Foreign kernel interface (FKI), version 10.
 *
 * The only interface between Linux and a foreign-kernel module. It is
 * semantic and shaped like a hypervisor interface: plain integer types and
 * opaque handles, no Linux structure crosses it. A foreign module includes
 * this header only.
 */
#ifndef _LINUX_FKI_H
#define _LINUX_FKI_H

#define FKI_VERSION 10

#ifndef __KERNEL__
#include <stdint.h>
typedef uint64_t fki_u64;
#else
#include <linux/types.h>
typedef u64 fki_u64;
#endif

/* Host capability bits returned by fki_caps(). */
#define FKI_CAP_EL0         (1UL << 0)	/* hosted kernel runs at EL0 */
#define FKI_CAP_HIGH_WINDOW (1UL << 1)	/* host manages TTBR1 high window */
#define FKI_CAP_PAC         (1UL << 2)	/* per-context PAC keys supported */
#define FKI_CAP_EXEC_ONLY   (1UL << 3)	/* execute-only (--x) user mappings supported */

/* Page mapping protection bits for fki_high_map() and fki_as_map(). */
#define FKI_PROT_READ       (1 << 0)
#define FKI_PROT_WRITE      (1 << 1)
#define FKI_PROT_EXEC       (1 << 2)

/* Physically contiguous memory, mapped contiguously and executable. */
struct fki_region {
	void *va;
	fki_u64 pa;
	fki_u64 size;
	void *handle;
};

/* Pointer authentication keys (each 128 bits: lo, hi). */
struct fki_pac_keys {
	fki_u64 ia[2], ib[2], da[2], db[2], ga[2];
	fki_u64 sctlr_en;	/* SCTLR_EL1 EnIA|EnIB|EnDA|EnDB bits */
};

/* User-context register state and stop info (FKI_CAP_EL0 hosts). */
struct fki_utcb_regs {
	fki_u64 x[31];
	fki_u64 sp, pc, pstate, tpidr, tpidrro;
};

enum {
	FKI_STOP_SYSCALL   = 1,
	FKI_STOP_PAGEFAULT = 2,
	FKI_STOP_EXCEPTION = 3,
	FKI_STOP_INTERRUPT = 4,
};

struct fki_utcb_stop {
	int kind;
	fki_u64 fault_addr, fault_ip, esr;
};

#ifdef __cplusplus
extern "C" {
#endif
int fki_version(void);
unsigned long fki_caps(void);
int fki_cpu_id(void);
void fki_log(const char *s, unsigned long len);
void fki_log_alert(const char *s, unsigned long len);	/* KERN_ALERT: on the console even when it is quiet */
int fki_region_alloc(unsigned long size, struct fki_region *r);
void fki_region_free(struct fki_region *r);
/* A named blob from the firmware search path. */
int fki_blob_get(const char *name, const void **data, unsigned long *size, void **handle);
void fki_blob_put(void *handle);
/* Enter and leave a foreign context on this CPU: no preemption, no interrupts, foreign PAC keys; the FP/SIMD registers are
 * the foreign kernel's to use (the current task's state saved first). */
unsigned long fki_enter(const struct fki_pac_keys *foreign, struct fki_pac_keys *saved);
void fki_leave(unsigned long cookie, const struct fki_pac_keys *saved);
/* Swap PAC keys only (caller already in a foreign context): save current into *save, load *load. */
int fki_pac_swap(const struct fki_pac_keys *load, struct fki_pac_keys *save);
fki_u64 fki_counter_frequency(void);
fki_u64 fki_counter(void);
void fki_random(void *buf, unsigned long len);
/* sleeps until Linux's generator is seeded (process context): 0, or -errno when a signal comes first */
int fki_random_wait(void);
/*
 * Physically contiguous memory with real physical addresses (for a foreign kernel whose own page tables
 * the hardware walks). va is a kernel linear-map address (RW, not executable). size rounds up to a power of two.
 */
int fki_contig_alloc(unsigned long size, struct fki_region *r);
void fki_contig_free(struct fki_region *r);
/*
 * The host's translation granule: 12 (4 KB) or 14 (16 KB). A table holds 1 << (shift - 3) descriptors; an L2 entry maps
 * 1 << (2 * shift - 3) bytes (2 MiB, 32 MiB), an L1 entry 1 << (3 * shift - 6) (1 GiB, 64 GiB).
 */
unsigned fki_page_shift(void);
/*
 * The top foreign window: the L1 table (Linux's pud table) that the kernel half's top-level entry for va points to, with
 * 4 KB and 16 KB granules alike (4-level kernel page tables; -EOPNOTSUPP otherwise). A foreign kernel may own L1 entries
 * Linux leaves empty in that table; fki_window_set installs one (then a full TLB flush).
 */
int fki_window_l1(unsigned long va, unsigned long long **l1_va, fki_u64 *l1_pa);
void fki_window_set(unsigned long long *slot, fki_u64 desc);
/*
 * An L1 entry Linux shares with the foreign window (16 KB granule: one L1 entry spans 64 GiB, and Linux's fixmap and PCI
 * I/O sit in the one the foreign kernel's image is linked in): the L2 table it points to (-ENOENT when the entry is not a
 * table, -EBUSY while the foreign kernel's own L2 table has it).
 */
int fki_window_l2(unsigned long va, unsigned long long **l2_va, fki_u64 *l2_pa);
/*
 * One L2 entry of that table for va (the foreign kernel's bootstrap blocks), under Linux's kernel page-table lock, then a
 * full TLB flush. Refuses (-EBUSY) an entry Linux has in use; desc 0 clears an entry this call installed.
 */
int fki_window_l2_set(unsigned long va, fki_u64 desc);
/*
 * Hand the shared L1 entry for va to the foreign kernel's own L2 table (new_l2_va, mapped by the caller; new_desc the L1
 * descriptor pointing at it): its entries [lo, hi) are the foreign kernel's, every other entry Linux has in its table is
 * copied into the new table first (which must have nothing else there). Refuses when Linux has anything in [lo, hi) but
 * the bootstrap entries fki_window_l2_set installed; those are cleared from Linux's table once the new one is live.
 * *old_desc: Linux's descriptor, for fki_window_l2_restore.
 */
int fki_window_l2_adopt(unsigned long va, unsigned long long *new_l2_va, fki_u64 new_desc, unsigned lo, unsigned hi,
			fki_u64 *old_desc);
/* Back to Linux's own L2 table: its entries outside [lo, hi) as they are now in cur_l2_va, [lo, hi) empty, then old_desc. */
void fki_window_l2_restore(unsigned long va, unsigned long long *cur_l2_va, fki_u64 old_desc, unsigned lo, unsigned hi);
/*
 * Host-managed foreign kernel memory and high-window mappings (FKI_CAP_HIGH_WINDOW):
 * fki_kmem_alloc allocates backing memory (no multi-GB physical contiguity required), maps it at high_va
 * as RWX, associates synthetic physical addresses starting at pa_base, and binds the high window on all CPUs.
 * fki_high_map/unmap/flush mirror additional kernel-VA mappings backed by xpa in [pa_base, pa_base + size).
 * fki_high_map only supports new mappings or in-place same-PFN re-protection; cross-PFN replacement
 * returns -EBUSY and requires the caller to fki_high_unmap while quiescent first.
 * fki_kmem_alias maps the first size bytes of the memory a second time, at va, in the same frames and as RWX and
 * as permanent as at high_va (2 MiB aligned, apart from the first mapping, nothing else mapped there). A later
 * call with the same va and another size grows or shrinks it. Only before the foreign kernel runs.
 */
int fki_kmem_alloc(unsigned long size, unsigned long high_va, fki_u64 pa_base, struct fki_region *r);
int fki_kmem_alias(struct fki_region *r, unsigned long va, unsigned long size);
void fki_kmem_free(struct fki_region *r);
int fki_high_map(unsigned long va, fki_u64 xpa, unsigned long size, int prot);
void fki_high_unmap(unsigned long va, unsigned long size);
void fki_high_flush(void);
int fki_high_txn_begin(unsigned long va, unsigned long size, void **handle_out);
void fki_high_txn_restore(void *txn);
void fki_high_txn_end(void *txn);
int fki_high_read_u64x2(unsigned long va, fki_u64 *out0, fki_u64 *out1);
void fki_icache_flush(unsigned long va, unsigned long size);
/*
 * Host-managed user address spaces and user execution contexts (FKI_CAP_EL0).
 * Passing as == NULL to fki_as_unmap() broadcasts the unmap of [va, va + size)
 * across all active user address spaces (for shared/nested page tables).
 */
void *fki_as_create(void);
void fki_as_destroy(void *as);
int fki_as_map(void *as, unsigned long va, fki_u64 xpa, unsigned long size, int prot);
void fki_as_unmap(void *as, unsigned long va, unsigned long size);
void fki_as_flush(void *as);
void *fki_utcb_create(void *as);
void fki_utcb_destroy(void *utcb);
int fki_utcb_set_as(void *utcb, void *as);
int fki_utcb_set_pac(void *utcb, const struct fki_pac_keys *keys);
int fki_utcb_run(void *utcb, struct fki_utcb_regs *regs, struct fki_utcb_stop *stop);
int fki_utcb_resume(void *utcb, struct fki_utcb_regs *regs, struct fki_utcb_stop *stop);
int fki_utcb_sync_regs(void *utcb, struct fki_utcb_regs *regs);
int fki_utcb_fpu_read(void *utcb, void *buf, unsigned long len);
int fki_utcb_fpu_write(void *utcb, const void *buf, unsigned long len);
/*
 * Called from inside fki_enter() (preemption and IRQs off): let Linux run (IRQs and preemption on)
 * until the counter reaches deadline or max_ns pass, or fki_kick_cpu() is called for this CPU, then return with them off
 * again. Not at all if *wake (when given) is already nonzero: the kicker sets it before kicking.
 */
void fki_idle_until(fki_u64 counter_deadline, fki_u64 max_ns, const volatile unsigned int *wake);
/*
 * Called from inside fki_enter() while the hosted kernel is busy: let Linux take its pending interrupts and
 * reschedule if it must (RCU, other tasks on this CPU), then return with IRQs and preemption off again.
 */
void fki_yield(void);
/* The host's wall clock (UTC): seconds and nanoseconds since 1970. */
void fki_realtime(fki_u64 *sec, fki_u64 *nsec);
/*
 * A virtual Ethernet link to Linux (the netdev "xnu0"): send one frame (header included, no FCS); receive the next
 * frame Linux sent (its length, 0 when none waits); how many frames wait.
 */
long fki_net_send(const void *frame, unsigned long len);
long fki_net_recv(void *buf, unsigned long len);
long fki_net_pending(void);
/* Keep the calling task on one CPU (the hosted kernel sees that CPU's MPIDR). */
int fki_bind_cpu(int cpu);
/* CPUs: how many are online, and a CPU's MPIDR (from ordinary Linux context) */
int fki_num_cpus(void);
int fki_cpu_mpidr(int cpu, fki_u64 *mpidr);
/* Make the foreign kernel on a CPU look at its pending work: wake its idle call, or interrupt it (interrupts may be off) */
void fki_kick_cpu(int cpu);
/*
 * A helper kernel thread bound to one CPU: fn(arg) runs until it returns or fki_thread_stop() is called;
 * fn should loop on !fki_thread_should_stop() and sleep with fki_msleep() or fki_usleep().
 */
void *fki_thread_start(int (*fn)(void *), void *arg, int cpu, const char *name);
void fki_thread_stop(void *thread);
/*
 * A helper kernel thread that never enters a foreign kernel (FKI 10): on the highest online Linux CPU no slot claimed
 * (on the highest online CPU when every one is claimed, and said), at SCHED_FIFO's lowest priority when rt; *cpu_out is
 * its CPU.
 */
void *fki_thread_start_host(int (*fn)(void *), void *arg, int rt, int *cpu_out, const char *name);
int fki_thread_should_stop(void);
/* In a helper thread: sleep until *flag is non-zero or the thread is told to stop; fki_thread_wake() wakes it (callable
 * with interrupts off, after setting the flag) */
void fki_thread_wait(const volatile unsigned long *flag);
void fki_thread_wake(void *thread);
void fki_msleep(unsigned int ms);
/* In a helper thread: an hrtimer sleep of min_us..max_us, idle time accounting included (FKI 9). */
void fki_usleep(unsigned int min_us, unsigned int max_us);
/*
 * Foreign kernel faults: a kernel-mode data or instruction abort whose address or faulting pc is in [lo, hi) is offered
 * to handler (far, esr, the faulting registers) before Linux's own handling; handler returns 0 when the exception should
 * return (the faulting instruction runs again, or wherever fki_regs_set_pc points it), nonzero to let Linux handle it as
 * usual. One registration at a time.
 */
unsigned long fki_regs_pc(void *regs);
unsigned long fki_regs_lr(void *regs);
unsigned long fki_regs_pstate(void *regs);	/* the interrupted PSTATE (SPSR) */
void fki_regs_set_pc(void *regs, unsigned long pc);
void fki_regs_set_reg(void *regs, unsigned int n, unsigned long v);	/* x0..x30 */
unsigned long fki_regs_reg(void *regs, unsigned int n);			/* x0..x30 */
int fki_fault_register(unsigned long lo, unsigned long hi, int (*handler)(unsigned long far, unsigned long esr, void *regs));
void fki_fault_unregister(void);
/* Read 8 bytes of RAM by physical address (debugging: walking a foreign page table). */
fki_u64 fki_phys_peek(fki_u64 pa);
/*
 * A host file as backing store (a foreign block device's image). fki_file_open is called from ordinary Linux context
 * and returns an opaque handle (NULL on failure) and the file's size. fki_file_rw is called from inside fki_enter():
 * it lets Linux run (IRQs and preemption on) for the I/O, copies through a Linux bounce buffer to or from buf
 * (with IRQs off again), and returns the bytes moved or a negative errno.
 */
void *fki_file_open(const char *path, int writable, fki_u64 *size);
long fki_file_rw(void *file, int write, void *buf, unsigned long len, fki_u64 off);
/*
 * fki_file_rw straight into or out of kva, memory Linux maps (a foreign kernel's DRAM through Linux's linear map), with
 * interrupts on and no bounce buffer: -EINVAL for an address Linux does not map that way.
 */
long fki_file_rw_direct(void *file, int write, void *kva, unsigned long len, fki_u64 off);
/*
 * What was written to a host file to stable storage (vfs_fsync, data and metadata); from inside fki_enter(), as
 * fki_file_rw (a host thread: fki_file_sync_task). 0 or a negative errno (an I/O error of an earlier write-back included).
 */
long fki_file_sync(void *file);
void fki_file_close(void *file);
/* Write to a host file from ordinary Linux context (a host thread, not inside fki_enter()); bytes written or -errno. */
long fki_file_pwrite(void *file, const void *buf, unsigned long len, fki_u64 off);
/*
 * fki_file_sync from ordinary Linux context (FKI 8): a host thread that may sleep, not inside fki_enter(). What was
 * written to the file to stable storage (vfs_fsync, data and metadata); 0 or a negative errno (an I/O error of an
 * earlier write-back included), -EBADF without a file.
 */
long fki_file_sync_task(void *file);
/*
 * A host call (from inside fki_enter()): len bytes at req to the Linux service reading /dev/xnu-hostcall, its reply into
 * reply (at most max bytes). Returns the reply's length or a negative errno (-ETIMEDOUT: no service answered).
 */
long fki_hostcall(const void *req, unsigned long len, void *reply, unsigned long max);
/*
 * Byte channels to Linux user processes: FKI_CHANNELS of them, numbered from 0. Each is a ring of bytes each way between
 * the foreign kernel's end and a character device (/dev/xnu-chan0, /dev/xnu-chan1: read, write and poll, blocking or
 * not; one open at a time, another is refused with -EBUSY).
 *
 * An end that opens has nothing to read: what was written to it before is dropped. Bytes written to an end that is not
 * open are refused (-EPIPE). A stream is two ends open together, and it is over when one of them closes: the other
 * reads what was written before the close and then the end of the stream (the device: 0 bytes and EPOLLHUP; the foreign
 * kernel: FKI_CHAN_HUP), and its writes are refused (-EPIPE), until it closes and opens again itself. That holds
 * whoever opens the closed end meanwhile: the new opener's writes find no room until then, so no byte of one stream is
 * read in another, and a reader that comes late still reads where its stream ended. Until the other end has been open
 * at all there is no end of the stream, only nothing to read yet.
 *
 * The foreign kernel's calls never wait: they move what fits now. From inside fki_enter() or ordinary Linux context, on
 * any CPU; the foreign kernel has one reader and one writer in a channel at a time.
 */
#define FKI_CHANNELS 2
#define FKI_CHAN_OPEN (1U << 0)	/* the device is open */
#define FKI_CHAN_HUP  (1U << 1)	/* this end's stream is over: the device, open with it, has closed (and may be open again) */
/* The foreign kernel's end: 0, -EBUSY when it is open already, -ENODEV when there is no such channel. */
int fki_chan_open(unsigned int chan);
void fki_chan_close(unsigned int chan);
/*
 * The foreign kernel's end, open, closes and opens in one step: what it has not read is dropped and a stream that was
 * over for it is behind it, without the device finding this end closed in between (a process waiting to write to it
 * would be refused there). For an end that stays open across the device's openers, when it has read the end of a
 * stream. 0, -EBADF when the end is not open.
 */
int fki_chan_reopen(unsigned int chan);
/* Bytes moved: fewer than len when no more wait (read) or fit (write), 0 when none; or a negative errno. */
long fki_chan_read(unsigned int chan, void *buf, unsigned long len);
long fki_chan_write(unsigned int chan, const void *buf, unsigned long len);
/*
 * FKI_CHAN_* bits; into *in the bytes that wait to be read, into *out the room to write (0 while a write would not go:
 * the device is not open, or this end's stream or the device's previous one is over and not left yet).
 */
unsigned int fki_chan_state(unsigned int chan, unsigned long *in, unsigned long *out);
/*
 * Host events: what happens on the host's side of something the foreign kernel may be waiting on. FKI_EVENT_CHAN(n):
 * channel n's device opened or closed, wrote to an empty ring or read from a full one (the foreign end being open).
 * Raising one makes the foreign kernel's first CPU look, as fki_kick_cpu() does, and fki_idle_until() on that CPU does
 * not sleep while one is pending. fki_events() returns the pending events and clears them: the foreign kernel asks on
 * that CPU when a call of fki's that let Linux run returns (idle, yield, file I/O, a host call), since what raised an
 * event may have run right there. An event says where to look, not what is there: one may come with nothing new
 * behind it.
 */
#define FKI_EVENT_CHAN(n) (1U << (n))
unsigned int fki_events(void);
/*
 * Guest slots (FKI 7): up to fki's slots= (at most FKI_SLOTS) foreign kernels at once, each on CPUs of its own. Every call
 * above that is about one foreign kernel (its CPUs, its window, its faults, its memory, its link, its channels, its events)
 * is slot 0's; the _s form below is the same call for a slot. A slot is attached before its foreign kernel touches any of
 * that and detached after it is gone.
 *
 * fki_slot_attach claims n Linux CPUs for the slot (cpus: Linux CPU numbers; NULL for slot 0: the CPUs FKI 6 gives a
 * foreign kernel, Linux's 0 .. n-1 or fki's cpu_list) and refuses one that is offline or another slot's; claimed CPUs
 * cannot go offline. [lo, hi) is the foreign kernel's own kernel address range. Slot 0's window is in Linux's own kernel
 * page tables, as in FKI 6. Every other slot runs on page tables of its own on its CPUs (TTBR1, from attach to detach):
 * Linux's kernel mappings, the same tables below every entry that is not on the way to [lo, hi), and nothing of any
 * other foreign kernel in [lo, hi). A mapping Linux adds later at the copied levels is copied in when it is first used
 * there. 0, -EINVAL (bad slot, CPU or range), -EBUSY (the slot, or a CPU, taken), -ENOMEM, -EOPNOTSUPP (Linux unmaps
 * its kernel in user mode, which reloads Linux's own tables: KPTI).
 *
 * Each slot has its own byte channels (/dev/xnu-g<slot>-chan<n>; slot 0's also /dev/xnu-chan<n>), its own link
 * (xnu<slot>), its own host events, and its own part of the carve-out (carve_mb split in slots= equal parts).
 */
#define FKI_SLOTS 8
int fki_slot_attach(unsigned int slot, const int *cpus, unsigned int n, unsigned long lo, unsigned long hi);
void fki_slot_detach(unsigned int slot);
int fki_num_cpus_s(unsigned int slot);
int fki_bind_cpu_s(unsigned int slot, int cpu);
int fki_cpu_mpidr_s(unsigned int slot, int cpu, fki_u64 *mpidr);
void fki_kick_cpu_s(unsigned int slot, int cpu);
void *fki_thread_start_s(unsigned int slot, int (*fn)(void *), void *arg, int cpu, const char *name);
void fki_idle_until_s(unsigned int slot, fki_u64 counter_deadline, fki_u64 max_ns, const volatile unsigned int *wake);
unsigned int fki_events_s(unsigned int slot);
int fki_contig_alloc_s(unsigned int slot, unsigned long size, struct fki_region *r);	/* fki_contig_free takes either */
int fki_window_l1_s(unsigned int slot, unsigned long va, unsigned long long **l1_va, fki_u64 *l1_pa);
int fki_window_l2_s(unsigned int slot, unsigned long va, unsigned long long **l2_va, fki_u64 *l2_pa);
int fki_window_l2_set_s(unsigned int slot, unsigned long va, fki_u64 desc);
int fki_window_l2_adopt_s(unsigned int slot, unsigned long va, unsigned long long *new_l2_va, fki_u64 new_desc, unsigned lo,
			  unsigned hi, fki_u64 *old_desc);
void fki_window_l2_restore_s(unsigned int slot, unsigned long va, unsigned long long *cur_l2_va, fki_u64 old_desc, unsigned lo,
			     unsigned hi);
int fki_fault_register_s(unsigned int slot, unsigned long lo, unsigned long hi,
			 int (*handler)(unsigned long far, unsigned long esr, void *regs));
void fki_fault_unregister_s(unsigned int slot);
long fki_net_send_s(unsigned int slot, const void *frame, unsigned long len);
long fki_net_recv_s(unsigned int slot, void *buf, unsigned long len);
long fki_net_pending_s(unsigned int slot);
int fki_chan_open_s(unsigned int slot, unsigned int chan);
void fki_chan_close_s(unsigned int slot, unsigned int chan);
int fki_chan_reopen_s(unsigned int slot, unsigned int chan);
long fki_chan_read_s(unsigned int slot, unsigned int chan, void *buf, unsigned long len);
long fki_chan_write_s(unsigned int slot, unsigned int chan, const void *buf, unsigned long len);
unsigned int fki_chan_state_s(unsigned int slot, unsigned int chan, unsigned long *in, unsigned long *out);
#ifdef __cplusplus
}
#endif
#endif
