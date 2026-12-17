// SPDX-License-Identifier: GPL-2.0-only
// reuse-loop N_MiB K sleep_ms: K times mmap N MiB anonymous, write one non-zero byte every 4096 bytes, munmap, sleep.
// No malloc, no madvise: the pages' lifetime is the measurement, so nothing between mmap and munmap may keep or drop
// them. Prints host_statistics64 free and zero_fill counts (pages of vm_page_size) before and after.
#include <mach/mach.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <unistd.h>
static void st(const char *t) {
  vm_statistics64_data_t v; mach_msg_type_number_t n = HOST_VM_INFO64_COUNT;
  if (host_statistics64(mach_host_self(), HOST_VM_INFO64, (host_info64_t)&v, &n) != KERN_SUCCESS) { printf("%s stat failed\n", t); return; }
  printf("%s page_size=%lu free=%u zero_fill=%llu cow=%llu\n", t, (unsigned long)vm_page_size, v.free_count,
         (unsigned long long)v.zero_fill_count, (unsigned long long)v.cow_faults);
}
int main(int c, char **a) {
  size_t n = (size_t)(c > 1 ? atol(a[1]) : 256) << 20; int k = c > 2 ? atoi(a[2]) : 16; int ms = c > 3 ? atoi(a[3]) : 1000;
  st("before");
  for (int i = 0; i < k; i++) {
    volatile char *p = mmap(NULL, n, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, -1, 0);
    if (p == MAP_FAILED) { perror("mmap"); return 1; }
    for (size_t o = 0; o < n; o += 4096) p[o] = (char)(1 + (i & 0x7f));
    if (munmap((void *)p, n)) { perror("munmap"); return 1; }
    usleep((useconds_t)ms * 1000);
  }
  st("after");
  return 0;
}
