// SPDX-License-Identifier: GPL-2.0-only
// Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
/*
 * Foreign kernel interface, version 1: native arm64 (EL1) backend.
 */
#include "fki.h"
#include "fki_internal.h"
#include <linux/efi.h>
#include <linux/gfp.h>
#include <linux/io.h>
#include <linux/ioport.h>
#include <linux/irqflags.h>
#include <linux/kprobes.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/preempt.h>
#include <linux/printk.h>
#include <linux/sched.h>
#include <linux/smp.h>
#include <linux/uaccess.h>
#include <linux/bitmap.h>
#include <linux/delay.h>
#include <linux/memremap.h>
#include <linux/mutex.h>
#include <linux/pgtable.h>
#include <linux/rcupdate.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/vmalloc.h>
#include <asm/arch_timer.h>
#include <asm/barrier.h>
#include <asm/cpufeature.h>
#include <asm/mmu.h>
#include <asm/mmu_context.h>
#include <asm/neon.h>
#include <asm/simd.h>
#include <asm/stacktrace.h>
#include <asm/sysreg.h>
#include <asm/tlbflush.h>
#include <asm/virt.h>

unsigned long fki_caps(void)
{
	unsigned long caps = FKI_CAP_EXEC_ONLY;

	if (system_supports_address_auth())
		caps |= FKI_CAP_PAC;
	return caps;
}
EXPORT_SYMBOL(fki_caps);

int fki_cpu_id(void)
{
	return smp_processor_id();
}
EXPORT_SYMBOL(fki_cpu_id);

/*
 * Out-of-tree form only: stock kernels do not export set_memory_x(). The in-tree FKI
 * patch calls it directly; here it is found once through kallsyms (via a kprobe).
 */
typedef int (*set_memory_fn)(unsigned long addr, int numpages);
typedef struct page *(*alloc_contig_fn)(unsigned long nr_pages, gfp_t gfp, int nid, nodemask_t *nodemask);
typedef void (*free_contig_fn)(unsigned long pfn, unsigned long nr_pages);
static alloc_contig_fn p_alloc_contig;
static free_contig_fn p_free_contig;
struct cma;
static struct cma **p_cma_area;	/* the default CMA area (cma= on the command line), if any */
static struct page *(*p_cma_alloc)(struct cma *, unsigned long, unsigned int, bool);	/* not exported on every kernel */
static bool (*p_cma_release)(struct cma *, const struct page *, unsigned long);
static set_memory_fn p_set_memory_x, p_set_memory_nx;
static unsigned long p_stext, p_end;
static u64 *p_kimage_voffset;
static int (*p_efi_mem_type)(unsigned long);	/* the firmware's memory map: is the carve-out RAM at all */
static struct mm_struct *p_init_mm;	/* the kernel's page tables (init_mm is not exported): the foreign window */

static int fki_resolve(void)
{
	static unsigned long (*lookup)(const char *);
	struct kprobe kp = { .symbol_name = "kallsyms_lookup_name" };

	if (p_set_memory_x && p_set_memory_nx && p_init_mm)
		return 0;
	if (!lookup) {
		if (register_kprobe(&kp))
			return -ENOENT;
		lookup = (void *)kp.addr;
		unregister_kprobe(&kp);
	}
	p_set_memory_x = (set_memory_fn)lookup("set_memory_x");
	p_alloc_contig = (alloc_contig_fn)lookup("alloc_contig_pages_noprof");
	if (!p_alloc_contig)
		p_alloc_contig = (alloc_contig_fn)lookup("alloc_contig_pages");
	p_free_contig = (free_contig_fn)lookup("free_contig_range");
	p_cma_area = (struct cma **)lookup("dma_contiguous_default_area");
	p_cma_alloc = (void *)lookup("cma_alloc");
	p_cma_release = (void *)lookup("cma_release");
	p_set_memory_nx = (set_memory_fn)lookup("set_memory_nx");
	p_stext = lookup("_stext");
	p_end = lookup("_end");
	p_kimage_voffset = (u64 *)lookup("kimage_voffset");
	p_efi_mem_type = (void *)lookup("efi_mem_type");
	p_init_mm = (struct mm_struct *)lookup("init_mm");
	return p_set_memory_x && p_set_memory_nx && p_init_mm ? 0 : -ENOENT;
}

int fki_region_alloc(unsigned long size, struct fki_region *r)
{
	unsigned long n = PAGE_ALIGN(size) >> PAGE_SHIFT;
	void *va;
	int err;

	/* vmap() memory is never executable on current kernels; vmalloc + set_memory_x is (out-of-tree form). */
	err = fki_resolve();
	if (err)
		return err;
	va = vzalloc(n << PAGE_SHIFT);
	if (!va)
		return -ENOMEM;
	err = p_set_memory_x((unsigned long)va, n);
	if (err) {
		vfree(va);
		return err;
	}
	r->va = va;
	r->pa = page_to_phys(vmalloc_to_page(va));
	r->size = n << PAGE_SHIFT;
	r->handle = NULL;
	return 0;
}
EXPORT_SYMBOL(fki_region_alloc);

void fki_region_free(struct fki_region *r)
{
	p_set_memory_nx((unsigned long)r->va, r->size >> PAGE_SHIFT);
	vfree(r->va);
}
EXPORT_SYMBOL(fki_region_free);

#define FKI_SCTLR_EN (SCTLR_ELx_ENIA | SCTLR_ELx_ENIB | SCTLR_ELx_ENDA | SCTLR_ELx_ENDB)

static __always_inline void keys_read(struct fki_pac_keys *k)
{
	k->ia[0] = read_sysreg_s(SYS_APIAKEYLO_EL1); k->ia[1] = read_sysreg_s(SYS_APIAKEYHI_EL1);
	k->ib[0] = read_sysreg_s(SYS_APIBKEYLO_EL1); k->ib[1] = read_sysreg_s(SYS_APIBKEYHI_EL1);
	k->da[0] = read_sysreg_s(SYS_APDAKEYLO_EL1); k->da[1] = read_sysreg_s(SYS_APDAKEYHI_EL1);
	k->db[0] = read_sysreg_s(SYS_APDBKEYLO_EL1); k->db[1] = read_sysreg_s(SYS_APDBKEYHI_EL1);
	k->ga[0] = read_sysreg_s(SYS_APGAKEYLO_EL1); k->ga[1] = read_sysreg_s(SYS_APGAKEYHI_EL1);
	k->sctlr_en = read_sysreg(sctlr_el1) & FKI_SCTLR_EN;
}

static __always_inline void keys_write(const struct fki_pac_keys *k)
{
	write_sysreg_s(k->ia[0], SYS_APIAKEYLO_EL1); write_sysreg_s(k->ia[1], SYS_APIAKEYHI_EL1);
	write_sysreg_s(k->ib[0], SYS_APIBKEYLO_EL1); write_sysreg_s(k->ib[1], SYS_APIBKEYHI_EL1);
	write_sysreg_s(k->da[0], SYS_APDAKEYLO_EL1); write_sysreg_s(k->da[1], SYS_APDAKEYHI_EL1);
	write_sysreg_s(k->db[0], SYS_APDBKEYLO_EL1); write_sysreg_s(k->db[1], SYS_APDBKEYHI_EL1);
	write_sysreg_s(k->ga[0], SYS_APGAKEYLO_EL1); write_sysreg_s(k->ga[1], SYS_APGAKEYHI_EL1);
	sysreg_clear_set(sctlr_el1, FKI_SCTLR_EN, k->sctlr_en & FKI_SCTLR_EN);
	isb();
}

void fki_fpsimd_forget(void)
{
#ifdef scoped_ksimd	/* 6.19 on: kernel_neon_begin() takes the caller's buffer (the change that brought scoped_ksimd()) */
	struct user_fpsimd_state scratch;	/* where Linux would save a kernel-mode state over a context switch: none here */

	kernel_neon_begin(&scratch);
	kernel_neon_end(&scratch);
#else
	kernel_neon_begin();
	kernel_neon_end();
#endif
}

__attribute__((target("branch-protection=none"))) unsigned long fki_enter(const struct fki_pac_keys *foreign, struct fki_pac_keys *saved)
{
	unsigned long flags;

	fki_fpsimd_forget();
	preempt_disable();
	local_irq_save(flags);
	keys_read(saved);
	keys_write(foreign);
	return flags;
}
EXPORT_SYMBOL(fki_enter);

__attribute__((target("branch-protection=none"))) void fki_leave(unsigned long cookie, const struct fki_pac_keys *saved)
{
	keys_write(saved);
	local_irq_restore(cookie);
	preempt_enable();
}
EXPORT_SYMBOL(fki_leave);

__attribute__((target("branch-protection=none"))) int fki_pac_swap(const struct fki_pac_keys *load, struct fki_pac_keys *save)
{
	keys_read(save);
	keys_write(load);
	return 0;
}
EXPORT_SYMBOL(fki_pac_swap);

fki_u64 fki_counter_frequency(void)
{
	return arch_timer_get_cntfrq();
}
EXPORT_SYMBOL(fki_counter_frequency);

fki_u64 fki_counter(void)
{
	return __arch_counter_get_cntvct();
}
EXPORT_SYMBOL(fki_counter);

/* ---- foreign kernel faults ---- */

/* Each slot's handler: a fault is its slot's whose CPU it is on (a CPU of no slot's: slot 0's, as before slots) */
struct fki_fault {
	unsigned long lo, hi;
	int (*handler)(unsigned long far, unsigned long esr, void *regs);
};
static struct fki_fault fki_faults[FKI_SLOTS];

static struct fki_fault *fki_fault_here(void)
{
	int slot = fki_slot_of_cpu(smp_processor_id());

	return &fki_faults[slot > 0 ? slot : 0];
}

static bool fki_root_sync(unsigned long far);

static int fki_fault_pre(struct kprobe *p, struct pt_regs *kregs)
{
	unsigned long far = kregs->regs[0], esr = kregs->regs[1];
	struct pt_regs *regs = (struct pt_regs *)kregs->regs[2];
	struct fki_fault *f = fki_fault_here();
	int (*h)(unsigned long, unsigned long, void *) = READ_ONCE(f->handler);

	if (user_mode(regs))
		return 0;
	if (fki_root_sync(far)) {	/* a mapping Linux added since the slot's tables were made: there now */
		instruction_pointer_set(kregs, kregs->regs[30]);	/* __do_kernel_fault returns at once */
		return 1;
	}
	if (!h)
		return 0;
	if ((far < f->lo || far >= f->hi) &&
	    (instruction_pointer(regs) < f->lo || instruction_pointer(regs) >= f->hi))
		return 0;
	if (h(far, esr, regs))
		return 0;
	instruction_pointer_set(kregs, kregs->regs[30]);	/* __do_kernel_fault returns at once */
	return 1;
}
NOKPROBE_SYMBOL(fki_fault_pre);

unsigned long fki_regs_pc(void *regs) { return instruction_pointer((struct pt_regs *)regs); }
EXPORT_SYMBOL(fki_regs_pc);
unsigned long fki_regs_lr(void *regs) { return ((struct pt_regs *)regs)->regs[30]; }
EXPORT_SYMBOL(fki_regs_lr);
unsigned long fki_regs_pstate(void *regs) { return ((struct pt_regs *)regs)->pstate; }
EXPORT_SYMBOL(fki_regs_pstate);
void fki_regs_set_pc(void *regs, unsigned long pc) { instruction_pointer_set((struct pt_regs *)regs, pc); }
EXPORT_SYMBOL(fki_regs_set_pc);
void fki_regs_set_reg(void *regs, unsigned int n, unsigned long v) { if (n < 31) ((struct pt_regs *)regs)->regs[n] = v; }
EXPORT_SYMBOL(fki_regs_set_reg);
unsigned long fki_regs_reg(void *regs, unsigned int n) { return n < 31 ? ((struct pt_regs *)regs)->regs[n] : 0; }
EXPORT_SYMBOL(fki_regs_reg);

static struct kprobe fki_fault_kp = { .symbol_name = "__do_kernel_fault", .pre_handler = fki_fault_pre };

static int fki_die_pre(struct kprobe *p, struct pt_regs *kregs)
{
	struct pt_regs *regs = (struct pt_regs *)kregs->regs[1];
	unsigned long esr = kregs->regs[2];
	struct fki_fault *f = fki_fault_here();
	int (*h)(unsigned long, unsigned long, void *) = READ_ONCE(f->handler);

	if (!h || !regs || user_mode(regs))
		return 0;
	if (instruction_pointer(regs) < f->lo || instruction_pointer(regs) >= f->hi)
		return 0;
	if (h(0, esr, regs))
		return 0;
	instruction_pointer_set(kregs, kregs->regs[30]);	/* die returns at once */
	return 1;
}
NOKPROBE_SYMBOL(fki_die_pre);
static struct kprobe fki_die_kp = { .symbol_name = "die", .pre_handler = fki_die_pre };
static int fki_die_registered;

/* The probes on Linux's fault path, while a slot has a handler or page tables of its own (which they keep in step) */
static DEFINE_MUTEX(fki_probe_lock);
static unsigned int fki_probe_users;

static int fki_probes_get(void)
{
	int err = 0;

	mutex_lock(&fki_probe_lock);
	if (!fki_probe_users) {
		err = register_kprobe(&fki_fault_kp);
		if (err)
			goto out;
		fki_die_registered = register_kprobe(&fki_die_kp) == 0;	/* best effort */
		if (!fki_die_registered)
			pr_warn("fki: no die() probe: foreign non-abort exceptions oops\n");
	}
	fki_probe_users++;
out:
	mutex_unlock(&fki_probe_lock);
	return err;
}

static void fki_probes_put(void)
{
	mutex_lock(&fki_probe_lock);
	if (fki_probe_users && !--fki_probe_users) {
		unregister_kprobe(&fki_fault_kp);
		if (fki_die_registered) {
			unregister_kprobe(&fki_die_kp);
			fki_die_registered = 0;
			memset(&fki_die_kp, 0, sizeof(fki_die_kp));
			fki_die_kp.symbol_name = "die";
			fki_die_kp.pre_handler = fki_die_pre;
		}
		memset(&fki_fault_kp, 0, sizeof(fki_fault_kp));
		fki_fault_kp.symbol_name = "__do_kernel_fault";
		fki_fault_kp.pre_handler = fki_fault_pre;
	}
	mutex_unlock(&fki_probe_lock);
}

int fki_fault_register_s(unsigned int slot, unsigned long lo, unsigned long hi,
			 int (*handler)(unsigned long far, unsigned long esr, void *regs))
{
	struct fki_fault *f;
	int err;

	if (slot >= fki_slots || !handler)
		return -EINVAL;
	f = &fki_faults[slot];
	if (READ_ONCE(f->handler))
		return -EBUSY;
	f->lo = lo;
	f->hi = hi;
	WRITE_ONCE(f->handler, handler);
	err = fki_probes_get();
	if (err)
		WRITE_ONCE(f->handler, NULL);
	return err;
}
EXPORT_SYMBOL(fki_fault_register_s);

int fki_fault_register(unsigned long lo, unsigned long hi, int (*handler)(unsigned long far, unsigned long esr, void *regs))
{
	return fki_fault_register_s(0, lo, hi, handler);
}
EXPORT_SYMBOL(fki_fault_register);

void fki_fault_unregister_s(unsigned int slot)
{
	if (slot >= fki_slots || !READ_ONCE(fki_faults[slot].handler))
		return;
	WRITE_ONCE(fki_faults[slot].handler, NULL);
	fki_probes_put();
	synchronize_rcu();	/* a probe that read the handler is out of it */
}
EXPORT_SYMBOL(fki_fault_unregister_s);

void fki_fault_unregister(void)
{
	fki_fault_unregister_s(0);
}
EXPORT_SYMBOL(fki_fault_unregister);

fki_u64 fki_phys_peek(fki_u64 pa)
{
	if (!pfn_valid(PHYS_PFN(pa)))
		return ~0ULL;
	return READ_ONCE(*(u64 *)phys_to_virt(pa & ~7ULL));
}
EXPORT_SYMBOL(fki_phys_peek);

/* ---- contiguous memory and the top foreign window ---- */

static unsigned long carve_base, carve_mb, reserve_mb;
module_param(carve_base, ulong, 0444);
module_param(carve_mb, ulong, 0444);
module_param(reserve_mb, ulong, 0444);
static struct page *resv_pg;
static unsigned long resv_cnt;
static bool resv_used, carve_used[FKI_SLOTS];

static void fki_reserve(void)
{
	unsigned long cnt = ALIGN(reserve_mb << 20, PMD_SIZE) >> PAGE_SHIFT;	/* in L2 blocks: 2 MiB (4 KB granule), 32 MiB (16 KB) */

	if (carve_mb)
		pr_info("fki: %lu MiB at %#lx for the foreign kernel's DRAM (outside the host's memory)\n", carve_mb, carve_base);
	if (!reserve_mb || fki_resolve() || !p_cma_area || !*p_cma_area || !p_cma_alloc)
		return;
	resv_pg = p_cma_alloc(*p_cma_area, cnt, get_order(PMD_SIZE), true);
	if (resv_pg)
		resv_cnt = cnt;
	pr_info("fki: %lu MiB for the foreign kernel's DRAM %s\n", reserve_mb, resv_pg ? "reserved" : "NOT reserved (CMA)");
}

static int fki_carve_check(unsigned long base, unsigned long len)
{
	unsigned long end = base + len;

	if (end < base) {
		pr_err("fki: carve-out [%#lx, %#lx) overflows physical address space\n", base, end);
		return -EINVAL;
	}
	/* (-ENOTSUPP: there is no firmware map to ask. An address the map does not have is no memory at all.) */
	if (p_efi_mem_type && p_efi_mem_type(base) != -ENOTSUPP) {
		unsigned long a;

		for (a = base; a < end; a += SZ_2M) {
			int t = p_efi_mem_type(a);

			if (t != EFI_LOADER_CODE && t != EFI_LOADER_DATA && t != EFI_BOOT_SERVICES_CODE &&
			    t != EFI_BOOT_SERVICES_DATA && t != EFI_CONVENTIONAL_MEMORY) {
				pr_err("fki: carve-out [%#lx, %#lx) is not all RAM (EFI type %d at %#lx); refusing to map (check carve_base, carve_mb and the VM's memory size)\n",
				       base, end, t, a);
				return -EINVAL;
			}
		}
	}
	if (p_stext && p_end && p_kimage_voffset) {
		unsigned long k_start = p_stext - *p_kimage_voffset;
		unsigned long k_end = p_end - *p_kimage_voffset;

		if (base < k_end && k_start < end) {
			pr_err("fki: carve-out [%#lx, %#lx) overlaps Linux kernel image [%#lx, %#lx); refusing to map (boot with nokaslr or adjust carve_base)\n",
			       base, end, k_start, k_end);
			return -EBUSY;
		}
	}
	if (region_intersects(base, len, IORESOURCE_SYSTEM_RAM, IORES_DESC_NONE) != REGION_DISJOINT) {
		pr_err("fki: carve-out [%#lx, %#lx) overlaps IORESOURCE_SYSTEM_RAM; refusing to map (check mem= and carve_base)\n",
		       base, end);
		return -EBUSY;
	}
	if (region_intersects(base, len, IORESOURCE_MEM, IORES_DESC_NONE) != REGION_DISJOINT) {
		pr_err("fki: carve-out [%#lx, %#lx) overlaps busy/reserved IORESOURCE_MEM; refusing to map (check /proc/iomem and carve_base)\n",
		       base, end);
		return -EBUSY;
	}
	return 0;
}

/* The carve-out with struct pages, kept until fki goes: a driver may still hold pages of an earlier run. */
static struct dev_pagemap carve_pgmap;
static void *carve_va;
static DEFINE_SPINLOCK(carve_lock);
static unsigned long carve_live[FKI_SLOTS];	/* bytes of each slot's part a foreign kernel has now */

/* Each slot's part of the carve-out: carve_mb in slots= equal parts, whole L2 blocks (one part: all of it) */
static unsigned long fki_carve_part(void)
{
	return ALIGN_DOWN((carve_mb << 20) / fki_slots, PMD_SIZE);
}

/* pa (page aligned) is in the part of the carve-out a slot's foreign kernel has now (carve_lock held) */
static bool fki_carve_live(unsigned long pa)
{
	unsigned long part = fki_carve_part(), slot;

	if ((pa & ~PAGE_MASK) || pa < carve_base || !part)
		return false;
	slot = (pa - carve_base) / part;
	return slot < fki_slots && pa - carve_base - slot * part < carve_live[slot];
}

/* The foreign kernel's page at pa, with a reference; NULL for an address outside the carve-out it has now. */
struct page *fki_foreign_page(unsigned long pa)
{
	struct page *pg = NULL;

	spin_lock(&carve_lock);
	if (fki_carve_live(pa)) {
		pg = pfn_to_page(PHYS_PFN(pa));
		get_page(pg);
	}
	spin_unlock(&carve_lock);
	return pg;
}

/* Whether the host holds the foreign kernel's page at pa (a mapping, a file, a driver's pin); -EFAULT as above. */
int fki_foreign_held(unsigned long pa)
{
	int held = -EFAULT;

	spin_lock(&carve_lock);
	if (fki_carve_live(pa))
		held = page_count(pfn_to_page(PHYS_PFN(pa))) > 1;
	spin_unlock(&carve_lock);
	return held;
}

static bool fki_carve_held(void)
{
	unsigned long pfn;

	for (pfn = PHYS_PFN(carve_pgmap.range.start); pfn <= PHYS_PFN(carve_pgmap.range.end); pfn++)
		if (page_count(pfn_to_page(pfn)) > 1)
			return true;
	return false;
}

static void *fki_carve_map(void)
{
	void *va;

	if (carve_va)
		return carve_va;
	if (fki_carve_check(carve_base, carve_mb << 20))
		return NULL;
	carve_pgmap.type = MEMORY_DEVICE_GENERIC;
	carve_pgmap.range.start = carve_base;
	carve_pgmap.range.end = carve_base + ALIGN_DOWN(carve_mb << 20, PMD_SIZE) - 1;
	carve_pgmap.nr_range = 1;
	va = memremap_pages(&carve_pgmap, numa_node_id());
	if (IS_ERR(va)) {
		pr_warn("fki: no pages for the carve-out at %#lx (%ld)\n", carve_base, PTR_ERR(va));
		return NULL;
	}
	carve_va = va;
	return va;
}

int fki_contig_alloc_s(unsigned int slot, unsigned long size, struct fki_region *r)
{
	unsigned long n = 1, part = fki_carve_part();
	struct page *pg;
	int err = fki_resolve();

	if (err)
		return err;
	if (slot >= fki_slots)
		return -EINVAL;
	/*
	 * Whole L2 blocks (PMD_SIZE: 2 MiB with a 4 KB granule, 32 MiB with 16 KB), the foreign kernel maps its DRAM with
	 * them, all of them inside the slot's part of the carve-out, which has struct pages (fki_carve_map)
	 */
	if (carve_mb && !carve_used[slot] && ALIGN(size, PMD_SIZE) <= part && !(carve_base & (PMD_SIZE - 1))) {
		unsigned long clen = ALIGN(size, PMD_SIZE), base = carve_base + slot * part;
		void *va;

		err = fki_carve_check(base, clen);
		if (err)
			return err;
		va = fki_carve_map();
		if (va) {
			carve_used[slot] = true;
			r->va = va + slot * part;
			r->size = clen;
			memset(r->va, 0, r->size);
			r->pa = base;
			r->handle = (void *)(4UL | (unsigned long)slot << 8);	/* bit 2: the carve-out; the slot above */
			spin_lock(&carve_lock);
			carve_live[slot] = clen;
			spin_unlock(&carve_lock);
			return 0;
		}
		pr_warn("fki: carve-out at %#lx not mappable\n", carve_base);
	}
	if (slot && size >= (64UL << 20)) {
		pr_err("fki: slot %u: %lu MiB of DRAM is more than its part of the carve-out (%lu MiB of carve_mb=%lu, slots=%u)\n",
		       slot, size >> 20, part >> 20, carve_mb, fki_slots);
		return -ENOMEM;
	}
	if (!slot && resv_pg && !resv_used && ALIGN(size, PMD_SIZE) >> PAGE_SHIFT <= resv_cnt) {
		resv_used = true;
		r->va = page_address(resv_pg);
		r->size = ALIGN(size, PMD_SIZE);
		memset(r->va, 0, r->size);
		r->pa = page_to_phys(resv_pg);
		r->handle = (void *)((unsigned long)resv_pg | 2);	/* bit 1: the reservation, kept when freed */
		return 0;
	}
	if (size >= (64UL << 20) && p_cma_area && *p_cma_area && p_cma_alloc && p_cma_release) {
		unsigned long cnt = ALIGN(size, PMD_SIZE) >> PAGE_SHIFT;	/* L2-block aligned and sized */
		pg = p_cma_alloc(*p_cma_area, cnt, get_order(PMD_SIZE), true);
		if (pg) {
			r->va = page_address(pg);
			memset(r->va, 0, cnt << PAGE_SHIFT);
			r->pa = page_to_phys(pg);
			r->size = cnt << PAGE_SHIFT;
			r->handle = (void *)((unsigned long)pg | 1);
				return 0;
		}
	}
	if (!p_alloc_contig)
		return -ENOENT;
	while ((n << PAGE_SHIFT) < size)
		n <<= 1;
	pg = p_alloc_contig(n, GFP_KERNEL | __GFP_NOWARN, numa_node_id(), NULL);
	if (!pg)
		return -ENOMEM;
	r->va = page_address(pg);
	memset(r->va, 0, n << PAGE_SHIFT);
	r->pa = page_to_phys(pg);
	r->size = n << PAGE_SHIFT;
	r->handle = pg;
	return 0;
}
EXPORT_SYMBOL(fki_contig_alloc_s);

int fki_contig_alloc(unsigned long size, struct fki_region *r)
{
	return fki_contig_alloc_s(0, size, r);
}
EXPORT_SYMBOL(fki_contig_alloc);

void fki_contig_free(struct fki_region *r)
{
	if (((unsigned long)r->handle & 7) == 4) {	/* (a struct page's address has its low six bits clear) */
		unsigned long slot = (unsigned long)r->handle >> 8;

		spin_lock(&carve_lock);
		carve_live[slot] = 0;
		spin_unlock(&carve_lock);
		carve_used[slot] = false;
		return;
	}
	if ((unsigned long)r->handle & 2) {
		resv_used = false;	/* back to the reservation, for the next run */
		return;
	}
	if ((unsigned long)r->handle & 1) {
		p_cma_release(*p_cma_area, (struct page *)((unsigned long)r->handle & ~1UL), r->size >> PAGE_SHIFT);
		return;
	}
	if (p_free_contig)
		p_free_contig(page_to_pfn((struct page *)r->handle), r->size >> PAGE_SHIFT);
}
EXPORT_SYMBOL(fki_contig_free);

unsigned fki_page_shift(void)
{
	return PAGE_SHIFT;
}
EXPORT_SYMBOL(fki_page_shift);

static inline void fki_tlb_flush_all(void)
{
	dsb(ishst);
	__tlbi(vmalle1is);
	dsb(ish);
	isb();
}

/* The kernel half's L1 (pud) table for va: Linux's own walk, so 4 KB (L0: 512 entries) and 16 KB (L0: 2) granules alike */
int fki_window_l1(unsigned long va, unsigned long long **l1_va, fki_u64 *l1_pa)
{
#if CONFIG_PGTABLE_LEVELS != 4
	pr_err("fki: the foreign window needs 4-level kernel page tables (48-bit VA), this kernel has %d\n", CONFIG_PGTABLE_LEVELS);
	return -EOPNOTSUPP;
#else
	pgd_t *pgdp;
	p4d_t p4d;

	if (fki_resolve())
		return -ENOENT;
	pgdp = pgd_offset_pgd(p_init_mm->pgd, va);
	if (pgd_none(READ_ONCE(*pgdp)))
		return -ENOENT;
	p4d = READ_ONCE(*p4d_offset(pgdp, va));
	if (p4d_none(p4d) || (p4d_val(p4d) & 3) != 3)
		return -ENOENT;
	*l1_pa = p4d_page_paddr(p4d);
	*l1_va = (unsigned long long *)phys_to_virt(*l1_pa);
	return 0;
#endif
}
EXPORT_SYMBOL(fki_window_l1);

void fki_window_set(unsigned long long *slot, fki_u64 desc)
{
	WRITE_ONCE(*slot, desc);
	fki_tlb_flush_all();
}
EXPORT_SYMBOL(fki_window_set);

/* ---- the guest slots' own kernel page tables (fki.h, FKI 7) ---- */

#define FKI_ROOT_TABLES 4	/* L0, L1, and (16 KB granule) the shared L2: the tables on the way to [lo, hi) */

struct fki_root {
	u64 *l0;			/* what the slot's CPUs' TTBR1 points to */
	unsigned long lo, hi;		/* the foreign kernel's own range: nothing of Linux's or of another slot's */
	u64 *tables[FKI_ROOT_TABLES];	/* the root's own tables (l0 first) */
	unsigned int ntables;
};
static struct fki_root *fki_roots[FKI_SLOTS];
static u64 fki_ttbr1_saved[NR_CPUS];	/* Linux's TTBR1 (base and CnP) on a CPU while a slot's root is there */
static atomic_long_t fki_root_syncs;	/* entries Linux added after a root was made, copied in when first used */

static inline phys_addr_t fki_desc_pa(u64 e)
{
	return e & PTE_ADDR_LOW & PAGE_MASK;
}

/* Bits of the address a level's index is: L0 (pgd) 39 / 47, L1 36 / 30, ... (4 levels) */
static inline unsigned int fki_lvl_shift(unsigned int level)
{
	return PAGE_SHIFT + (3 - level) * (PAGE_SHIFT - 3);
}

static inline unsigned int fki_lvl_entries(unsigned int level)
{
	return level ? PTRS_PER_PTE : PTRS_PER_PGD;
}

/*
 * dst: src's entries, but nothing in [lo, hi): an entry all inside it is empty, one across an end gets a table of the
 * root's own (from the pool) made the same way one level down. Under init_mm's page_table_lock.
 */
static int fki_root_clone(struct fki_root *rt, u64 **pool, unsigned int level, const u64 *src, u64 *dst,
			  unsigned long base)
{
	unsigned int shift = fki_lvl_shift(level), i;

	for (i = 0; i < fki_lvl_entries(level); i++) {
		unsigned long a = base + ((unsigned long)i << shift), z = a + (1UL << shift) - 1;
		u64 e = READ_ONCE(src[i]);
		u64 *t;
		int err;

		if (z < rt->lo || a >= rt->hi) {
			dst[i] = e;	/* Linux's: the same tables below */
			continue;
		}
		if (a >= rt->lo && z < rt->hi) {
			dst[i] = 0;	/* the foreign kernel's */
			continue;
		}
		if (!e) {
			dst[i] = 0;
			continue;
		}
		if (level == 3 || (e & 3) != 3 || rt->ntables == FKI_ROOT_TABLES || !*pool) {
			pr_err("fki: a mapping of Linux's (L%u entry %u, %#llx) crosses an end of the foreign range [%#lx, %#lx)\n",
			       level, i, (unsigned long long)e, rt->lo, rt->hi);
			return -EINVAL;
		}
		t = *pool;
		*pool = NULL;
		rt->tables[rt->ntables++] = t;
		err = fki_root_clone(rt, pool + 1, level + 1, phys_to_virt(fki_desc_pa(e)), t, a);
		if (err)
			return err;
		dst[i] = (e & ~(PTE_ADDR_LOW & PAGE_MASK)) | __pa(t);
	}
	return 0;
}

/*
 * A kernel fault on a slot's CPU at an address outside its foreign range: if Linux has mapped it since the root was made
 * (an entry at one of the root's own levels, which do not share Linux's), the entry goes in and the access is retried.
 * Never one in [lo, hi): another slot's (slot 0's window is in Linux's own tables) stays out.
 */
static bool fki_root_sync(unsigned long far)
{
	int slot = fki_slot_of_cpu(smp_processor_id());
	struct fki_root *rt;
	const u64 *src;
	u64 *dst;
	unsigned int level;

	if (slot <= 0 || !p_init_mm)
		return false;
	rt = READ_ONCE(fki_roots[slot]);
	if (!rt || (far >= rt->lo && far < rt->hi) || far < (unsigned long)-(1L << VA_BITS))
		return false;
	src = (const u64 *)p_init_mm->pgd;
	dst = rt->l0;
	for (level = 0; level < 4; level++) {
		unsigned int i = (far >> fki_lvl_shift(level)) & (fki_lvl_entries(level) - 1);
		u64 se = READ_ONCE(src[i]), de = READ_ONCE(dst[i]);

		if (de == se)
			return false;	/* the same from here down: the fault is one Linux takes on its own tables too */
		if (!de && (se & 1)) {
			cmpxchg64(&dst[i], 0, se);
			dsb(ishst);
			isb();
			atomic_long_inc(&fki_root_syncs);
			return true;
		}
		if ((de & 3) != 3 || (se & 3) != 3)
			return false;
		src = phys_to_virt(fki_desc_pa(se));
		dst = phys_to_virt(fki_desc_pa(de));
	}
	return false;
}
NOKPROBE_SYMBOL(fki_root_sync);

/* On a CPU: TTBR1 to a root (p: its base address, no CnP: its tables are this CPU's slot's alone), or (NULL) back */
static void fki_ttbr1_load(void *p)
{
	u64 ttbr1 = read_sysreg(ttbr1_el1), asid = ttbr1 & TTBR_ASID_MASK;
	int cpu = smp_processor_id();

	if (p) {
		fki_ttbr1_saved[cpu] = ttbr1 & ~TTBR_ASID_MASK;
		write_sysreg((u64)(uintptr_t)p | asid, ttbr1_el1);
	} else {
		write_sysreg(fki_ttbr1_saved[cpu] | asid, ttbr1_el1);
	}
	isb();
	local_flush_tlb_all();
}

static void fki_root_free(struct fki_root *rt)
{
	unsigned int i;

	for (i = 0; i < rt->ntables; i++)
		free_page((unsigned long)rt->tables[i]);
	kfree(rt);
}

int fki_arch_slot_attach(unsigned int slot, const int *cpus, unsigned int n, unsigned long lo, unsigned long hi)
{
#if CONFIG_PGTABLE_LEVELS != 4 || VA_BITS != 48
	pr_err("fki: guest slots need 4-level kernel page tables and 48-bit addresses\n");
	return -EOPNOTSUPP;
#else
	u64 *pool[FKI_ROOT_TABLES + 1] = { NULL };
	struct fki_root *rt;
	unsigned int i;
	int err;

	if (arm64_kernel_unmapped_at_el0()) {
		pr_err("fki: Linux unmaps its kernel at EL0 here (KPTI), and its way back reloads its own TTBR1: no guest slots\n");
		return -EOPNOTSUPP;
	}
	if (lo < (unsigned long)-(1L << VA_BITS))
		return -EINVAL;
	if (fki_resolve())
		return -ENOENT;
	rt = kzalloc(sizeof(*rt), GFP_KERNEL);
	if (!rt)
		return -ENOMEM;
	rt->lo = lo;
	rt->hi = hi;
	for (i = 0; i < FKI_ROOT_TABLES; i++) {
		pool[i] = (u64 *)get_zeroed_page(GFP_KERNEL);
		if (!pool[i]) {
			err = -ENOMEM;
			goto fail;
		}
	}
	rt->l0 = pool[0];
	rt->tables[rt->ntables++] = pool[0];
	pool[0] = NULL;
	spin_lock(&p_init_mm->page_table_lock);
	err = fki_root_clone(rt, pool + 1, 0, (const u64 *)p_init_mm->pgd, rt->l0, (unsigned long)-(1L << VA_BITS));
	spin_unlock(&p_init_mm->page_table_lock);
	if (err)
		goto fail;
	err = fki_probes_get();	/* the fault path keeps the root in step */
	if (err)
		goto fail;
	WRITE_ONCE(fki_roots[slot], rt);
	for (i = 0; i < n; i++)
		smp_call_function_single(cpus[i], fki_ttbr1_load, (void *)(uintptr_t)phys_to_ttbr(__pa(rt->l0)), 1);
	for (i = 1; i < FKI_ROOT_TABLES; i++)
		if (pool[i])
			free_page((unsigned long)pool[i]);
	pr_info("fki: slot %u: kernel page tables of its own (%u tables), [%#lx, %#lx) its own\n", slot, rt->ntables, lo, hi);
	return 0;
fail:
	for (i = 0; i < FKI_ROOT_TABLES; i++)
		if (pool[i])
			free_page((unsigned long)pool[i]);
	fki_root_free(rt);
	return err;
#endif
}

void fki_arch_slot_detach(unsigned int slot, const int *cpus, unsigned int n)
{
	struct fki_root *rt = fki_roots[slot];
	unsigned int i;

	if (!rt)
		return;
	for (i = 0; i < n; i++)
		smp_call_function_single(cpus[i], fki_ttbr1_load, NULL, 1);
	WRITE_ONCE(fki_roots[slot], NULL);
	fki_probes_put();
	synchronize_rcu();	/* no fault probe is in the root any more */
	pr_info("fki: slot %u: back on Linux's kernel page tables (entries copied in since: %ld, all slots)\n", slot,
		atomic_long_read(&fki_root_syncs));
	fki_root_free(rt);
}

/* ---- the top foreign window ---- */

/* The kernel half's L1 (pud) table for va in a slot's tables: Linux's own (slot 0), or the slot's root */
static int fki_l1_table(unsigned int slot, unsigned long va, unsigned long long **l1_va, fki_u64 *l1_pa)
{
	u64 e;

	if (slot == 0)
		return fki_window_l1(va, l1_va, l1_pa);
	if (slot >= fki_slots || !fki_roots[slot])
		return -ENOENT;
	e = READ_ONCE(fki_roots[slot]->l0[pgd_index(va)]);
	if ((e & 3) != 3)
		return -ENOENT;
	*l1_pa = fki_desc_pa(e);
	*l1_va = (unsigned long long *)phys_to_virt(*l1_pa);
	return 0;
}

int fki_window_l1_s(unsigned int slot, unsigned long va, unsigned long long **l1_va, fki_u64 *l1_pa)
{
	return fki_l1_table(slot, va, l1_va, l1_pa);
}
EXPORT_SYMBOL(fki_window_l1_s);

/*
 * The shared L1 entry (16 KB granule), per slot: which entries of the L2 table fki_window_l2_set installed (the foreign
 * kernel's bootstrap blocks), for one L2 table at a time, and the entry while the foreign kernel's own L2 table has it.
 * All of it under init_mm's page_table_lock, the lock Linux's own kernel mappings (fixmap, vmalloc, ioremap) take to
 * change a table. A slot's own L2 table there (its root's) has Linux's entries outside [lo, hi) and nothing inside.
 */
struct fki_wstate {
	DECLARE_BITMAP(owned, PTRS_PER_PMD);
	phys_addr_t owned_table;	/* the L2 table those bits are of */
	unsigned long adopted_va;	/* nonzero: the shared L1 entry for it points at the foreign kernel's L2 */
	u64 adopted_old, adopted_new;
	unsigned int adopted_lo, adopted_hi;
};
static struct fki_wstate fki_ws[FKI_SLOTS];

static int fki_l1_entry(unsigned int slot, unsigned long va, u64 **e)
{
	unsigned long long *l1;
	fki_u64 l1pa;
	int err = fki_l1_table(slot, va, &l1, &l1pa);

	if (err)
		return err;
	*e = (u64 *)&l1[pud_index(va)];
	return 0;
}

int fki_window_l2_s(unsigned int slot, unsigned long va, unsigned long long **l2_va, fki_u64 *l2_pa)
{
	u64 *l1e;
	u64 e;
	int err = fki_l1_entry(slot, va, &l1e);

	if (err)
		return err;
	e = READ_ONCE(*l1e);
	if ((e & 3) != 3)	/* empty, or a block: not a table */
		return -ENOENT;
	*l2_pa = fki_desc_pa(e);
	if (!pfn_valid(PHYS_PFN(*l2_pa)) || fki_ws[slot].adopted_va)	/* the foreign kernel's own (adopted) */
		return -EBUSY;
	*l2_va = (unsigned long long *)phys_to_virt(*l2_pa);
	return 0;
}
EXPORT_SYMBOL(fki_window_l2_s);

int fki_window_l2(unsigned long va, unsigned long long **l2_va, fki_u64 *l2_pa)
{
	return fki_window_l2_s(0, va, l2_va, l2_pa);
}
EXPORT_SYMBOL(fki_window_l2);

int fki_window_l2_set_s(unsigned int slot, unsigned long va, fki_u64 desc)
{
	struct fki_wstate *ws = &fki_ws[slot < FKI_SLOTS ? slot : 0];
	unsigned long long *l2;
	fki_u64 l2pa;
	unsigned i = pmd_index(va);
	int err = fki_resolve();

	if (err)
		return err;
	if (slot >= fki_slots)
		return -EINVAL;
	spin_lock(&p_init_mm->page_table_lock);
	err = fki_window_l2_s(slot, va, &l2, &l2pa);
	if (err)
		goto out;
	if (!bitmap_empty(ws->owned, PTRS_PER_PMD) && ws->owned_table != l2pa) {
		err = -EBUSY;	/* bootstrap entries in another L2 table still installed */
		goto out;
	}
	if (desc) {
		if (READ_ONCE(l2[i])) {
			err = -EBUSY;	/* Linux's (or already ours) */
			goto out;
		}
		WRITE_ONCE(l2[i], desc);
		__set_bit(i, ws->owned);
		ws->owned_table = l2pa;
	} else {
		if (!test_bit(i, ws->owned)) {
			err = READ_ONCE(l2[i]) ? -EPERM : 0;	/* never clear an entry of Linux's */
			goto out;
		}
		WRITE_ONCE(l2[i], 0);
		__clear_bit(i, ws->owned);
	}
	fki_tlb_flush_all();
out:
	spin_unlock(&p_init_mm->page_table_lock);
	return err;
}
EXPORT_SYMBOL(fki_window_l2_set_s);

int fki_window_l2_set(unsigned long va, fki_u64 desc)
{
	return fki_window_l2_set_s(0, va, desc);
}
EXPORT_SYMBOL(fki_window_l2_set);

int fki_window_l2_adopt_s(unsigned int slot, unsigned long va, unsigned long long *new_l2_va, fki_u64 new_desc, unsigned lo,
			  unsigned hi, fki_u64 *old_desc)
{
	struct fki_wstate *ws = &fki_ws[slot < FKI_SLOTS ? slot : 0];
	unsigned long long *l2;
	fki_u64 l2pa;
	u64 *l1e;
	u64 old;
	unsigned i;
	int err;

	if (slot >= fki_slots || lo >= hi || hi > PTRS_PER_PMD || !new_l2_va || (new_desc & 3) != 3)
		return -EINVAL;
	if (fki_resolve())
		return -ENOENT;
	spin_lock(&p_init_mm->page_table_lock);
	err = fki_l1_entry(slot, va, &l1e);
	if (err)
		goto out;
	old = READ_ONCE(*l1e);
	err = fki_window_l2_s(slot, va, &l2, &l2pa);
	if (err)
		goto out;
	if (!bitmap_empty(ws->owned, PTRS_PER_PMD) && ws->owned_table != l2pa) {
		err = -EBUSY;
		goto out;
	}
	/* the foreign kernel's range: Linux has nothing there but the bootstrap blocks */
	for (i = lo; i < hi; i++) {
		if (READ_ONCE(l2[i]) && !test_bit(i, ws->owned)) {
			pr_err("fki: L2 entry %u of the shared L1 entry for %#lx is Linux's (%#llx): not adopting\n", i, va,
			       (unsigned long long)READ_ONCE(l2[i]));
			err = -EBUSY;
			goto out;
		}
	}
	/* Linux's entries outside it go into the new table, which has nothing else there */
	for (i = 0; i < PTRS_PER_PMD; i++) {
		u64 e = READ_ONCE(l2[i]);

		if ((i >= lo && i < hi) || !e)
			continue;
		if (new_l2_va[i] && new_l2_va[i] != e) {
			pr_err("fki: the foreign L2 table has entry %u (%#llx) where Linux has %#llx: not adopting\n", i,
			       new_l2_va[i], (unsigned long long)e);
			err = -EBUSY;
			goto out;
		}
	}
	for (i = 0; i < PTRS_PER_PMD; i++) {
		u64 e = READ_ONCE(l2[i]);

		if ((i >= lo && i < hi) || !e)
			continue;
		WRITE_ONCE(new_l2_va[i], e);
		pr_info("fki: shared L1 entry for %#lx: Linux's L2 entry %u (%#llx) kept in the foreign table\n", va, i,
			(unsigned long long)e);
	}
	dsb(ishst);
	/* one store: every walk sees Linux's table (bootstrap blocks) or the new one (the foreign kernel's own tables) */
	WRITE_ONCE(*l1e, new_desc);
	fki_tlb_flush_all();
	for (i = lo; i < hi; i++) {
		if (test_bit(i, ws->owned)) {
			WRITE_ONCE(l2[i], 0);
			__clear_bit(i, ws->owned);
		}
	}
	fki_tlb_flush_all();
	ws->adopted_va = va;
	ws->adopted_old = old;
	ws->adopted_new = new_desc;
	ws->adopted_lo = lo;
	ws->adopted_hi = hi;
	*old_desc = old;
out:
	spin_unlock(&p_init_mm->page_table_lock);
	return err;
}
EXPORT_SYMBOL(fki_window_l2_adopt_s);

int fki_window_l2_adopt(unsigned long va, unsigned long long *new_l2_va, fki_u64 new_desc, unsigned lo, unsigned hi,
			fki_u64 *old_desc)
{
	return fki_window_l2_adopt_s(0, va, new_l2_va, new_desc, lo, hi, old_desc);
}
EXPORT_SYMBOL(fki_window_l2_adopt);

static void fki_window_l2_restore_locked(unsigned int slot, unsigned long va, unsigned long long *cur_l2_va,
					 fki_u64 old_desc, unsigned lo, unsigned hi)
{
	struct fki_wstate *ws = &fki_ws[slot];
	phys_addr_t l2pa = fki_desc_pa(old_desc);
	unsigned long long *l2;
	u64 *l1e;
	unsigned i;

	if (fki_l1_entry(slot, va, &l1e) || (old_desc & 3) != 3 || !pfn_valid(PHYS_PFN(l2pa)) || hi > PTRS_PER_PMD) {
		pr_err("fki: cannot restore the shared L1 entry for %#lx (old %#llx)\n", va, (unsigned long long)old_desc);
		return;
	}
	if (READ_ONCE(*l1e) != ws->adopted_new)
		pr_warn("fki: shared L1 entry for %#lx is %#llx, not the foreign table's %#llx: restoring Linux's anyway\n", va,
			(unsigned long long)READ_ONCE(*l1e), (unsigned long long)ws->adopted_new);
	l2 = (unsigned long long *)phys_to_virt(l2pa);
	for (i = 0; i < PTRS_PER_PMD; i++) {
		if (i >= lo && i < hi)
			WRITE_ONCE(l2[i], 0);
		else if (cur_l2_va && READ_ONCE(cur_l2_va[i]) != READ_ONCE(l2[i]))
			WRITE_ONCE(l2[i], READ_ONCE(cur_l2_va[i]));	/* what Linux changed there meanwhile */
	}
	dsb(ishst);
	WRITE_ONCE(*l1e, old_desc);
	fki_tlb_flush_all();
	ws->adopted_va = 0;
	pr_info("fki: shared L1 entry for %#lx back to Linux's L2 table (%#llx)\n", va, (unsigned long long)old_desc);
}

void fki_window_l2_restore_s(unsigned int slot, unsigned long va, unsigned long long *cur_l2_va, fki_u64 old_desc, unsigned lo,
			     unsigned hi)
{
	if (slot >= fki_slots || fki_resolve()) {
		pr_err("fki: cannot restore the shared L1 entry for %#lx\n", va);
		return;
	}
	spin_lock(&p_init_mm->page_table_lock);
	if (fki_ws[slot].adopted_va != va)
		pr_warn("fki: restoring the shared L1 entry for %#lx, which fki did not hand over\n", va);
	fki_window_l2_restore_locked(slot, va, cur_l2_va, old_desc, lo, hi);
	spin_unlock(&p_init_mm->page_table_lock);
}
EXPORT_SYMBOL(fki_window_l2_restore_s);

void fki_window_l2_restore(unsigned long va, unsigned long long *cur_l2_va, fki_u64 old_desc, unsigned lo, unsigned hi)
{
	fki_window_l2_restore_s(0, va, cur_l2_va, old_desc, lo, hi);
}
EXPORT_SYMBOL(fki_window_l2_restore);

/* ---- Linux-compliant alternate stack & DAIF preservation ---- */

static void *fki_alt_stack[NR_CPUS];
#define FKI_ALT_STACK_ORDER get_order(2 * THREAD_SIZE)

asm(
"	.pushsection .text\n"
"	.type	fki_run_on_stack, %function\n"
"fki_run_on_stack:\n"
"	hint	#34\n"
"	stp	x29, x30, [sp, #-16]!\n"
"	mov	x29, sp\n"
"	mov	x9, sp\n"
"	mov	sp, x2\n"
"	stp	x9, xzr, [sp, #-16]!\n"
"	mov	x9, x0\n"
"	mov	x0, x1\n"
"	blr	x9\n"
"	ldp	x9, xzr, [sp], #16\n"
"	mov	sp, x9\n"
"	ldp	x29, x30, [sp], #16\n"
"	ret\n"
"	.size	fki_run_on_stack, . - fki_run_on_stack\n"
"	.popsection\n");
void fki_run_on_stack(void (*fn)(void *), void *arg, void *top);

void fki_arch_linux_runs(void (*fn)(void *), void *arg)
{
	unsigned long daif = read_sysreg(daif);
	unsigned long sp = current_stack_pointer;
	int cpu = smp_processor_id();

	if (on_task_stack(current, sp, 1))
		fn(arg);
	else
		fki_run_on_stack(fn, arg, (char *)fki_alt_stack[cpu] + THREAD_SIZE);
	write_sysreg(daif, daif);
}

bool fki_arch_linear(const void *va, unsigned long len)
{
	unsigned long a = (unsigned long)va, z = a + len - 1;

	return z >= a && __is_lm_address(a) && __is_lm_address(z);
}

static void fki_read_mpidr(void *p) { *(u64 *)p = read_cpuid_mpidr(); }

int fki_cpu_mpidr_s(unsigned int slot, int cpu, fki_u64 *mpidr)
{
	u64 v = 0;
	int err;

	cpu = fki_cpu_map_s(slot, cpu);

	if (cpu < 0 || cpu >= nr_cpu_ids || !cpu_online(cpu))
		return -EINVAL;
	err = smp_call_function_single(cpu, fki_read_mpidr, &v, 1);
	*mpidr = v;
	return err;
}
EXPORT_SYMBOL(fki_cpu_mpidr_s);

int fki_cpu_mpidr(int cpu, fki_u64 *mpidr)
{
	return fki_cpu_mpidr_s(0, cpu, mpidr);
}
EXPORT_SYMBOL(fki_cpu_mpidr);

/* ---- FKI v1 EL0-host primitives (unsupported on native EL1 arm64) ---- */

int fki_kmem_alloc(unsigned long size, unsigned long high_va, fki_u64 pa_base, struct fki_region *r) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_kmem_alloc);
int fki_kmem_alias(struct fki_region *r, unsigned long va, unsigned long size) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_kmem_alias);
void fki_kmem_free(struct fki_region *r) {}
EXPORT_SYMBOL(fki_kmem_free);
int fki_high_map(unsigned long va, fki_u64 xpa, unsigned long size, int prot) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_high_map);
void fki_high_unmap(unsigned long va, unsigned long size) {}
EXPORT_SYMBOL(fki_high_unmap);
void fki_high_flush(void) {}
EXPORT_SYMBOL(fki_high_flush);
int fki_high_txn_begin(unsigned long va, unsigned long size, void **handle_out)
{
	if (handle_out)
		*handle_out = NULL;
	return -EOPNOTSUPP;
}
EXPORT_SYMBOL(fki_high_txn_begin);
void fki_high_txn_restore(void *txn) {}
EXPORT_SYMBOL(fki_high_txn_restore);
void fki_high_txn_end(void *txn) {}
EXPORT_SYMBOL(fki_high_txn_end);
int fki_high_read_u64x2(unsigned long va, fki_u64 *out0, fki_u64 *out1)
{
	fki_u64 pair[2];

	if (!out0 || !out1 || (va & 7UL) || va < 0xffffff8000000000UL || va > 0xfffffffc00000000UL - sizeof(pair))
		return -EFAULT;
	if (copy_from_kernel_nofault(pair, (const void *)va, sizeof(pair)) != 0)
		return -EFAULT;
	*out0 = pair[0];
	*out1 = pair[1];
	return 0;
}
EXPORT_SYMBOL(fki_high_read_u64x2);
void fki_icache_flush(unsigned long va, unsigned long size)
{
	(void)va;
	(void)size;
	asm volatile("dsb ish; ic ialluis; dsb ish; isb" ::: "memory");
}
EXPORT_SYMBOL(fki_icache_flush);

void *fki_as_create(void) { return NULL; }
EXPORT_SYMBOL(fki_as_create);
void fki_as_destroy(void *as) {}
EXPORT_SYMBOL(fki_as_destroy);
int fki_as_map(void *as, unsigned long va, fki_u64 xpa, unsigned long size, int prot) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_as_map);
void fki_as_unmap(void *as, unsigned long va, unsigned long size) {}
EXPORT_SYMBOL(fki_as_unmap);
void fki_as_flush(void *as) {}
EXPORT_SYMBOL(fki_as_flush);

void *fki_utcb_create(void *as) { return NULL; }
EXPORT_SYMBOL(fki_utcb_create);
void fki_utcb_destroy(void *utcb) {}
EXPORT_SYMBOL(fki_utcb_destroy);
int fki_utcb_set_as(void *utcb, void *as) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_utcb_set_as);
int fki_utcb_set_pac(void *utcb, const struct fki_pac_keys *keys) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_utcb_set_pac);
int fki_utcb_run(void *utcb, struct fki_utcb_regs *regs, struct fki_utcb_stop *stop) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_utcb_run);
int fki_utcb_resume(void *utcb, struct fki_utcb_regs *regs, struct fki_utcb_stop *stop) { return -ENOSYS; }
EXPORT_SYMBOL(fki_utcb_resume);
int fki_utcb_sync_regs(void *utcb, struct fki_utcb_regs *regs) { return -ENOSYS; }
EXPORT_SYMBOL(fki_utcb_sync_regs);
int fki_utcb_fpu_read(void *utcb, void *buf, unsigned long len) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_utcb_fpu_read);
int fki_utcb_fpu_write(void *utcb, const void *buf, unsigned long len) { return -EOPNOTSUPP; }
EXPORT_SYMBOL(fki_utcb_fpu_write);

/* ---- arch init / exit ---- */

static void fki_free_alt_stacks(void)
{
	int cpu;

	for_each_possible_cpu(cpu) {
		if (fki_alt_stack[cpu])
			free_pages((unsigned long)fki_alt_stack[cpu], FKI_ALT_STACK_ORDER);
		fki_alt_stack[cpu] = NULL;
	}
}

int fki_arch_init(void)
{
	int cpu;

	/*
	 * Two hosts are refused here, before a foreign kernel can be started on them (docs/hosted-service.md, 2.1):
	 * - Linux at EL2, a bare-metal kernel with VHE. The foreign kernel is entered at Linux's own exception level and is
	 *   built for EL1. kvm-arm.mode=nvhe on the command line keeps Linux at EL1; a guest is always there.
	 * - no pointer authentication. fki_enter() switches the keys whatever fki_caps() said: without FEAT_PAuth (or with
	 *   it hidden from this kernel) those registers are an undefined instruction, taken in the kernel with interrupts
	 *   off on the first entry.
	 */
	if (is_kernel_in_hyp_mode()) {
		pr_err("fki: Linux runs at EL2 (VHE) here and a foreign kernel needs it at EL1: boot with kvm-arm.mode=nvhe, or use a guest\n");
		return -ENODEV;
	}
	if (!system_supports_address_auth()) {
		pr_err("fki: no pointer authentication (FEAT_PAuth) on this CPU, or this kernel does not use it: the foreign kernel's entry switches its keys\n");
		return -ENODEV;
	}
	if (carve_mb) {	/* a carve-out the map would refuse is refused at the load, before fki_reserve() calls it usable */
		int err;

		if (carve_mb > ULONG_MAX >> 20) {	/* carve_mb << 20 would wrap: a length that is not the one asked for */
			pr_err("fki: carve-out carve_mb=%lu MiB is more than an address can hold (%lu MiB at most)\n", carve_mb, ULONG_MAX >> 20);
			return -EINVAL;
		}
		fki_resolve();	/* (a symbol it does not find: that part of the check is skipped, as at the map) */
		err = fki_carve_check(carve_base, carve_mb << 20);
		if (err)
			return err;
	}
	for_each_possible_cpu(cpu) {
		struct page *pg = alloc_pages(GFP_KERNEL, FKI_ALT_STACK_ORDER);

		if (!pg) {
			fki_free_alt_stacks();
			return -ENOMEM;
		}
		fki_alt_stack[cpu] = page_address(pg);
	}
	fki_reserve();
	return 0;
}

void fki_arch_exit(void)
{
	struct fki_wstate *ws = &fki_ws[0];	/* (the other slots' are in their roots, gone with their detach) */

	if (ws->adopted_va) {	/* a foreign module that left without handing the shared L1 entry back */
		spin_lock(&p_init_mm->page_table_lock);
		if (ws->adopted_va)
			fki_window_l2_restore_locked(0, ws->adopted_va, NULL, ws->adopted_old, ws->adopted_lo, ws->adopted_hi);
		spin_unlock(&p_init_mm->page_table_lock);
	}
	if (resv_pg && !resv_used)
		p_cma_release(*p_cma_area, resv_pg, resv_cnt);
	if (carve_va) {
		unsigned int n = 0;

		while (fki_carve_held()) {	/* a driver's pin outlives the file that gave it the page */
			if (n++ % 100 == 0)
				pr_warn("fki: the host still holds pages of the carve-out; waiting for them\n");
			msleep(100);
		}
		memunmap_pages(&carve_pgmap);
	}
	fki_free_alt_stacks();
}
