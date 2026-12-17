// SPDX-License-Identifier: GPL-2.0-only
// Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
/*
 * Foreign kernel interface, version 1 (architecture-independent core).
 * See fki.h.
 *
 * Exports are plain EXPORT_SYMBOL on purpose: this file defines a narrow,
 * stable, semantic interface of its own, and nothing behind it is
 * re-exported.
 */
#include "fki.h"
#include "fki_internal.h"
#include <linux/cpu.h>
#include <linux/cpuhotplug.h>
#include <linux/cpumask.h>
#include <linux/delay.h>
#include <linux/err.h>
#include <linux/etherdevice.h>
#include <linux/firmware.h>
#include <linux/fs.h>
#include <linux/hrtimer.h>
#include <linux/irqflags.h>
#include <linux/kthread.h>
#include <linux/math64.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/netdevice.h>
#include <linux/preempt.h>
#include <linux/printk.h>
#include <linux/random.h>
#include <linux/sched.h>
#include <linux/skbuff.h>
#include <linux/slab.h>
#include <linux/smp.h>
#include <linux/timekeeping.h>

int fki_version(void)
{
	return FKI_VERSION;
}
EXPORT_SYMBOL(fki_version);

void fki_log(const char *s, unsigned long len)
{
	pr_info("fki: %.*s\n", (int)len, s);
}
EXPORT_SYMBOL(fki_log);

/* what an operator must see even with the console quiet (an XNU panic, a CPU gone silent): KERN_ALERT */
void fki_log_alert(const char *s, unsigned long len)
{
	pr_alert("fki: %.*s\n", (int)len, s);
}
EXPORT_SYMBOL(fki_log_alert);

int fki_blob_get(const char *name, const void **data, unsigned long *size, void **handle)
{
	const struct firmware *fw;
	int err = request_firmware(&fw, name, NULL);

	if (err)
		return err;
	*data = fw->data;
	*size = fw->size;
	*handle = (void *)fw;
	return 0;
}
EXPORT_SYMBOL(fki_blob_get);

void fki_blob_put(void *handle)
{
	release_firmware(handle);
}
EXPORT_SYMBOL(fki_blob_put);

void fki_random(void *buf, unsigned long len)
{
	get_random_bytes(buf, len);
}
EXPORT_SYMBOL(fki_random);

int fki_random_wait(void)
{
	return wait_for_random_bytes();
}
EXPORT_SYMBOL(fki_random_wait);

static int cpu_list[NR_CPUS];
static int cpu_list_n;
module_param_array(cpu_list, int, &cpu_list_n, 0444);

int fki_cpu_map(int cpu)
{
	if (!cpu_list_n)
		return cpu;
	return cpu >= 0 && cpu < cpu_list_n ? cpu_list[cpu] : -1;
}

/* ---- guest slots (fki.h, FKI 7) ---- */

static unsigned int slots = 1;
module_param(slots, uint, 0444);
unsigned int fki_slots = 1;	/* slots, once checked */

struct fki_slot {
	int ncpus;		/* the CPUs it claimed (fki_slot_attach); 0: not attached */
	int cpu[NR_CPUS];	/* its CPU i is Linux's cpu[i] */
	atomic_t events;	/* host events raised and not taken yet (fki_events_s) */
};
static struct fki_slot fki_slot[FKI_SLOTS];
static int fki_cpu_slot[NR_CPUS];	/* the slot that claimed a Linux CPU, -1: none */
static DEFINE_MUTEX(fki_slot_lock);
static int fki_cpuhp = -1;

int fki_slot_of_cpu(int cpu)
{
	return cpu >= 0 && cpu < nr_cpu_ids ? READ_ONCE(fki_cpu_slot[cpu]) : -1;
}

/* A slot's CPU i: the CPUs it claimed, or (slot 0 not attached) FKI 6's: Linux's i, or fki's cpu_list[i] */
int fki_cpu_map_s(unsigned int slot, int i)
{
	int n;

	if (slot >= fki_slots || i < 0)
		return -1;
	n = smp_load_acquire(&fki_slot[slot].ncpus);
	if (n)
		return i < n ? READ_ONCE(fki_slot[slot].cpu[i]) : -1;
	return slot == 0 ? fki_cpu_map(i) : -1;
}

/* A claimed CPU stays online: its foreign kernel runs there, on the slot's page tables */
static int fki_cpu_down_prep(unsigned int cpu)
{
	return READ_ONCE(fki_cpu_slot[cpu]) >= 0 ? -EBUSY : 0;
}

int fki_slot_attach(unsigned int slot, const int *cpus, unsigned int n, unsigned long lo, unsigned long hi)
{
	struct fki_slot *s = &fki_slot[slot < FKI_SLOTS ? slot : 0];
	unsigned int i, j;
	int err = 0;

	if (slot >= fki_slots || !n || n > nr_cpu_ids || lo >= hi)
		return -EINVAL;
	mutex_lock(&fki_slot_lock);
	cpus_read_lock();
	if (s->ncpus) {
		err = -EBUSY;
		goto out;
	}
	for (i = 0; i < n; i++) {
		int c = cpus ? cpus[i] : (slot == 0 ? fki_cpu_map(i) : -1);

		if (c < 0 || c >= nr_cpu_ids || !cpu_online(c)) {
			pr_err("fki: slot %u: CPU %d is not an online CPU\n", slot, c);
			err = -EINVAL;
			goto out;
		}
		if (fki_cpu_slot[c] >= 0) {
			pr_err("fki: slot %u: CPU %d is slot %d's\n", slot, c, fki_cpu_slot[c]);
			err = -EBUSY;
			goto out;
		}
		for (j = 0; j < i; j++)
			if (s->cpu[j] == c) {
				pr_err("fki: slot %u: CPU %d named twice\n", slot, c);
				err = -EINVAL;
				goto out;
			}
		s->cpu[i] = c;
	}
	if (slot) {
		err = fki_arch_slot_attach(slot, s->cpu, n, lo, hi);
		if (err)
			goto out;
	}
	for (i = 0; i < n; i++)
		WRITE_ONCE(fki_cpu_slot[s->cpu[i]], slot);
	atomic_set(&s->events, 0);
	smp_store_release(&s->ncpus, n);
	pr_info("fki: slot %u: %u CPUs from %d%s\n", slot, n, s->cpu[0], slot ? ", on page tables of its own" : "");
out:
	cpus_read_unlock();
	mutex_unlock(&fki_slot_lock);
	return err;
}
EXPORT_SYMBOL(fki_slot_attach);

void fki_slot_detach(unsigned int slot)
{
	struct fki_slot *s;
	int i, n;

	if (slot >= fki_slots)
		return;
	s = &fki_slot[slot];
	mutex_lock(&fki_slot_lock);
	cpus_read_lock();
	n = s->ncpus;
	if (n) {
		WRITE_ONCE(s->ncpus, 0);
		if (slot)
			fki_arch_slot_detach(slot, s->cpu, n);
		for (i = 0; i < n; i++)
			WRITE_ONCE(fki_cpu_slot[s->cpu[i]], -1);
		pr_info("fki: slot %u: CPUs back to Linux\n", slot);
	}
	cpus_read_unlock();
	mutex_unlock(&fki_slot_lock);
}
EXPORT_SYMBOL(fki_slot_detach);

int fki_bind_cpu_s(unsigned int slot, int cpu)
{
	cpu = fki_cpu_map_s(slot, cpu);
	if (cpu < 0 || cpu >= nr_cpu_ids || !cpu_online(cpu))
		return -EINVAL;
	return set_cpus_allowed_ptr(current, cpumask_of(cpu));
}
EXPORT_SYMBOL(fki_bind_cpu_s);

int fki_bind_cpu(int cpu)
{
	return fki_bind_cpu_s(0, cpu);
}
EXPORT_SYMBOL(fki_bind_cpu);

int fki_num_cpus_s(unsigned int slot)
{
	int n;

	if (slot >= fki_slots)
		return 0;
	n = smp_load_acquire(&fki_slot[slot].ncpus);
	if (n)
		return n;
	return slot ? 0 : cpu_list_n ? cpu_list_n : num_online_cpus();
}
EXPORT_SYMBOL(fki_num_cpus_s);

int fki_num_cpus(void)
{
	return fki_num_cpus_s(0);
}
EXPORT_SYMBOL(fki_num_cpus);

void *fki_thread_start_s(unsigned int slot, int (*fn)(void *), void *arg, int cpu, const char *name)
{
	struct task_struct *t;

	cpu = fki_cpu_map_s(slot, cpu);
	if (cpu < 0 || cpu >= nr_cpu_ids || !cpu_online(cpu))
		return NULL;
	t = kthread_create(fn, arg, "%s", name);
	if (IS_ERR(t))
		return NULL;
	kthread_bind(t, cpu);
	get_task_struct(t);
	wake_up_process(t);
	return t;
}
EXPORT_SYMBOL(fki_thread_start_s);

void *fki_thread_start(int (*fn)(void *), void *arg, int cpu, const char *name)
{
	return fki_thread_start_s(0, fn, arg, cpu, name);
}
EXPORT_SYMBOL(fki_thread_start);

void *fki_thread_start_host(int (*fn)(void *), void *arg, int rt, int *cpu_out, const char *name)
{
	struct task_struct *t = kthread_create(fn, arg, "%s", name);
	int c, cpu = -1, last = -1;

	if (IS_ERR(t))
		return NULL;
	/* choose, bind and wake under the slot lock and the hotplug lock (fki_slot_attach's order): no attach can claim
	 * the CPU and no unplug can take it between the choice and the wake */
	mutex_lock(&fki_slot_lock);
	cpus_read_lock();
	for_each_online_cpu(c) {
		last = c;
		if (fki_slot_of_cpu(c) < 0)
			cpu = c;
	}
	if (cpu < 0) {		/* sharing a foreign kernel's CPU: never at FIFO there, it could starve that CPU */
		cpu = last;
		rt = 0;
		pr_warn("fki: %s: every online CPU is a slot's: on CPU %d, with its foreign kernel, not FIFO\n", name, cpu);
	}
	kthread_bind(t, cpu);
	if (rt)
		sched_set_fifo_low(t);
	get_task_struct(t);
	wake_up_process(t);
	cpus_read_unlock();
	mutex_unlock(&fki_slot_lock);
	if (cpu_out)
		*cpu_out = cpu;
	return t;
}
EXPORT_SYMBOL(fki_thread_start_host);

void fki_thread_stop(void *thread)
{
	if (thread) {
		kthread_stop(thread);
		put_task_struct(thread);
	}
}
EXPORT_SYMBOL(fki_thread_stop);

int fki_thread_should_stop(void)
{
	return kthread_should_stop();
}
EXPORT_SYMBOL(fki_thread_should_stop);

void fki_thread_wait(const volatile unsigned long *flag)
{
	for (;;) {
		set_current_state(TASK_INTERRUPTIBLE);
		if (READ_ONCE(*flag) || kthread_should_stop())
			break;
		schedule();
	}
	__set_current_state(TASK_RUNNING);
}
EXPORT_SYMBOL(fki_thread_wait);

void fki_thread_wake(void *thread)
{
	if (thread)
		wake_up_process(thread);
}
EXPORT_SYMBOL(fki_thread_wake);

void fki_msleep(unsigned int ms)
{
	unsigned long t = msecs_to_jiffies(ms) + 1;

	while (t)
		t = schedule_timeout_idle(t);
}
EXPORT_SYMBOL(fki_msleep);

void fki_usleep(unsigned int min_us, unsigned int max_us)
{
	usleep_range_state(min_us, max_us, TASK_IDLE);	/* usleep_range_idle() is 6.13+; this is the same sleep on 6.8 and later */
}
EXPORT_SYMBOL(fki_usleep);

/* ---- running Linux from inside fki_enter() ---- */

struct fki_runs {
	void (*fn)(void *);
	void *arg;
};

static void fki_net_drain_freeq(void);

/*
 * fn runs with interrupts on and turns them off again; then, with interrupts on, the frames the foreign kernel took are
 * freed, and before it resumes, fki_fpsimd_forget
 */
static void fki_runs_then_forget(void *p)
{
	struct fki_runs *r = p;

	r->fn(r->arg);
	local_irq_enable();
	fki_net_drain_freeq();
	fki_fpsimd_forget();
	local_irq_disable();
}

static void fki_linux_runs(void (*fn)(void *), void *arg)
{
	struct fki_runs r = { fn, arg };

	fki_arch_linux_runs(fki_runs_then_forget, &r);
}

void fki_linux_runs_ext(void (*fn)(void *), void *arg)
{
	fki_linux_runs(fn, arg);
}

struct fki_idle_args { fki_u64 ns; const volatile unsigned int *wake; unsigned int slot; };

static struct task_struct *fki_idle_task[NR_CPUS];	/* the task sleeping in fki_idle_until on each CPU, for wakeups */

static void fki_idle_body(void *p)
{
	struct fki_idle_args *a = p;
	ktime_t t = ns_to_ktime(a->ns);

	local_irq_enable();
	preempt_enable();
	set_current_state(TASK_IDLE);
	WRITE_ONCE(fki_idle_task[smp_processor_id()], current);
	smp_mb();	/* pairs with fki_kick_cpu: it sees this task, or this sees the word (or the host event) it set first */
	if ((!a->wake || !READ_ONCE(*a->wake)) &&
	    !(smp_processor_id() == fki_cpu_map_s(a->slot, 0) && atomic_read(&fki_slot[a->slot].events)))
		schedule_hrtimeout_range(&t, 50000, HRTIMER_MODE_REL);
	__set_current_state(TASK_RUNNING);
	WRITE_ONCE(fki_idle_task[smp_processor_id()], NULL);
	preempt_disable();
	local_irq_disable();
}

static void fki_yield_body(void *p)
{
	local_irq_enable();
	preempt_enable();
	cond_resched();
	preempt_disable();
	local_irq_disable();
}

void fki_idle_until_s(unsigned int slot, fki_u64 counter_deadline, fki_u64 max_ns, const volatile unsigned int *wake)
{
	u64 now = fki_counter(), freq = fki_counter_frequency(), ns;
	struct fki_idle_args a;

	if (counter_deadline <= now) {
		/* already due: still let Linux take its interrupts and reschedule (an idle loop that never sleeps starves it) */
		fki_linux_runs(fki_yield_body, NULL);
		return;
	}
	ns = div64_u64((counter_deadline - now) * 1000000ULL, freq) * 1000ULL;
	if (ns > max_ns)
		ns = max_ns;
	a.ns = ns;
	a.wake = wake;
	a.slot = slot < fki_slots ? slot : 0;
	fki_linux_runs(fki_idle_body, &a);
}
EXPORT_SYMBOL(fki_idle_until_s);

void fki_idle_until(fki_u64 counter_deadline, fki_u64 max_ns, const volatile unsigned int *wake)
{
	fki_idle_until_s(0, counter_deadline, max_ns, wake);
}
EXPORT_SYMBOL(fki_idle_until);

void fki_yield(void)
{
	fki_linux_runs(fki_yield_body, NULL);
}
EXPORT_SYMBOL(fki_yield);

/*
 * Make the foreign kernel on a CPU look at what another CPU left for it: wake it if it sleeps in fki_idle_until,
 * otherwise interrupt that CPU (its user code runs with interrupts on; its kernel looks where it enables its own).
 * Callable with interrupts off.
 */
static atomic_t fki_kick_claimed[NR_CPUS];
static void fki_kick_fn(void *unused) { atomic_set_release(&fki_kick_claimed[smp_processor_id()], 0); }
static DEFINE_PER_CPU(call_single_data_t, fki_kick_csd);

void fki_kick_cpu_s(unsigned int slot, int cpu)
{
	struct task_struct *t;

	cpu = fki_cpu_map_s(slot, cpu);
	if (cpu < 0 || cpu >= nr_cpu_ids)
		return;
	smp_mb();	/* the caller's pending word before the idle task: pairs with fki_idle_body */
	t = READ_ONCE(fki_idle_task[cpu]);
	if (t)
		wake_up_process(t);
	else if (cpu != smp_processor_id() && atomic_cmpxchg_acquire(&fki_kick_claimed[cpu], 0, 1) == 0) {
		/* irq_work_queue_on is not exported; an IPI already on its way (claimed) is just as good */
		if (smp_call_function_single_async(cpu, per_cpu_ptr(&fki_kick_csd, cpu)))
			atomic_set_release(&fki_kick_claimed[cpu], 0);
	}
}
EXPORT_SYMBOL(fki_kick_cpu_s);

void fki_kick_cpu(int cpu)
{
	fki_kick_cpu_s(0, cpu);
}
EXPORT_SYMBOL(fki_kick_cpu);

/* ---- host events ---- */

/*
 * From any Linux context: the events are pending, and the foreign kernel's first CPU is made to look. Raised on that
 * CPU itself there is nothing to wake or interrupt: the foreign kernel is off it, inside a call of fki's that let Linux
 * run, and asks for its events (fki_events) when that call returns.
 */
void fki_event_raise_s(unsigned int slot, unsigned int events)
{
	if (slot >= fki_slots)
		return;
	atomic_or(events, &fki_slot[slot].events);
	preempt_disable();	/* fki_kick_cpu() asks which CPU this is */
	fki_kick_cpu_s(slot, 0);
	preempt_enable();
}

unsigned int fki_events_s(unsigned int slot)
{
	atomic_t *e = &fki_slot[slot < fki_slots ? slot : 0].events;

	return slot < fki_slots && atomic_read(e) ? atomic_xchg(e, 0) : 0;
}
EXPORT_SYMBOL(fki_events_s);

unsigned int fki_events(void)
{
	return fki_events_s(0);
}
EXPORT_SYMBOL(fki_events);

void fki_realtime(fki_u64 *sec, fki_u64 *nsec)
{
	struct timespec64 ts;

	ktime_get_real_ts64(&ts);
	*sec = ts.tv_sec;
	*nsec = ts.tv_nsec;
}
EXPORT_SYMBOL(fki_realtime);

/*
 * A virtual Ethernet link to each slot's foreign kernel: the Linux netdev "xnu<slot>". What Linux transmits on it is
 * queued for the foreign kernel (fki_net_recv); what the foreign kernel sends (fki_net_send) arrives on it as received
 * frames.
 */
#define FKI_NET_QLEN 1024
static struct net_device *fki_netdev[FKI_SLOTS];
static struct sk_buff_head fki_net_rxq[FKI_SLOTS];	/* Linux -> foreign */
/*
 * Frames the foreign kernel has taken (fki_net_recv), freed later where Linux runs with interrupts on (a free with them
 * off defers to a softirq that cannot run until they are back on anyway).
 */
static struct sk_buff_head fki_net_freeq;

static void fki_net_drain_freeq(void)
{
	struct sk_buff *skb;

	if (skb_queue_empty_lockless(&fki_net_freeq))
		return;
	while ((skb = skb_dequeue(&fki_net_freeq)) != NULL)
		dev_consume_skb_any(skb);
}

static netdev_tx_t fki_net_xmit(struct sk_buff *skb, struct net_device *dev)
{
	unsigned int slot = *(unsigned int *)netdev_priv(dev);
	int first = fki_cpu_map_s(slot, 0);	/* the foreign kernel's first CPU */
	struct task_struct *t;

	if (skb_queue_len(&fki_net_rxq[slot]) >= FKI_NET_QLEN) {
		dev->stats.tx_dropped++;
		dev_kfree_skb_any(skb);
		return NETDEV_TX_OK;
	}
	dev->stats.tx_packets++;
	dev->stats.tx_bytes += skb->len;
	skb_queue_tail(&fki_net_rxq[slot], skb);
	t = first >= 0 && first < nr_cpu_ids ? READ_ONCE(fki_idle_task[first]) : NULL;
	if (t)
		wake_up_process(t);	/* the foreign kernel's first CPU is idle: let it see the frame now */
	return NETDEV_TX_OK;
}

static int fki_net_up(struct net_device *dev) { netif_start_queue(dev); return 0; }
static int fki_net_down(struct net_device *dev) { netif_stop_queue(dev); return 0; }

static const struct net_device_ops fki_net_ops = {
	.ndo_open = fki_net_up,
	.ndo_stop = fki_net_down,
	.ndo_start_xmit = fki_net_xmit,
	.ndo_set_mac_address = eth_mac_addr,
	.ndo_validate_addr = eth_validate_addr,
};

struct fki_net_io { const void *in; void *out; unsigned long len; long result; struct net_device *dev; };

static void fki_net_send_body(void *p)
{
	struct fki_net_io *io = p;
	struct net_device *dev = io->dev;
	struct sk_buff *skb;

	io->result = -ENODEV;
	if (!dev || io->len < ETH_HLEN || io->len > ETH_FRAME_LEN + 4)
		return;
	skb = netdev_alloc_skb(dev, io->len + NET_IP_ALIGN);
	if (!skb) {
		dev->stats.rx_dropped++;
		io->result = -ENOMEM;
		return;
	}
	skb_reserve(skb, NET_IP_ALIGN);
	skb_put_data(skb, io->in, io->len);
	skb->protocol = eth_type_trans(skb, dev);
	dev->stats.rx_packets++;
	dev->stats.rx_bytes += io->len;
	local_irq_enable();	/* netif_rx re-enables bottom halves, which must not happen with interrupts off */
	fki_net_drain_freeq();
	netif_rx(skb);
	local_irq_disable();
	io->result = io->len;
}

long fki_net_send_s(unsigned int slot, const void *frame, unsigned long len)
{
	struct fki_net_io io = { .in = frame, .len = len, .dev = slot < fki_slots ? fki_netdev[slot] : NULL };

	fki_linux_runs(fki_net_send_body, &io);
	return io.result;
}
EXPORT_SYMBOL(fki_net_send_s);

long fki_net_send(const void *frame, unsigned long len)
{
	return fki_net_send_s(0, frame, len);
}
EXPORT_SYMBOL(fki_net_send);

/*
 * Without letting Linux run: the queue's lock is taken with interrupts off anyway, and the copy needs nothing of Linux's
 * but the frame. A receive used to be a pass through fki_linux_runs (a stack switch, interrupts on and off, the FP/SIMD
 * state given up) for every frame. The frame is freed later (fki_net_freeq).
 */
long fki_net_recv_s(unsigned int slot, void *buf, unsigned long len)
{
	struct sk_buff_head *q = &fki_net_rxq[slot < fki_slots ? slot : 0];
	struct sk_buff *skb;
	long ret;

	if (slot >= fki_slots || skb_queue_empty_lockless(q))
		return 0;
	skb = skb_dequeue(q);
	if (!skb)
		return 0;
	if (skb->len > len)
		ret = -EMSGSIZE;
	else if (skb_copy_bits(skb, 0, buf, skb->len) == 0)
		ret = skb->len;
	else
		ret = -EIO;
	skb_queue_tail(&fki_net_freeq, skb);
	return ret;
}
EXPORT_SYMBOL(fki_net_recv_s);

long fki_net_recv(void *buf, unsigned long len)
{
	return fki_net_recv_s(0, buf, len);
}
EXPORT_SYMBOL(fki_net_recv);

long fki_net_pending_s(unsigned int slot)
{
	return slot < fki_slots ? skb_queue_len(&fki_net_rxq[slot]) : 0;
}
EXPORT_SYMBOL(fki_net_pending_s);

long fki_net_pending(void)
{
	return fki_net_pending_s(0);
}
EXPORT_SYMBOL(fki_net_pending);

/* ---- host file backing store ---- */

void *fki_file_open(const char *path, int writable, fki_u64 *size)
{
	struct file *f = filp_open(path, (writable ? O_RDWR : O_RDONLY) | O_LARGEFILE, 0);

	if (IS_ERR(f))
		return NULL;
	if (size)	/* the mapping's host: a block device's own size (a device node's inode says 0) */
		*size = i_size_read(f->f_mapping->host);
	return f;
}
EXPORT_SYMBOL(fki_file_open);

#define FKI_FILE_CHUNK (256UL << 10)

static long fki_file_rw_body(void *file, int write, void *buf, unsigned long len, fki_u64 off);
struct fki_file_args { void *file; int write; void *buf; unsigned long len; fki_u64 off; long ret; };
static void fki_file_rw_thunk(void *p)
{
	struct fki_file_args *a = p;
	a->ret = fki_file_rw_body(a->file, a->write, a->buf, a->len, a->off);
}

long fki_file_rw(void *file, int write, void *buf, unsigned long len, fki_u64 off)
{
	struct fki_file_args a = { file, write, buf, len, off, -EIO };

	if (!file || (write && !(((struct file *)file)->f_mode & FMODE_WRITE)))
		return -EBADF;		/* (a file opened to read: kernel_write() says so with a WARN) */
	fki_linux_runs(fki_file_rw_thunk, &a);
	return a.ret;
}
EXPORT_SYMBOL(fki_file_rw);

static long fki_file_rw_body(void *file, int write, void *buf, unsigned long len, fki_u64 off)
{
	struct file *f = file;
	unsigned long done = 0;
	long ret = 0;
	void *bounce;

	local_irq_enable();
	preempt_enable();
	bounce = kvmalloc(min(len, FKI_FILE_CHUNK), GFP_KERNEL);
	if (!bounce)
		ret = -ENOMEM;
	while (bounce && done < len) {
		unsigned long n = min(len - done, FKI_FILE_CHUNK);
		loff_t pos = off + done;
		ssize_t r;

		if (write) {
			preempt_disable(); local_irq_disable();
			memcpy(bounce, (char *)buf + done, n);
			local_irq_enable(); preempt_enable();
			r = kernel_write(f, bounce, n, &pos);
		} else {
			r = kernel_read(f, bounce, n, &pos);
			if (r > 0) {
				preempt_disable(); local_irq_disable();
				memcpy((char *)buf + done, bounce, r);
				local_irq_enable(); preempt_enable();
			}
		}
		if (r < 0) {
			ret = r;
			break;
		}
		done += r;
		if ((unsigned long)r < n)
			break;
	}
	kvfree(bounce);
	preempt_disable();
	local_irq_disable();
	return ret < 0 && !done ? ret : (long)done;
}

/*
 * fki_file_rw without the bounce buffer: kva is memory Linux maps (the foreign kernel's DRAM in the linear map), which the
 * file is read into or written from directly, with interrupts and preemption on.
 */
static void fki_file_rw_direct_thunk(void *p)
{
	struct fki_file_args *a = p;
	struct file *f = a->file;
	unsigned long done = 0;
	long ret = 0;

	local_irq_enable();
	preempt_enable();
	while (done < a->len) {
		unsigned long n = min(a->len - done, FKI_FILE_CHUNK);
		loff_t pos = a->off + done;
		ssize_t r = a->write ? kernel_write(f, (char *)a->buf + done, n, &pos)
				     : kernel_read(f, (char *)a->buf + done, n, &pos);

		if (r < 0) {
			ret = r;
			break;
		}
		done += r;
		if ((unsigned long)r < n)
			break;
	}
	preempt_disable();
	local_irq_disable();
	a->ret = ret < 0 && !done ? ret : (long)done;
}

long fki_file_rw_direct(void *file, int write, void *kva, unsigned long len, fki_u64 off)
{
	struct fki_file_args a = { file, write, kva, len, off, -EIO };

	if (!file || (write && !(((struct file *)file)->f_mode & FMODE_WRITE)))
		return -EBADF;
	if (!len)
		return 0;
	/*
	 * Linux's linear map, not virt_addr_valid(): a carve-out's pages are ZONE_DEVICE memory, mapped there but not in
	 * memblock, which virt_addr_valid() asks
	 */
	if (!fki_arch_linear(kva, len))
		return -EINVAL;		/* the caller uses fki_file_rw */
	fki_linux_runs(fki_file_rw_direct_thunk, &a);
	return a.ret;
}
EXPORT_SYMBOL(fki_file_rw_direct);

/* The arguments are on the foreign stack: read before Linux runs and written after, with IRQs and preemption off. */
static void fki_file_sync_thunk(void *p)
{
	struct fki_file_args *a = p;
	struct file *f = a->file;
	long ret;

	local_irq_enable();
	preempt_enable();
	ret = vfs_fsync(f, 0);
	preempt_disable();
	local_irq_disable();
	a->ret = ret;
}

long fki_file_sync(void *file)
{
	struct fki_file_args a = { .file = file, .ret = -EIO };

	if (!file)
		return -EBADF;
	fki_linux_runs(fki_file_sync_thunk, &a);
	return a.ret;
}
EXPORT_SYMBOL(fki_file_sync);

long fki_file_pwrite(void *file, const void *buf, unsigned long len, fki_u64 off)
{
	loff_t pos = off;

	if (!file || !(((struct file *)file)->f_mode & FMODE_WRITE))
		return -EBADF;
	return kernel_write(file, buf, len, &pos);
}
EXPORT_SYMBOL(fki_file_pwrite);

long fki_file_sync_task(void *file)
{
	might_sleep();
	if (!file)
		return -EBADF;
	return vfs_fsync(file, 0);
}
EXPORT_SYMBOL(fki_file_sync_task);

void fki_file_close(void *file)
{
	if (file)
		filp_close(file, NULL);
}
EXPORT_SYMBOL(fki_file_close);

/* ---- module init / exit ---- */

static int __init fki_init(void)
{
	unsigned int s;
	int err, cpu;

	if (slots < 1 || slots > FKI_SLOTS) {
		pr_err("fki: slots=%u: 1 to %d\n", slots, FKI_SLOTS);
		return -EINVAL;
	}
	fki_slots = slots;
	for (cpu = 0; cpu < NR_CPUS; cpu++)
		fki_cpu_slot[cpu] = -1;
	for_each_possible_cpu(cpu)
		INIT_CSD(per_cpu_ptr(&fki_kick_csd, cpu), fki_kick_fn, NULL);
	err = fki_arch_init();
	if (err)
		return err;
	err = fki_chan_init();
	if (err) {
		pr_err("fki: no byte channels (%d)\n", err);
		fki_arch_exit();
		return err;
	}
	fki_cpuhp = cpuhp_setup_state_nocalls(CPUHP_AP_ONLINE_DYN, "fki/slot:online", NULL, fki_cpu_down_prep);
	if (fki_cpuhp < 0) {
		pr_err("fki: no CPU hotplug state (%d)\n", fki_cpuhp);
		fki_chan_exit();
		fki_arch_exit();
		return fki_cpuhp;
	}
	for (s = 0; s < FKI_SLOTS; s++)
		skb_queue_head_init(&fki_net_rxq[s]);
	skb_queue_head_init(&fki_net_freeq);
	err = fki_hostcall_init();
	if (err)
		pr_warn("fki: no /dev/xnu-hostcall (%d)\n", err);
	for (s = 0; s < fki_slots; s++) {
		struct net_device *dev = alloc_etherdev(sizeof(unsigned int));

		if (!dev)
			break;	/* no link; the rest of fki still works */
		*(unsigned int *)netdev_priv(dev) = s;
		snprintf(dev->name, IFNAMSIZ, "xnu%u", s);
		dev->netdev_ops = &fki_net_ops;
		eth_hw_addr_random(dev);
		dev->min_mtu = 68;
		dev->max_mtu = ETH_DATA_LEN;
		err = register_netdev(dev);
		if (err) {
			free_netdev(dev);
			pr_warn("fki: no xnu%u link (%d)\n", s, err);
			break;
		}
		fki_netdev[s] = dev;
	}
	if (fki_slots > 1)
		pr_info("fki: %u guest slots\n", fki_slots);
	return 0;
}

static void __exit fki_exit(void)
{
	unsigned int s;

	fki_hostcall_exit();
	fki_chan_exit();
	for (s = 0; s < FKI_SLOTS; s++) {
		if (fki_netdev[s]) {
			unregister_netdev(fki_netdev[s]);
			free_netdev(fki_netdev[s]);
			fki_netdev[s] = NULL;
		}
		skb_queue_purge(&fki_net_rxq[s]);
	}
	skb_queue_purge(&fki_net_freeq);
	cpuhp_remove_state_nocalls(fki_cpuhp);
	fki_arch_exit();
}
module_init(fki_init);
module_exit(fki_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Foreign kernel interface v1");
