/* SPDX-License-Identifier: GPL-2.0-only */
// Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
/* Shared between fki's own files (not part of the interface in fki.h). */
#ifndef FKI_INTERNAL_H
#define FKI_INTERNAL_H

/* Run fn(arg) where Linux may run it (a Linux-compliant stack), keeping the caller's exception mask. */
void fki_linux_runs_ext(void (*fn)(void *), void *arg);

/* Architecture backend hooks (fki_arm64.c). */
int fki_arch_init(void);
void fki_arch_exit(void);
void fki_arch_linux_runs(void (*fn)(void *), void *arg);
void fki_fpsimd_forget(void);
/* [va, va + len) is all in Linux's linear map (len > 0) */
bool fki_arch_linear(const void *va, unsigned long len);

/* The page of the foreign kernel's contiguous memory at pa, with a reference; NULL for any other address. */
struct page *fki_foreign_page(unsigned long pa);
int fki_foreign_held(unsigned long pa);

int fki_cpu_map(int cpu);
/* Guest slots (fki.h, FKI 7): how many (slots=), a slot's CPU i, the slot that claimed a CPU (-1: none) */
extern unsigned int fki_slots;
int fki_cpu_map_s(unsigned int slot, int cpu);
int fki_slot_of_cpu(int cpu);
/* A slot's own kernel page tables on its CPUs, [lo, hi) its own (slot 0: Linux's, nothing to do) */
int fki_arch_slot_attach(unsigned int slot, const int *cpus, unsigned int n, unsigned long lo, unsigned long hi);
void fki_arch_slot_detach(unsigned int slot, const int *cpus, unsigned int n);
int fki_hostcall_init(void);
void fki_hostcall_exit(void);
int fki_chan_init(void);
void fki_chan_exit(void);
/* Raise a slot's host events (fki.h: FKI_EVENT_*), from any Linux context. */
void fki_event_raise_s(unsigned int slot, unsigned int events);
#endif
