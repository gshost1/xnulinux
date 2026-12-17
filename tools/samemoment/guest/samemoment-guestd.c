// SPDX-License-Identifier: GPL-2.0-only
/*
 * samemoment-guestd: the guest helper of the "same moment" test.
 *
 * The daemon holds state only a true restore preserves: a locked secret, a writer/reader pipe
 * conversation, monotonic ticks and timers, and a memory arena. Its command line and reply fields
 * are specified with the driver in tools/samemoment/.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

enum { EV_FD, EV_TICK, EV_TIMER };
struct ev { int kind; int id; uint64_t count; };

static int ev_order(struct ev *ev, int n)
{
	for (int i = 1; i < n; i++) {
		struct ev v = ev[i];
		int pri = v.kind == EV_FD ? 1 : 0;
		int j = i - 1;

		while (j >= 0 && (ev[j].kind == EV_FD ? 1 : 0) > pri) {
			ev[j + 1] = ev[j];
			j--;
		}
		ev[j + 1] = v;
	}
	return n;
}

#ifdef __APPLE__
#include <libproc.h>
#include <mach/mach_time.h>
#include <sys/event.h>
#include <sys/proc_info.h>
#include <sys/sysctl.h>

static uint32_t mach_numer, mach_denom;

static int clock_init(char *err, size_t n)
{
	struct mach_timebase_info info;

	/* UNVERIFIED_ON_MAC: mach_timebase_info failure and a zero denominator are startup errors. */
	if (mach_timebase_info(&info) != 0 || info.denom == 0) {
		snprintf(err, n, "mach_timebase_info failed");
		return -1;
	}
	mach_numer = info.numer;
	mach_denom = info.denom;
	return 0;
}

static uint64_t mach_ns(uint64_t t)
{
	return t / mach_denom * mach_numer + t % mach_denom * mach_numer / mach_denom;
}

static uint64_t mono_ns(void)
{
	return mach_ns(mach_absolute_time());
}

static uint64_t cont_ns(void)
{
	/* UNVERIFIED_ON_MAC: mach_continuous_time behaviour across sleep. */
	return mach_ns(mach_continuous_time());
}


static int proc_start_us(pid_t pid, uint64_t *us, char *err, size_t n)
{
	struct proc_bsdinfo bi;

	/* UNVERIFIED_ON_MAC: proc_pidinfo zombie behaviour and the int/size_t comparison under -Wextra. */
	if (proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &bi, sizeof(bi)) != sizeof(bi)) {
		snprintf(err, n, "proc_pidinfo(%d): %s", pid, strerror(errno));
		return -1;
	}
	*us = (uint64_t)bi.pbi_start_tvsec * 1000000 + bi.pbi_start_tvusec;
	return 0;
}

static int boottime_us(uint64_t *us, char *err, size_t n)
{
	struct timeval tv;
	size_t len = sizeof(tv);

	/* UNVERIFIED_ON_MAC: sysctlbyname(kern.boottime) behaviour. */
	if (sysctlbyname("kern.boottime", &tv, &len, NULL, 0)) {
		snprintf(err, n, "sysctlbyname(kern.boottime): %s", strerror(errno));
		return -1;
	}
	*us = (uint64_t)tv.tv_sec * 1000000 + (uint64_t)tv.tv_usec;
	return 0;
}

static int boot_id(char *buf, size_t n, char *err, size_t en)
{
	size_t len = n;

	/* UNVERIFIED_ON_MAC: sysctlbyname(kern.bootsessionuuid) availability and formatting. */
	if (sysctlbyname("kern.bootsessionuuid", buf, &len, NULL, 0)) {
		snprintf(err, en, "sysctlbyname(kern.bootsessionuuid): %s", strerror(errno));
		return -1;
	}
	while (len && (buf[len - 1] == '\0' || buf[len - 1] == '\n' || buf[len - 1] == '\r' ||
	    buf[len - 1] == ' ' || buf[len - 1] == '\t'))
		buf[--len] = 0;
	if (len > 255) {
		snprintf(err, en, "boot id is longer than 255 bytes");
		return -1;
	}
	return 0;
}

static int rand_bytes(void *p, size_t n, char *err, size_t en)
{
	/* UNVERIFIED_ON_MAC: arc4random_buf availability and behaviour. */
	arc4random_buf(p, n);
	(void)err;
	(void)en;
	return 0;
}

static int kq = -1;

static int loop_init(void)
{
	kq = kqueue();
	return kq < 0 ? -1 : 0;
}

static int loop_watch(int fd)
{
	struct kevent kev;

	EV_SET(&kev, fd, EVFILT_READ, EV_ADD, 0, 0, (void *)(intptr_t)EV_FD);
	return kevent(kq, &kev, 1, NULL, 0, NULL);
}

static int loop_unwatch(int fd)
{
	struct kevent kev;

	EV_SET(&kev, fd, EVFILT_READ, EV_DELETE, 0, 0, NULL);
	return kevent(kq, &kev, 1, NULL, 0, NULL);
}

static int loop_tick(uint64_t period_ns)
{
	struct kevent kev;

	/* UNVERIFIED_ON_MAC: NOTE_NSECONDS|NOTE_CRITICAL EVFILT_TIMER coalescing of a 1 ms timer. */
	EV_SET(&kev, 0, EVFILT_TIMER, EV_ADD, NOTE_NSECONDS | NOTE_CRITICAL, (intptr_t)period_ns,
	    (void *)(intptr_t)EV_TICK);
	return kevent(kq, &kev, 1, NULL, 0, NULL);
}

static int loop_timer(int id, uint64_t rel_ns, uint64_t due_ns)
{
	struct kevent kev;

	(void)due_ns;
	/* UNVERIFIED_ON_MAC: NOTE_NSECONDS|NOTE_CRITICAL EVFILT_TIMER coalescing of a 1 ms timer. */
	EV_SET(&kev, id, EVFILT_TIMER, EV_ADD | EV_ONESHOT, NOTE_NSECONDS | NOTE_CRITICAL,
	    (intptr_t)rel_ns, (void *)(intptr_t)EV_TIMER);
	return kevent(kq, &kev, 1, NULL, 0, NULL);
}

static int loop_wait(struct ev *out, int max, int block)
{
	struct kevent kev[32];
	struct timespec zero = { 0, 0 };
	int n;

	if (max > 32)
		max = 32;
	n = kevent(kq, NULL, 0, kev, max, block ? NULL : &zero);
	if (n < 0)
		return errno == EINTR ? 0 : -1;
	for (int i = 0; i < n; i++) {
		out[i].kind = (int)(intptr_t)kev[i].udata;
		out[i].id = (int)kev[i].ident;
		out[i].count = out[i].kind == EV_FD ? 0 : (uint64_t)kev[i].data;
	}
	return ev_order(out, n);
}
#else
#include <sys/epoll.h>
#include <sys/random.h>
#include <sys/timerfd.h>

static int clock_init(char *err, size_t n)
{
	(void)err;
	(void)n;
	return 0;
}

static int linux_btime(uint64_t *btime, char *err, size_t n)
{
	static uint64_t cached;
	char line[256];
	FILE *f;
	int fd;

	if (cached) {
		*btime = cached;
		return 0;
	}
	fd = open("/proc/stat", O_RDONLY);
	if (fd < 0) {
		snprintf(err, n, "open(/proc/stat): %s", strerror(errno));
		return -1;
	}
	f = fdopen(fd, "r");
	if (!f) {
		close(fd);
		snprintf(err, n, "fdopen(/proc/stat): %s", strerror(errno));
		return -1;
	}
	while (fgets(line, sizeof(line), f))
		if (!strncmp(line, "btime ", 6)) {
			cached = strtoull(line + 6, NULL, 10);
			*btime = cached;
			fclose(f);
			return 0;
		}
	fclose(f);
	snprintf(err, n, "read(/proc/stat): missing btime");
	return -1;
}


static uint64_t mono_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000000 + (uint64_t)ts.tv_nsec;
}

static uint64_t cont_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_BOOTTIME, &ts);
	return (uint64_t)ts.tv_sec * 1000000000 + (uint64_t)ts.tv_nsec;
}

static int proc_start_us(pid_t pid, uint64_t *us, char *err, size_t n)
{
	char path[64], buf[4096], *p, *end;
	uint64_t start, btime = 0;
	ssize_t len;
	int fd;

	snprintf(path, sizeof(path), "/proc/%d/stat", pid);
	fd = open(path, O_RDONLY);
	if (fd < 0) {
		snprintf(err, n, "open(%s): %s", path, strerror(errno));
		return -1;
	}
	len = read(fd, buf, sizeof(buf) - 1);
	close(fd);
	if (len <= 0) {
		snprintf(err, n, "read(%s): %s", path, len < 0 ? strerror(errno) : "empty file");
		return -1;
	}
	buf[len] = 0;
	p = strrchr(buf, ')');
	if (!p) {
		snprintf(err, n, "read(%s): no command end", path);
		return -1;
	}
	p++;
	while (*p == ' ')
		p++;
	for (int field = 1;; field++) {
		if (!*p) {
			snprintf(err, n, "read(%s): missing starttime", path);
			return -1;
		}
		if (field == 20) {
			start = strtoull(p, &end, 10);
			if (end == p) {
				snprintf(err, n, "read(%s): bad starttime", path);
				return -1;
			}
			break;
		}
		while (*p && *p != ' ')
			p++;
		while (*p == ' ')
			p++;
	}
	if (linux_btime(&btime, err, n))
		return -1;
	*us = btime * 1000000 + start * 1000000 / (uint64_t)sysconf(_SC_CLK_TCK);
	return 0;
}

static int boottime_us(uint64_t *us, char *err, size_t n)
{
	uint64_t btime;

	if (linux_btime(&btime, err, n))
		return -1;
	*us = btime * 1000000;
	return 0;
}

static int boot_id(char *buf, size_t n, char *err, size_t en)
{
	const char *path = getenv("SAMEMOMENT_BOOT_ID_FILE");
	char tmp[512];
	ssize_t len;
	int fd;

	if (!path)
		path = "/proc/sys/kernel/random/boot_id";
	fd = open(path, O_RDONLY);
	if (fd < 0) {
		snprintf(err, en, "open(%s): %s", path, strerror(errno));
		return -1;
	}
	len = read(fd, tmp, sizeof(tmp));
	close(fd);
	if (len < 0) {
		snprintf(err, en, "read(%s): %s", path, strerror(errno));
		return -1;
	}
	while (len && (tmp[len - 1] == '\n' || tmp[len - 1] == '\r' || tmp[len - 1] == ' ' || tmp[len - 1] == '\t'))
		len--;
	if (len > 255 || (size_t)len >= n) {
		snprintf(err, en, "boot id is longer than 255 bytes");
		return -1;
	}
	memcpy(buf, tmp, (size_t)len);
	buf[len] = 0;
	return 0;
}

static int rand_bytes(void *p, size_t n, char *err, size_t en)
{
	uint8_t *out = p;
	size_t done = 0;

	while (done < n) {
		ssize_t r = getrandom(out + done, n - done, 0);

		if (r < 0 && errno == EINTR)
			continue;
		if (r <= 0) {
			snprintf(err, en, "getrandom: %s", r < 0 ? strerror(errno) : "no bytes");
			return -1;
		}
		done += (size_t)r;
	}
	return 0;
}

static int epfd = -1, tick_fd = -1;
static struct { int id, fd; } timerfds[64];

static int loop_init(void)
{
	epfd = epoll_create1(EPOLL_CLOEXEC);
	return epfd < 0 ? -1 : 0;
}

static int loop_add(int fd, int kind, int id)
{
	struct epoll_event ee;

	memset(&ee, 0, sizeof(ee));
	ee.events = EPOLLIN;
	ee.data.u64 = (uint64_t)kind << 32 | (uint32_t)id;
	return epoll_ctl(epfd, EPOLL_CTL_ADD, fd, &ee);
}

static int loop_watch(int fd)
{
	return loop_add(fd, EV_FD, fd);
}

static int loop_unwatch(int fd)
{
	return epoll_ctl(epfd, EPOLL_CTL_DEL, fd, NULL);
}

static void timerfd_ns(struct itimerspec *its, uint64_t first_ns, uint64_t interval_ns)
{
	its->it_value.tv_sec = (time_t)(first_ns / 1000000000);
	its->it_value.tv_nsec = (long)(first_ns % 1000000000);
	its->it_interval.tv_sec = (time_t)(interval_ns / 1000000000);
	its->it_interval.tv_nsec = (long)(interval_ns % 1000000000);
}

static int loop_tick(uint64_t period_ns)
{
	struct itimerspec its;
	int fd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);

	if (fd < 0)
		return -1;
	timerfd_ns(&its, period_ns, period_ns);
	if (timerfd_settime(fd, 0, &its, NULL) || loop_add(fd, EV_TICK, 0)) {
		close(fd);
		return -1;
	}
	tick_fd = fd;
	return 0;
}

static int loop_timer(int id, uint64_t rel_ns, uint64_t due_ns)
{
	struct itimerspec its;
	int fd, slot = -1;

	(void)rel_ns;
	for (int i = 0; i < 64; i++)
		if (!timerfds[i].id) {
			slot = i;
			break;
		}
	if (slot < 0)
		return -1;
	fd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
	if (fd < 0)
		return -1;
	timerfd_ns(&its, due_ns, 0);
	if (timerfd_settime(fd, TFD_TIMER_ABSTIME, &its, NULL) || loop_add(fd, EV_TIMER, id)) {
		close(fd);
		return -1;
	}
	timerfds[slot].id = id;
	timerfds[slot].fd = fd;
	return 0;
}

static void timerfd_done(int id)
{
	for (int i = 0; i < 64; i++)
		if (timerfds[i].id == id) {
			loop_unwatch(timerfds[i].fd);
			close(timerfds[i].fd);
			timerfds[i].id = 0;
			timerfds[i].fd = 0;
			return;
		}
}

static int loop_wait(struct ev *out, int max, int block)
{
	struct epoll_event ee[32];
	int n, outn = 0;

	if (max > 32)
		max = 32;
	n = epoll_wait(epfd, ee, max, block ? -1 : 0);
	if (n < 0)
		return errno == EINTR ? 0 : -1;
	for (int i = 0; i < n; i++) {
		int kind = (int)(ee[i].data.u64 >> 32);
		int id = (int)(uint32_t)ee[i].data.u64;
		int again = 0;
		uint64_t count = 0;

		if (kind != EV_FD) {
			int tfd = tick_fd;

			if (kind == EV_TIMER) {
				tfd = -1;
				for (int t = 0; t < 64; t++)
					if (timerfds[t].id == id)
						tfd = timerfds[t].fd;
			}
			for (;;) {
				ssize_t r = read(tfd, &count, sizeof(count));

				if (r == sizeof(count))
					break;
				if (r < 0 && errno == EINTR)
					continue;
				if (r < 0 && errno == EAGAIN) {
					again = 1;
					break;
				}
				if (r < 0)
					return -1;
				break;
			}
		}
		if (again)
			continue;
		out[outn].kind = kind;
		out[outn].id = id;
		out[outn].count = count;
		outn++;
		if (kind == EV_TIMER)
			timerfd_done(id);
	}
	return ev_order(out, outn);
}
#endif

#define ARENA_PAGE 4096
#define REQ_MAX (sizeof("poke 18446744073709551615 ") - 1 + 2 * ARENA_PAGE)
#define HASH_SLICE (256 * 1024)
#define MAX_CONN 16
#define MAX_TIMERS 64
#define MAX_JOBS 16
#define REPLY_CAP 16384

struct sha256 {
	uint32_t h[8];
	uint64_t len;
	uint8_t buf[64];
	size_t buflen;
};

static const uint32_t sha256_k[64] = {
	0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
	0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
	0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
	0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
	0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
	0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
	0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
	0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
};

static uint32_t rotr32(uint32_t x, int n)
{
	return x >> n | x << (32 - n);
}

static void sha256_init(struct sha256 *s)
{
	static const uint32_t h[8] = {
		0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
		0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
	};

	memcpy(s->h, h, sizeof(h));
	s->len = 0;
	s->buflen = 0;
}

static void sha256_block(struct sha256 *s, const uint8_t *p)
{
	uint32_t w[64], a, b, c, d, e, f, g, h;

	for (int i = 0; i < 16; i++)
		w[i] = (uint32_t)p[i * 4] << 24 | (uint32_t)p[i * 4 + 1] << 16 |
		    (uint32_t)p[i * 4 + 2] << 8 | p[i * 4 + 3];
	for (int i = 16; i < 64; i++) {
		uint32_t s0 = rotr32(w[i - 15], 7) ^ rotr32(w[i - 15], 18) ^ w[i - 15] >> 3;
		uint32_t s1 = rotr32(w[i - 2], 17) ^ rotr32(w[i - 2], 19) ^ w[i - 2] >> 10;

		w[i] = w[i - 16] + s0 + w[i - 7] + s1;
	}
	a = s->h[0], b = s->h[1], c = s->h[2], d = s->h[3];
	e = s->h[4], f = s->h[5], g = s->h[6], h = s->h[7];
	for (int i = 0; i < 64; i++) {
		uint32_t s1 = rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25);
		uint32_t ch = (e & f) ^ (~e & g);
		uint32_t t1 = h + s1 + ch + sha256_k[i] + w[i];
		uint32_t s0 = rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22);
		uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
		uint32_t t2 = s0 + maj;

		h = g, g = f, f = e, e = d + t1;
		d = c, c = b, b = a, a = t1 + t2;
	}
	s->h[0] += a, s->h[1] += b, s->h[2] += c, s->h[3] += d;
	s->h[4] += e, s->h[5] += f, s->h[6] += g, s->h[7] += h;
}

static void sha256_update(struct sha256 *s, const void *data, size_t n)
{
	const uint8_t *p = data;

	s->len += n;
	while (n) {
		size_t take = 64 - s->buflen;

		if (take > n)
			take = n;
		memcpy(s->buf + s->buflen, p, take);
		s->buflen += take;
		p += take;
		n -= take;
		if (s->buflen == 64) {
			sha256_block(s, s->buf);
			s->buflen = 0;
		}
	}
}

static void sha256_final(struct sha256 *s, uint8_t out[32])
{
	uint64_t bits = s->len * 8;
	uint8_t one = 0x80, zero = 0;

	sha256_update(s, &one, 1);
	while (s->buflen != 56)
		sha256_update(s, &zero, 1);
	for (int i = 7; i >= 0; i--)
		sha256_update(s, &(uint8_t){ (uint8_t)(bits >> i * 8) }, 1);
	for (int i = 0; i < 8; i++) {
		out[i * 4] = (uint8_t)(s->h[i] >> 24);
		out[i * 4 + 1] = (uint8_t)(s->h[i] >> 16);
		out[i * 4 + 2] = (uint8_t)(s->h[i] >> 8);
		out[i * 4 + 3] = (uint8_t)s->h[i];
	}
}

static void hexenc(char *out, const uint8_t *in, size_t n)
{
	static const char hex[] = "0123456789abcdef";

	for (size_t i = 0; i < n; i++) {
		out[i * 2] = hex[in[i] >> 4];
		out[i * 2 + 1] = hex[in[i] & 15];
	}
	out[n * 2] = 0;
}

static int hexval(int c)
{
	if (c >= '0' && c <= '9')
		return c - '0';
	if (c >= 'a' && c <= 'f')
		return c - 'a' + 10;
	if (c >= 'A' && c <= 'F')
		return c - 'A' + 10;
	return -1;
}

static int parse_hex(uint8_t *out, size_t want, const char *s)
{
	size_t len = strlen(s);

	if (len != want * 2)
		return -1;
	for (size_t i = 0; i < want; i++) {
		int a = hexval((uint8_t)s[i * 2]), b = hexval((uint8_t)s[i * 2 + 1]);

		if (a < 0 || b < 0)
			return -1;
		out[i] = (uint8_t)(a << 4 | b);
	}
	return 0;
}

static int parse_hex_var(uint8_t *out, size_t max, const char *s, size_t *got)
{
	size_t len = strlen(s);

	if (!len || len % 2 || len / 2 > max)
		return -1;
	for (size_t i = 0; i < len / 2; i++) {
		int a = hexval((uint8_t)s[i * 2]), b = hexval((uint8_t)s[i * 2 + 1]);

		if (a < 0 || b < 0)
			return -1;
		out[i] = (uint8_t)(a << 4 | b);
	}
	*got = len / 2;
	return 0;
}

struct jbuf {
	char *p;
	size_t cap, len;
	int over;
};

static void jb_init(struct jbuf *j, char *p, size_t cap)
{
	j->p = p;
	j->cap = cap;
	j->len = 0;
	j->over = 0;
	p[0] = 0;
}

static void jb_addf(struct jbuf *j, const char *fmt, ...)
{
	va_list ap;
	int n;

	if (j->over)
		return;
	va_start(ap, fmt);
	n = vsnprintf(j->p + j->len, j->cap - j->len, fmt, ap);
	va_end(ap);
	if (n < 0 || (size_t)n >= j->cap - j->len) {
		j->over = 1;
		return;
	}
	j->len += (size_t)n;
}

static void jb_json_string(struct jbuf *j, const char *s)
{
	jb_addf(j, "\"");
	for (const uint8_t *p = (const uint8_t *)s; *p; p++) {
		if (*p == '"' || *p == '\\')
			jb_addf(j, "\\%c", *p);
		else if (*p < 0x20)
			jb_addf(j, "\\u%04x", *p);
		else
			jb_addf(j, "%c", *p);
	}
	jb_addf(j, "\"");
}

static uint64_t real_ns(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_REALTIME, &ts);
	return (uint64_t)ts.tv_sec * 1000000000 + (uint64_t)ts.tv_nsec;
}

struct locked {
	uint8_t secret[32];
	struct sha256 ctx;
};

struct shared {
	_Atomic uint64_t seq_sent, seq_last, seq_gaps, seq_repeats;
};

struct rec {
	uint64_t seq;
	uint64_t mono_ns;
};

struct timerent {
	int used;
	uint64_t id, armed, due, fired, fired_mono;
};

struct qsnap {
	pid_t pid, writer_pid, reader_pid;
	uint64_t start_us, writer_start_us, reader_start_us;
	int phase_after;
	char secret_sha256[65], nonce[33], boot_id[256];
	uint64_t seq_sent, seq_last, seq_gaps, seq_repeats;
	uint64_t tick_count, tick_max_gap_ns, mono_ns, cont_ns, real_ns, boottime_us;
	struct timerent timers[MAX_TIMERS];
	size_t timer_count;
};

enum { JOB_QUERY, JOB_POKE, JOB_PEEK };

struct job {
	int conn, fd, type, started;
	uint64_t page, len;
	uint8_t bytes[4096];
	size_t bytes_len, hash_off;
	struct sha256 hash;
	struct qsnap q;
};

struct conn {
	int fd;
	size_t len;
	char buf[REQ_MAX + 2];
};

struct cfg {
	char dir[PATH_MAX];
	char sock[sizeof(((struct sockaddr_un *)0)->sun_path)];
	int seeded;
	uint8_t seed[32];
	uint64_t tick_ms, msg_us, arena_mib;
};

static struct locked *locked;
static struct shared *sharedp;
static uint8_t *arena;
static size_t arena_len;
static struct timerent timers[MAX_TIMERS];
static size_t timer_count;
static struct conn conns[MAX_CONN];
static struct job jobs[MAX_JOBS];
static int job_head, job_count;
static uint64_t tick_count, tick_max_gap, tick_last, tick_have;
static int phase_after;
static char secret_sha256[65], nonce_hex[33];
static uint8_t nonce_bin[16];
static pid_t dpid, wpid, rpid;
static uint64_t d_start_us, w_start_us, r_start_us;
static int ready_fd = -1, ready_done;
static char sockpath[sizeof(((struct sockaddr_un *)0)->sun_path)];
static int listen_fd = -1;

static void write_all_ign(int fd, const void *buf, size_t n)
{
	const uint8_t *p = buf;

	while (n) {
		ssize_t w = write(fd, p, n);

		if (w < 0 && errno == EINTR)
			continue;
		if (w <= 0)
			return;
		p += w;
		n -= (size_t)w;
	}
}

static void fatald(const char *fmt, ...)
{
	char buf[1024];
	va_list ap;
	int n;

	va_start(ap, fmt);
	n = vsnprintf(buf, sizeof(buf), fmt, ap);
	va_end(ap);
	if (n < 0)
		_exit(1);
	if ((size_t)n >= sizeof(buf))
		n = (int)sizeof(buf) - 1;
	write_all_ign(2, buf, (size_t)n);
	write_all_ign(2, "\n", 1);
	if (!ready_done && ready_fd >= 0)
		write_all_ign(ready_fd, buf, (size_t)n);
	_exit(1);
}

static void sha256_secret(void)
{
	uint8_t digest[32];

	sha256_init(&locked->ctx);
	sha256_update(&locked->ctx, locked->secret, sizeof(locked->secret));
	sha256_final(&locked->ctx, digest);
	hexenc(secret_sha256, digest, sizeof(digest));
}

static void conn_close(int i)
{
	if (conns[i].fd >= 0) {
		loop_unwatch(conns[i].fd);
		close(conns[i].fd);
	}
	conns[i].fd = -1;
	conns[i].len = 0;
}

static int write_reply_fd(int fd, const char *s)
{
	struct timeval tv = { 1, 0 };
	int fl = fcntl(fd, F_GETFL);
	size_t left = strlen(s);
	const char *p = s;

	if (fl >= 0)
		fcntl(fd, F_SETFL, fl & ~O_NONBLOCK);
	setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
	while (left) {
		ssize_t w = write(fd, p, left);

		if (w < 0 && errno == EINTR)
			continue;
		if (w <= 0)
			return -1;
		p += w;
		left -= (size_t)w;
	}
	return 0;
}

static void reply_conn(int i, const char *s)
{
	if (conns[i].fd >= 0)
		write_reply_fd(conns[i].fd, s);
	conn_close(i);
}


static void reply_job_conn(struct job *jb, const char *s)
{
	if (conns[jb->conn].fd == jb->fd)
		reply_conn(jb->conn, s);
}

static void reply_error_conn(int i, const char *fmt, ...)
{
	char err[1024], out[1400], esc[1100];
	struct jbuf j;
	va_list ap;

	va_start(ap, fmt);
	vsnprintf(err, sizeof(err), fmt, ap);
	va_end(ap);
	jb_init(&j, esc, sizeof(esc));
	jb_json_string(&j, err);
	if (j.over)
		strcpy(esc, "\"error\"");
	snprintf(out, sizeof(out), "{\"ok\": false, \"error\": %s}\n", esc);
	reply_conn(i, out);
}

static int job_full(void)
{
	return job_count == MAX_JOBS;
}

static int job_push(int type, int conn)
{
	int pos;

	if (job_full())
		return -1;
	pos = (job_head + job_count) % MAX_JOBS;
	memset(&jobs[pos], 0, sizeof(jobs[pos]));
	jobs[pos].type = type;
	jobs[pos].conn = conn;
	jobs[pos].fd = conns[conn].fd;
	job_count++;
	return pos;
}

static void job_pop(void)
{
	job_head = (job_head + 1) % MAX_JOBS;
	job_count--;
}

static int proc_snapshot(pid_t pid, uint64_t *us, char *err, size_t n)
{
	char e[256];

	if (proc_start_us(pid, us, e, sizeof(e))) {
		snprintf(err, n, "proc_start_us(%d): %.180s", pid, e);
		return -1;
	}
	return 0;
}

static int capture_query(struct qsnap *q, char *err, size_t n)
{
	char e[256];

	memset(q, 0, sizeof(*q));
	q->pid = getpid();
	q->writer_pid = wpid;
	q->reader_pid = rpid;
	q->start_us = d_start_us;
	q->writer_start_us = w_start_us;
	q->reader_start_us = r_start_us;
	q->phase_after = phase_after;
	memcpy(q->secret_sha256, secret_sha256, sizeof(q->secret_sha256));
	hexenc(q->nonce, nonce_bin, sizeof(nonce_bin));
	if (boot_id(q->boot_id, sizeof(q->boot_id), e, sizeof(e))) {
		snprintf(err, n, "%s", e);
		return -1;
	}
	if (boottime_us(&q->boottime_us, e, sizeof(e))) {
		snprintf(err, n, "%s", e);
		return -1;
	}
	/* seq_last before seq_sent: the writer publishes seq_sent first, so seq_sent >= seq_last */
	q->seq_last = atomic_load(&sharedp->seq_last);
	q->seq_gaps = atomic_load(&sharedp->seq_gaps);
	q->seq_repeats = atomic_load(&sharedp->seq_repeats);
	q->seq_sent = atomic_load(&sharedp->seq_sent);
	q->tick_count = tick_count;
	q->tick_max_gap_ns = tick_max_gap;
	q->mono_ns = mono_ns();
	q->cont_ns = cont_ns();
	q->real_ns = real_ns();
	memcpy(q->timers, timers, sizeof(timers));
	q->timer_count = timer_count;
	return 0;
}

static void query_reply(struct job *jb, const char *arena_hex)
{
	char out[REPLY_CAP];
	struct jbuf j;
	struct qsnap *q = &jb->q;

	jb_init(&j, out, sizeof(out));
	jb_addf(&j, "{\"ok\": true, \"pid\": %d, \"start_us\": %" PRIu64 ", \"writer_pid\": %d, \"writer_start_us\": %" PRIu64,
	    q->pid, q->start_us, q->writer_pid, q->writer_start_us);
	jb_addf(&j, ", \"reader_pid\": %d, \"reader_start_us\": %" PRIu64 ", \"phase\": \"%s\", \"secret_sha256\": \"%s\", \"nonce\": \"%s\"",
	    q->reader_pid, q->reader_start_us, q->phase_after ? "after" : "before", q->secret_sha256, q->nonce);
	jb_addf(&j, ", \"seq_sent\": %" PRIu64 ", \"seq_last\": %" PRIu64 ", \"seq_gaps\": %" PRIu64 ", \"seq_repeats\": %" PRIu64,
	    q->seq_sent, q->seq_last, q->seq_gaps, q->seq_repeats);
	jb_addf(&j, ", \"tick_count\": %" PRIu64 ", \"tick_max_gap_ns\": %" PRIu64 ", \"mono_ns\": %" PRIu64 ", \"cont_ns\": %" PRIu64,
	    q->tick_count, q->tick_max_gap_ns, q->mono_ns, q->cont_ns);
	jb_addf(&j, ", \"real_ns\": %" PRIu64 ", \"boot_id\": ", q->real_ns);
	jb_json_string(&j, q->boot_id);
	jb_addf(&j, ", \"boottime_us\": %" PRIu64 ", \"timers\": [", q->boottime_us);
	for (size_t i = 0, shown = 0; i < MAX_TIMERS; i++) {
		struct timerent *t = &q->timers[i];

		if (!t->used)
			continue;
		jb_addf(&j, "%s{\"id\": %" PRIu64 ", \"armed_mono_ns\": %" PRIu64 ", \"due_mono_ns\": %" PRIu64 ", \"fired\": %" PRIu64,
		    shown++ ? ", " : "", t->id, t->armed, t->due, t->fired);
		jb_addf(&j, ", \"fired_mono_ns\": %" PRIu64 "}", t->fired_mono);
	}
	jb_addf(&j, "], \"arena_sha256\": \"%s\"}\n", arena_hex);
	if (j.over)
		reply_job_conn(jb, "{\"ok\": false, \"error\": \"reply too large\"}\n");
	else
		reply_job_conn(jb, out);
}

/* The hash runs in slices so ticks, timers and requests are served while it is in progress. */
static void process_job(void)
{
	struct job *jb;
	uint8_t digest[32];
	char hex[65], out[REPLY_CAP];
	struct jbuf j;
	size_t left, take;

	if (!job_count)
		return;
	jb = &jobs[job_head];
	if (!jb->started) {
		if (jb->type == JOB_POKE)
			memcpy(arena + jb->page * ARENA_PAGE, jb->bytes, jb->bytes_len);
		if (jb->type == JOB_PEEK) {
			jb_init(&j, out, sizeof(out));
			jb_addf(&j, "{\"ok\": true, \"value\": \"");
			for (uint64_t i = 0; i < jb->len; i++)
				jb_addf(&j, "%02x", arena[jb->page * ARENA_PAGE + i]);
			jb_addf(&j, "\"}\n");
			reply_job_conn(jb, out);
			job_pop();
			return;
		}
		sha256_init(&jb->hash);
		jb->hash_off = 0;
		jb->started = 1;
	}
	left = arena_len - jb->hash_off;
	take = left < HASH_SLICE ? left : HASH_SLICE;
	sha256_update(&jb->hash, arena + jb->hash_off, take);
	jb->hash_off += take;
	if (jb->hash_off < arena_len)
		return;
	sha256_final(&jb->hash, digest);
	hexenc(hex, digest, sizeof(digest));
	if (jb->type == JOB_QUERY) {
		query_reply(jb, hex);
	} else {
		jb_init(&j, out, sizeof(out));
		jb_addf(&j, "{\"ok\": true, \"arena_sha256\": \"%s\"}\n", hex);
		reply_job_conn(jb, out);
	}
	job_pop();
}

static int parse_u64_strict(const char *s, uint64_t *out)
{
	char *end;
	uint64_t v;

	if (!*s)
		return -1;
	for (const char *p = s; *p; p++)
		if (*p < '0' || *p > '9')
			return -1;
	errno = 0;
	v = strtoull(s, &end, 10);
	if (errno || *end)
		return -1;
	*out = v;
	return 0;
}

static void cmd_started(int ci)
{
	char out[REPLY_CAP];
	struct jbuf j;

	jb_init(&j, out, sizeof(out));
	jb_addf(&j, "{\"ok\": true, \"pid\": %d, \"start_us\": %" PRIu64 ", \"writer_pid\": %d, \"writer_start_us\": %" PRIu64,
	    getpid(), d_start_us, wpid, w_start_us);
	jb_addf(&j, ", \"reader_pid\": %d, \"reader_start_us\": %" PRIu64 ", \"secret_sha256\": \"%s\", \"nonce\": \"%s\"}\n",
	    rpid, r_start_us, secret_sha256, nonce_hex);
	reply_conn(ci, out);
}

static void cmd_reveal(int ci)
{
	char out[REPLY_CAP], sec[65];
	struct jbuf j;

	hexenc(sec, locked->secret, sizeof(locked->secret));
	jb_init(&j, out, sizeof(out));
	jb_addf(&j, "{\"ok\": true, \"secret\": \"%s\", \"pid\": %d, \"start_us\": %" PRIu64 ", \"phase\": \"%s\"}\n",
	    sec, getpid(), d_start_us, phase_after ? "after" : "before");
	reply_conn(ci, out);
}

static void cmd_mutate(int ci)
{
	char out[REPLY_CAP], err[256];
	struct jbuf j;

	if (rand_bytes(locked->secret, sizeof(locked->secret), err, sizeof(err))) {
		reply_error_conn(ci, "%s", err);
		return;
	}
	sha256_secret();
	phase_after = 1;
	jb_init(&j, out, sizeof(out));
	jb_addf(&j, "{\"ok\": true, \"phase\": \"after\", \"secret_sha256\": \"%s\"}\n", secret_sha256);
	reply_conn(ci, out);
}

static void dispatch_request(int ci, char *line)
{
	char *save = NULL, *word, *args[3];
	int argc = 0;
	uint64_t v, page, len;
	char err[512], out[REPLY_CAP];
	struct jbuf j;

	line[strcspn(line, "\n")] = 0;
	word = strtok_r(line, " ", &save);
	if (!word) {
		reply_error_conn(ci, "empty request");
		return;
	}
	for (char *p; (p = strtok_r(NULL, " ", &save)); ) {
		if (argc == 3) {
			reply_error_conn(ci, "too many arguments");
			return;
		}
		args[argc++] = p;
	}
	if (!strcmp(word, "started")) {
		if (argc)
			reply_error_conn(ci, "started takes no arguments");
		else
			cmd_started(ci);
		return;
	}
	if (!strcmp(word, "query")) {
		struct qsnap qs;
		int pos;

		if (argc) {
			reply_error_conn(ci, "query takes no arguments");
			return;
		}
		if (capture_query(&qs, err, sizeof(err))) {
			reply_error_conn(ci, "%s", err);
			return;
		}
		pos = job_push(JOB_QUERY, ci);
		if (pos < 0) {
			reply_error_conn(ci, "busy");
			return;
		}
		jobs[pos].q = qs;
		return;
	}
	if (!strcmp(word, "reveal")) {
		if (argc)
			reply_error_conn(ci, "reveal takes no arguments");
		else
			cmd_reveal(ci);
		return;
	}
	if (!strcmp(word, "mutate")) {
		if (argc)
			reply_error_conn(ci, "mutate takes no arguments");
		else
			cmd_mutate(ci);
		return;
	}
	if (!strcmp(word, "mark")) {
		if (argc) {
			reply_error_conn(ci, "mark takes no arguments");
			return;
		}
		tick_max_gap = 0;
		jb_init(&j, out, sizeof(out));
		jb_addf(&j, "{\"ok\": true, \"mono_ns\": %" PRIu64 "}\n", mono_ns());
		reply_conn(ci, out);
		return;
	}
	if (!strcmp(word, "arm")) {
		if (argc != 1 || parse_u64_strict(args[0], &v) || v < 1 || v > 86400000) {
			reply_error_conn(ci, "bad timer milliseconds");
			return;
		}
		if (timer_count == MAX_TIMERS) {
			reply_error_conn(ci, "too many timers (64)");
			return;
		}
		for (size_t i = 0; i < MAX_TIMERS; i++)
			if (!timers[i].used) {
				uint64_t armed = mono_ns(), due = armed + v * 1000000;
				uint64_t id = timer_count + 1;

				if (loop_timer((int)id, v * 1000000, due)) {
					reply_error_conn(ci, "loop_timer: %s", strerror(errno));
					return;
				}
				timers[i].used = 1;
				timers[i].id = id;
				timers[i].armed = armed;
				timers[i].due = due;
				timers[i].fired = 0;
				timers[i].fired_mono = 0;
				timer_count++;
				jb_init(&j, out, sizeof(out));
				jb_addf(&j, "{\"ok\": true, \"id\": %" PRIu64 ", \"armed_mono_ns\": %" PRIu64 ", \"due_mono_ns\": %" PRIu64 "}\n",
				    id, armed, due);
				reply_conn(ci, out);
				return;
			}
		reply_error_conn(ci, "too many timers (64)");
		return;
	}
	if (!strcmp(word, "rand")) {
		uint8_t bytes[4096];

		if (argc != 1 || parse_u64_strict(args[0], &v) || v < 1 || v > 4096) {
			reply_error_conn(ci, "bad byte count");
			return;
		}
		if (rand_bytes(bytes, (size_t)v, err, sizeof(err))) {
			reply_error_conn(ci, "%s", err);
			return;
		}
		jb_init(&j, out, sizeof(out));
		jb_addf(&j, "{\"ok\": true, \"value\": \"");
		for (uint64_t i = 0; i < v; i++)
			jb_addf(&j, "%02x", bytes[i]);
		jb_addf(&j, "\"}\n");
		reply_conn(ci, out);
		return;
	}
	if (!strcmp(word, "poke") || !strcmp(word, "peek")) {
		int poke = !strcmp(word, "poke");
		int pos;
		uint8_t bytes[4096];
		size_t bytes_len = 0;

		if (argc != 2 || parse_u64_strict(args[0], &page) || page >= arena_len / ARENA_PAGE) {
			reply_error_conn(ci, "bad page");
			return;
		}
		if (poke) {
			if (strlen(args[1]) > 2 * ARENA_PAGE) {
				reply_error_conn(ci, "value is longer than 4096 bytes");
				return;
			}
			if (parse_hex_var(bytes, sizeof(bytes), args[1], &bytes_len)) {
				reply_error_conn(ci, "bad hex");
				return;
			}
		} else if (parse_u64_strict(args[1], &len) || len < 1 || len > 4096) {
			reply_error_conn(ci, "bad length");
			return;
		}
		pos = job_push(poke ? JOB_POKE : JOB_PEEK, ci);
		if (pos < 0) {
			reply_error_conn(ci, "busy");
			return;
		}
		jobs[pos].page = page;
		if (poke) {
			memcpy(jobs[pos].bytes, bytes, bytes_len);
			jobs[pos].bytes_len = bytes_len;
		} else {
			jobs[pos].len = len;
		}
		return;
	}
	if (!strcmp(word, "stop")) {
		if (argc) {
			reply_error_conn(ci, "stop takes no arguments");
			return;
		}
		{
			int kw = kill(wpid, SIGTERM), kr = kill(rpid, SIGTERM);
			pid_t w;

			if (kw || kr) {
				reply_error_conn(ci, "kill: %s", strerror(errno));
				return;
			}
			do {
				w = waitpid(wpid, NULL, 0);
			} while (w < 0 && errno == EINTR);
			if (w != wpid) {
				reply_error_conn(ci, "waitpid(%d): %s", wpid, strerror(errno));
				return;
			}
			do {
				w = waitpid(rpid, NULL, 0);
			} while (w < 0 && errno == EINTR);
			if (w != rpid) {
				reply_error_conn(ci, "waitpid(%d): %s", rpid, strerror(errno));
				return;
			}
		}
		if (unlink(sockpath)) {
			reply_error_conn(ci, "unlink(%s): %s", sockpath, strerror(errno));
			return;
		}
		reply_conn(ci, "{\"ok\": true}\n");
		_exit(0);
	}
	reply_error_conn(ci, "unknown request");
}

static void conn_read(int ci)
{
	ssize_t n;
	char *nl;

	for (;;) {
		n = read(conns[ci].fd, conns[ci].buf + conns[ci].len, sizeof(conns[ci].buf) - conns[ci].len);
		if (n < 0 && errno == EINTR)
			continue;
		break;
	}
	if (n == 0) {
		conn_close(ci);
		return;
	}
	if (n < 0) {
		if (errno != EAGAIN && errno != EWOULDBLOCK)
			conn_close(ci);
		return;
	}
	conns[ci].len += (size_t)n;
	nl = memchr(conns[ci].buf, '\n', conns[ci].len);
	if (!nl) {
		if (conns[ci].len >= REQ_MAX + 1)
			reply_error_conn(ci, "request too long");
		return;
	}
	conns[ci].buf[conns[ci].len < sizeof(conns[ci].buf) ? conns[ci].len : sizeof(conns[ci].buf) - 1] = 0;
	dispatch_request(ci, conns[ci].buf);
}

static void accept_conn(void)
{
	int fd, fl;

	for (;;) {
		fd = accept(listen_fd, NULL, NULL);
		if (fd >= 0)
			break;
		if (errno == EINTR)
			continue;
		if (errno == EAGAIN || errno == ECONNABORTED)
			return;
		fatald("accept: %s", strerror(errno));
	}
	for (int i = 0; i < MAX_CONN; i++)
		if (conns[i].fd < 0) {
			fl = fcntl(fd, F_GETFL);
			if (fl < 0 || fcntl(fd, F_SETFL, fl | O_NONBLOCK) || loop_watch(fd)) {
				close(fd);
				fatald("accept setup: %s", strerror(errno));
			}
			conns[i].fd = fd;
			conns[i].len = 0;
			return;
		}
	close(fd);
}

static void tick_event(void)
{
	uint64_t now = mono_ns();

	/* One count per observed wakeup, the same granularity as the gap measurement. */
	tick_count++;
	if (tick_have) {
		uint64_t gap = now - tick_last;

		if (gap > tick_max_gap)
			tick_max_gap = gap;
	}
	tick_last = now;
	tick_have = 1;
}

static void timer_event(int id, uint64_t count)
{
	for (size_t i = 0; i < MAX_TIMERS; i++)
		if (timers[i].used && timers[i].id == (uint64_t)id) {
			if (!timers[i].fired)
				timers[i].fired_mono = mono_ns();
			timers[i].fired += count;
			return;
		}
}

static void main_loop(void)
{
	struct ev ev[32];

	for (;;) {
		int hashing = job_count && jobs[job_head].type != JOB_PEEK;
		int n = loop_wait(ev, 32, !hashing);

		if (n < 0)
			fatald("loop_wait: %s", strerror(errno));
		for (int i = 0; i < n; i++) {
			if (ev[i].kind == EV_TICK)
				tick_event();
			else if (ev[i].kind == EV_TIMER)
				timer_event(ev[i].id, ev[i].count);
			else if (ev[i].id == listen_fd)
				accept_conn();
			else {
				for (int c = 0; c < MAX_CONN; c++)
					if (conns[c].fd == ev[i].id) {
						conn_read(c);
						break;
					}
			}
		}
		process_job();
	}
}

static void close_child_fds(int keep)
{
	for (int fd = 0; fd < 256; fd++)
		if (fd != keep && fd != 2)
			close(fd);
}

static void child_exit_error(const char *role, const char *call)
{
	int e = errno;
	const char *what = strerror(e);

	write_all_ign(2, role, strlen(role));
	write_all_ign(2, ": ", 2);
	write_all_ign(2, call, strlen(call));
	write_all_ign(2, ": ", 2);
	write_all_ign(2, what, strlen(what));
	write_all_ign(2, "\n", 1);
	_exit(1);
}

static void writer_child(int fd, uint64_t msg_us, struct shared *sh)
{
	struct rec rec;
	struct ev ev;
	uint64_t seq = 1;

	close_child_fds(fd);
	if (loop_init())
		child_exit_error("writer", "loop_init");
	if (loop_tick(msg_us * 1000))
		child_exit_error("writer", "loop_tick");
	for (;;) {
		int n = loop_wait(&ev, 1, 1);

		if (n < 0)
			child_exit_error("writer", "loop_wait");
		if (!n)
			continue;
		if (getppid() != dpid)
			_exit(0);
		rec.seq = seq;
		rec.mono_ns = mono_ns();
		/* published before the record can be read, so a query never sees seq_last > seq_sent */
		atomic_store(&sh->seq_sent, seq);
		if (write(fd, &rec, sizeof(rec)) != (ssize_t)sizeof(rec))
			child_exit_error("writer", "write");
		seq++;
	}
}

static void reader_child(int fd, struct shared *sh)
{
	uint8_t buf[sizeof(struct rec)];
	size_t have = 0;
	uint64_t last = 0;

	close_child_fds(fd);
	for (;;) {
		ssize_t n = read(fd, buf + have, sizeof(buf) - have);

		if (n == 0)
			_exit(0);
		if (n < 0) {
			if (errno == EINTR)
				continue;
			child_exit_error("reader", "read");
		}
		have += (size_t)n;
		if (have < sizeof(buf))
			continue;
		if (getppid() != dpid)
			_exit(0);
		{
			struct rec rec;
			uint64_t seq;

			memcpy(&rec, buf, sizeof(rec));
			seq = rec.seq;
			if (seq > last + 1)
				atomic_fetch_add(&sh->seq_gaps, seq - last - 1);	/* the number of missing messages */
			else if (seq <= last)
				atomic_fetch_add(&sh->seq_repeats, 1);
			else
				last = seq;
			if (seq > last)
				last = seq;
			atomic_store(&sh->seq_last, last);
		}
		have = 0;
	}
}

static void derive_secrets(const struct cfg *cfg)
{
	uint8_t digest[32];
	struct sha256 h;
	char err[256];

	if (cfg->seeded) {
		sha256_init(&h);
		sha256_update(&h, "samemoment-secret", strlen("samemoment-secret"));
		sha256_update(&h, cfg->seed, sizeof(cfg->seed));
		sha256_final(&h, digest);
		memcpy(locked->secret, digest, sizeof(locked->secret));
		sha256_init(&h);
		sha256_update(&h, "samemoment-nonce", strlen("samemoment-nonce"));
		sha256_update(&h, cfg->seed, sizeof(cfg->seed));
		sha256_final(&h, digest);
		memcpy(nonce_bin, digest, sizeof(nonce_bin));
	} else {
		if (rand_bytes(locked->secret, sizeof(locked->secret), err, sizeof(err)) ||
		    rand_bytes(nonce_bin, sizeof(nonce_bin), err, sizeof(err)))
			fatald("%s", err);
	}
	hexenc(nonce_hex, nonce_bin, sizeof(nonce_bin));
	sha256_secret();
}

static void arena_fill(uint8_t *p, size_t n)
{
	uint64_t x = 0x243f6a8885a308d3;
	size_t at = 0;

	while (at < n) {
		uint64_t z;

		x += 0x9e3779b97f4a7c15;
		z = x;
		z = (z ^ z >> 30) * 0xbf58476d1ce4e5b9;
		z = (z ^ z >> 27) * 0x94d049bb133111eb;
		z ^= z >> 31;
		for (int b = 0; b < 8 && at < n; b++)
			p[at++] = (uint8_t)(z >> b * 8);
	}
}

static void daemon_run(const struct cfg *cfg, int rfd)
{
	struct rlimit core = { 0, 0 };
	long pagesize, open_max;
	int nullfd, logfd, pfd[2];
	char logpath[PATH_MAX];
	struct sockaddr_un sun;

	dpid = getpid();
	ready_fd = rfd;
	if (chdir("/"))
		fatald("chdir(/): %s", strerror(errno));
	nullfd = open("/dev/null", O_RDWR);
	snprintf(logpath, sizeof(logpath), "%s/daemon.log", cfg->dir);
	logfd = open(logpath, O_WRONLY | O_CREAT | O_APPEND, 0600);
	if (nullfd < 0 || logfd < 0)
		fatald("open: %s", strerror(errno));
	if (dup2(nullfd, 0) < 0 || dup2(nullfd, 1) < 0 || dup2(logfd, 2) < 0)
		fatald("dup2: %s", strerror(errno));
	if (nullfd > 2)
		close(nullfd);
	if (logfd > 2)
		close(logfd);
	open_max = sysconf(_SC_OPEN_MAX);
	if (open_max < 0)
		fatald("sysconf(_SC_OPEN_MAX): %s", strerror(errno));
	for (long fd = 3; fd < open_max; fd++)
		if (fd != rfd)
			close((int)fd);
	if (setrlimit(RLIMIT_CORE, &core))
		fatald("setrlimit(RLIMIT_CORE): %s", strerror(errno));
	pagesize = sysconf(_SC_PAGESIZE);
	sharedp = mmap(NULL, sizeof(*sharedp), PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
	if (sharedp == MAP_FAILED)
		fatald("mmap(shared): %s", strerror(errno));
	if (pipe(pfd))
		fatald("pipe: %s", strerror(errno));
	if (signal(SIGPIPE, SIG_IGN) == SIG_ERR)
		fatald("signal(SIGPIPE): %s", strerror(errno));
	wpid = fork();
	if (wpid < 0)
		fatald("fork(writer): %s", strerror(errno));
	if (!wpid) {
		close(pfd[0]);
		writer_child(pfd[1], cfg->msg_us, sharedp);
	}
	rpid = fork();
	if (rpid < 0)
		fatald("fork(reader): %s", strerror(errno));
	if (!rpid) {
		close(pfd[1]);
		reader_child(pfd[0], sharedp);
	}
	close(pfd[0]);
	close(pfd[1]);
	locked = mmap(NULL, (size_t)pagesize, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (locked == MAP_FAILED)
		fatald("mmap(secret): %s", strerror(errno));
	if (mlock(locked, (size_t)pagesize))
		fatald("mlock(secret): %s", strerror(errno));
	derive_secrets(cfg);
	{
		char err[256];

		if (proc_snapshot(dpid, &d_start_us, err, sizeof(err)) ||
		    proc_snapshot(wpid, &w_start_us, err, sizeof(err)) ||
		    proc_snapshot(rpid, &r_start_us, err, sizeof(err)))
			fatald("%s", err);
	}
	arena_len = (size_t)cfg->arena_mib * 1024 * 1024;
	arena = mmap(NULL, arena_len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (arena == MAP_FAILED)
		fatald("mmap(arena): %s", strerror(errno));
	arena_fill(arena, arena_len);
	if (loop_init())
		fatald("loop_init: %s", strerror(errno));
	if (loop_tick(cfg->tick_ms * 1000000))
		fatald("loop_tick: %s", strerror(errno));
	memset(&sun, 0, sizeof(sun));
	sun.sun_family = AF_UNIX;
	snprintf(sun.sun_path, sizeof(sun.sun_path), "%s", cfg->sock);
	listen_fd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (listen_fd < 0)
		fatald("socket: %s", strerror(errno));
	if (bind(listen_fd, (struct sockaddr *)&sun, sizeof(sun)))
		fatald("bind(%s): %s", sockpath, strerror(errno));
	if (listen(listen_fd, 16))
		fatald("listen(%s): %s", sockpath, strerror(errno));
	if (loop_watch(listen_fd))
		fatald("loop_watch: %s", strerror(errno));
	write_all_ign(ready_fd, "+", 1);
	close(ready_fd);
	ready_done = 1;
	for (int i = 0; i < MAX_CONN; i++)
		conns[i].fd = -1;
	main_loop();
}

static int sys_error(char *err, size_t n, const char *call, const char *what)
{
	snprintf(err, n, "%s(%s): %s", call, what, strerror(errno));
	return -1;
}

static int make_sockpath(char *out, size_t n, const char *dir, char *err, size_t en)
{
	/* UNVERIFIED_ON_MAC: the 104-byte sun_path limit on socket paths. */
	int len = snprintf(out, n, "%s/sock", dir);

	if (len < 0 || (size_t)len >= n) {
		snprintf(err, en, "socket path is too long");
		return -1;
	}
	return 0;
}

static int connect_socket(const char *path, char *err, size_t n)
{
	struct sockaddr_un sun;
	int fd;

	memset(&sun, 0, sizeof(sun));
	sun.sun_family = AF_UNIX;
	snprintf(sun.sun_path, sizeof(sun.sun_path), "%s", path);
	fd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (fd < 0) {
		sys_error(err, n, "socket", path);
		return -1;
	}
	if (connect(fd, (struct sockaddr *)&sun, sizeof(sun))) {
		int e = errno;

		close(fd);
		errno = e;
		sys_error(err, n, "connect", path);
		return -1;
	}
	return fd;
}

static int print_local_error(const char *fmt, ...)
{
	char err[2048];
	va_list ap;

	va_start(ap, fmt);
	vsnprintf(err, sizeof(err), fmt, ap);
	va_end(ap);
	printf("{\"ok\": false, \"error\": \"");
	for (const uint8_t *p = (uint8_t *)err; *p; p++) {
		if (*p == '"' || *p == '\\')
			printf("\\%c", *p);
		else if (*p < 0x20)
			printf("\\u%04x", *p);
		else
			putchar(*p);
	}
	printf("\"}\n");
	return 1;
}

static int print_no_daemon(void)
{
	printf("{\"ok\": false, \"error\": \"no daemon\"}\n");
	return 2;
}

static int read_reply(int fd, char *buf, size_t cap, const char **fail)
{
	size_t len = 0;

	for (;;) {
		ssize_t n = read(fd, buf + len, cap - len - 1);

		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
			*fail = "daemon did not answer within 5 s";
			return -1;
		}
		if (n < 0) {
			*fail = strerror(errno);
			return -1;
		}
		if (!n) {
			*fail = "daemon closed the connection without a reply";
			return -1;
		}
		len += (size_t)n;
		buf[len] = 0;
		if (memchr(buf, '\n', len))
			return 0;
		if (len >= cap - 1) {
			*fail = "daemon reply is too long";
			return -1;
		}
	}
}

static int transact(const char *dir, const char *request)
{
	char path[sizeof(((struct sockaddr_un *)0)->sun_path)], err[1024], reply[REPLY_CAP];
	const char *fail = NULL;
	int fd, e;

	if (make_sockpath(path, sizeof(path), dir, err, sizeof(err)))
		return print_local_error("%s", err);
	fd = connect_socket(path, err, sizeof(err));
	if (fd < 0) {
		e = errno;
		if (e == ENOENT || e == ECONNREFUSED)
			return print_no_daemon();
		return print_local_error("%s", err);
	}
	if (write(fd, request, strlen(request)) != (ssize_t)strlen(request) || write(fd, "\n", 1) != 1) {
		e = errno;
		close(fd);
		errno = e;
		sys_error(err, sizeof(err), "write", path);
		return print_local_error("%s", err);
	}
	{
		struct timeval tv = { 5, 0 };

		setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
	}
	if (read_reply(fd, reply, sizeof(reply), &fail)) {
		close(fd);
		return print_local_error("%s", fail);
	}
	close(fd);
	printf("%s", reply);
	return !strncmp(reply, "{\"ok\": true", 11) ? 0 : 1;
}

static uint64_t deadline_left_ms(uint64_t deadline)
{
	uint64_t now = mono_ns();

	return now >= deadline ? 0 : (deadline - now + 999999) / 1000000;
}

static int start_command(struct cfg *cfg)
{
	char err[1024], ready[1024];
	int rp[2] = { -1, -1 }, fd, st;
	pid_t c1;
	uint64_t deadline;
	ssize_t n;

	if (mkdir(cfg->dir, 0700) && errno != EEXIST)
		return print_local_error("mkdir(%s): %s", cfg->dir, strerror(errno));
	{
		char resolved[PATH_MAX];

		if (!realpath(cfg->dir, resolved))
			return print_local_error("realpath(%s): %s", cfg->dir, strerror(errno));
		snprintf(cfg->dir, sizeof(cfg->dir), "%s", resolved);
	}
	if (make_sockpath(cfg->sock, sizeof(cfg->sock), cfg->dir, err, sizeof(err)))
		return print_local_error("%s", err);
	snprintf(sockpath, sizeof(sockpath), "%s", cfg->sock);
	fd = connect_socket(cfg->sock, err, sizeof(err));
	if (fd >= 0) {
		close(fd);
		return print_local_error("a daemon already listens on %s", cfg->sock);
	}
	if (errno == ECONNREFUSED) {
		if (unlink(cfg->sock) && errno != ENOENT)
			return print_local_error("unlink(%s): %s", cfg->sock, strerror(errno));
	} else if (errno != ENOENT) {
		return print_local_error("%s", err);
	}
	if (pipe(rp))
		return print_local_error("pipe: %s", strerror(errno));
	deadline = mono_ns() + 5000000000;
	c1 = fork();
	if (c1 < 0)
		return print_local_error("fork: %s", strerror(errno));
	if (!c1) {
		pid_t d;

		close(rp[0]);
		if (setsid() < 0) {
			snprintf(ready, sizeof(ready), "setsid: %s", strerror(errno));
			write_all_ign(rp[1], ready, strlen(ready));
			_exit(0);
		}
		d = fork();
		if (d < 0) {
			snprintf(ready, sizeof(ready), "fork: %s", strerror(errno));
			write_all_ign(rp[1], ready, strlen(ready));
			_exit(0);
		}
		if (!d)
			daemon_run(cfg, rp[1]);
		_exit(0);
	}
	close(rp[1]);
	rp[1] = -1;
	while (waitpid(c1, &st, 0) < 0 && errno == EINTR)
		;
	for (;;) {
		struct pollfd pfd = { rp[0], POLLIN, 0 };
		uint64_t left = deadline_left_ms(deadline);
		int pr;

		if (!left) {
			close(rp[0]);
			return print_local_error("daemon did not listen within 5 s");
		}
		pr = poll(&pfd, 1, (int)left);
		if (pr < 0 && errno == EINTR)
			continue;
		if (pr <= 0) {
			close(rp[0]);
			return print_local_error("daemon did not listen within 5 s");
		}
		n = read(rp[0], ready, sizeof(ready) - 1);
		if (n < 0 && errno == EINTR)
			continue;
		break;
	}
	if (n <= 0) {
		close(rp[0]);
		return print_local_error("daemon exited before it listened");
	}
	ready[n] = 0;
	if (ready[0] != '+') {
		size_t have = (size_t)n;

		while (have < sizeof(ready) - 1) {
			n = read(rp[0], ready + have, sizeof(ready) - have - 1);
			if (n < 0 && errno == EINTR)
				continue;
			if (n <= 0)
				break;
			have += (size_t)n;
		}
		ready[have] = 0;
		close(rp[0]);
		return print_local_error("%s", ready);
	}
	close(rp[0]);
	fd = connect_socket(cfg->sock, err, sizeof(err));
	if (fd < 0)
		return print_local_error("%s", err);
	{
		struct timeval tv;
		uint64_t left = deadline_left_ms(deadline);

		if (!left) {
			close(fd);
			return print_local_error("daemon did not answer within 5 s");
		}
		tv.tv_sec = (time_t)(left / 1000);
		tv.tv_usec = (suseconds_t)(left % 1000 * 1000);
		setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
	}
	if (write(fd, "started\n", 8) != 8) {
		close(fd);
		return print_local_error("write(%s): %s", cfg->sock, strerror(errno));
	}
	for (;;) {
		char reply[REPLY_CAP];
		const char *fail = NULL;

		if (read_reply(fd, reply, sizeof(reply), &fail)) {
			close(fd);
			return print_local_error("%s", fail);
		}
		close(fd);
		printf("%s", reply);
		return !strncmp(reply, "{\"ok\": true", 11) ? 0 : 1;
	}
}

static int fsync_dir(const char *path, char *err, size_t n)
{
	int fd = open(path, O_RDONLY);

	if (fd < 0)
		return sys_error(err, n, "open", path);
	if (fsync(fd)) {
		int e = errno;
		close(fd);
		errno = e;
		return sys_error(err, n, "fsync", path);
	}
	close(fd);
	return 0;
}

struct content_gen {
	uint8_t seed[32];
	const char *name;
	uint32_t block;
	uint8_t out[32];
	size_t pos;
};

/* File content is SHA256(seed || NAME || 0x00 || be32(i)) for i = 0, 1, ..., concatenated and cut to size. */
static void content_gen_init(struct content_gen *g, const uint8_t seed[32], const char *name)
{
	memcpy(g->seed, seed, 32);
	g->name = name;
	g->block = 0;
	g->pos = 32;
}

static uint8_t content_gen_byte(struct content_gen *g)
{
	struct sha256 h;
	uint8_t z = 0, be[4];

	if (g->pos == 32) {
		be[0] = (uint8_t)(g->block >> 24);
		be[1] = (uint8_t)(g->block >> 16);
		be[2] = (uint8_t)(g->block >> 8);
		be[3] = (uint8_t)g->block;
		sha256_init(&h);
		sha256_update(&h, g->seed, 32);
		sha256_update(&h, g->name, strlen(g->name));
		sha256_update(&h, &z, 1);
		sha256_update(&h, be, 4);
		sha256_final(&h, g->out);
		g->block++;
		g->pos = 0;
	}
	return g->out[g->pos++];
}

static int write_content_file(const char *path, const char *name, const uint8_t seed[32], size_t size,
    int do_fsync, char *err, size_t n)
{
	struct content_gen g;
	uint8_t buf[8192];
	size_t left = size;
	int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0644);

	if (fd < 0)
		return sys_error(err, n, "open", path);
	content_gen_init(&g, seed, name);
	while (left) {
		size_t take = left < sizeof(buf) ? left : sizeof(buf);

		for (size_t i = 0; i < take; i++)
			buf[i] = content_gen_byte(&g);
		for (size_t done = 0; done < take; ) {
			ssize_t w = write(fd, buf + done, take - done);

			if (w < 0 && errno == EINTR)
				continue;
			if (w <= 0) {
				int e = errno;
				close(fd);
				errno = e;
				return sys_error(err, n, "write", path);
			}
			done += (size_t)w;
		}
		left -= take;
	}
	if (do_fsync && fsync(fd)) {
		int e = errno;
		close(fd);
		errno = e;
		return sys_error(err, n, "fsync", path);
	}
	if (close(fd))
		return sys_error(err, n, "close", path);
	return 0;
}

static int hash_file(const char *path, char hex[65], char *err, size_t n)
{
	struct sha256 h;
	uint8_t buf[8192], digest[32];
	int fd = open(path, O_RDONLY);

	if (fd < 0)
		return sys_error(err, n, "open", path);
	sha256_init(&h);
	for (;;) {
		ssize_t r = read(fd, buf, sizeof(buf));

		if (r < 0 && errno == EINTR)
			continue;
		if (r < 0) {
			int e = errno;
			close(fd);
			errno = e;
			return sys_error(err, n, "read", path);
		}
		if (!r)
			break;
		sha256_update(&h, buf, (size_t)r);
	}
	close(fd);
	sha256_final(&h, digest);
	hexenc(hex, digest, sizeof(digest));
	return 0;
}

static int root_is_dir(const char *root, char *err, size_t n)
{
	struct stat st;

	if (stat(root, &st))
		return sys_error(err, n, "stat", root);
	if (!S_ISDIR(st.st_mode)) {
		snprintf(err, n, "stat(%s): not a directory", root);
		return -1;
	}
	return 0;
}

static int files_write(const char *root, const char *which, const uint8_t seed[32], uint64_t *written, uint64_t *bytes,
    char *err, size_t n)
{
	char path[PATH_MAX];

	if (root_is_dir(root, err, n))
		return -1;
	if (!strcmp(which, "tree")) {
		snprintf(path, sizeof(path), "%s/tree", root);
		if (mkdir(path, 0700) && errno != EEXIST)
			return sys_error(err, n, "mkdir", path);
		for (int i = 0; i < 200; i++) {
			char name[32], file[PATH_MAX];

			snprintf(name, sizeof(name), "tree/f%03d", i);
			snprintf(file, sizeof(file), "%s/%s", root, name);
			if (write_content_file(file, name, seed, 1024, 1, err, n))
				return -1;
		}
		snprintf(path, sizeof(path), "%s/tree", root);
		if (fsync_dir(path, err, n) || fsync_dir(root, err, n))
			return -1;
		*written = 200;
		*bytes = 204800;
		return 0;
	}
	if (!strcmp(which, "pre")) {
		snprintf(path, sizeof(path), "%s/pre.bin", root);
		if (write_content_file(path, "pre.bin", seed, 1024 * 1024, 1, err, n) || fsync_dir(root, err, n))
			return -1;
		*written = 1;
		*bytes = 1024 * 1024;
		return 0;
	}
	if (!strcmp(which, "dirty")) {
		snprintf(path, sizeof(path), "%s/dirty.bin", root);
		if (write_content_file(path, "dirty.bin", seed, 64 * 1024, 0, err, n))
			return -1;
		*written = 1;
		*bytes = 64 * 1024;
		return 0;
	}
	snprintf(path, sizeof(path), "%s/post.bin", root);
	if (write_content_file(path, "post.bin", seed, 64 * 1024, 1, err, n) || fsync_dir(root, err, n))
		return -1;
	*written = 1;
	*bytes = 64 * 1024;
	return 0;
}

static int files_mutate(const char *root, int *post_written, char *err, size_t n)
{
	char path[PATH_MAX], tpath[PATH_MAX];
	uint8_t ff[4096];
	int fd;
	struct stat st;

	if (root_is_dir(root, err, n))
		return -1;
	memset(ff, 0xff, sizeof(ff));
	snprintf(path, sizeof(path), "%s/pre.bin", root);
	fd = open(path, O_WRONLY);
	if (fd < 0)
		return sys_error(err, n, "open", path);
	if (pwrite(fd, ff, sizeof(ff), 0) != (ssize_t)sizeof(ff)) {
		int e = errno;
		close(fd);
		errno = e;
		return sys_error(err, n, "pwrite", path);
	}
	if (fsync(fd)) {
		int e = errno;
		close(fd);
		errno = e;
		return sys_error(err, n, "fsync", path);
	}
	close(fd);
	snprintf(tpath, sizeof(tpath), "%s/tree", root);
	snprintf(path, sizeof(path), "%s/tree/f007", root);
	if (unlink(path))
		return sys_error(err, n, "unlink", path);
	if (fsync_dir(tpath, err, n))
		return -1;
	snprintf(path, sizeof(path), "%s/post.bin", root);
	*post_written = 0;
	if (stat(path, &st)) {
		uint8_t zero[32] = { 0 };

		if (errno != ENOENT)
			return sys_error(err, n, "stat", path);
		if (write_content_file(path, "post.bin", zero, 64 * 1024, 1, err, n) || fsync_dir(root, err, n))
			return -1;
		*post_written = 1;
	}
	return 0;
}

static int cmpstr(const void *a, const void *b)
{
	return strcmp(*(char * const *)a, *(char * const *)b);
}

static int files_hash(const char *root, char *reply, size_t cap, char *err, size_t n)
{
	static const char *names[3] = { "pre.bin", "dirty.bin", "post.bin" };
	struct jbuf j;
	char path[PATH_MAX], hex[65], **list = NULL;
	size_t count = 0, alloc = 0;
	DIR *d;
	struct dirent *de;
	struct sha256 h;
	uint8_t digest[32];

	if (root_is_dir(root, err, n))
		return -1;
	jb_init(&j, reply, cap);
	jb_addf(&j, "{\"ok\": true, \"files\": {");
	for (int shown = 0, i = 0; i < 3; i++) {
		snprintf(path, sizeof(path), "%s/%s", root, names[i]);
		if (hash_file(path, hex, err, n)) {
			if (errno == ENOENT)
				continue;
			free(list);
			return -1;
		}
		jb_addf(&j, "%s\"%s\": \"%s\"", shown++ ? ", " : "", names[i], hex);
	}
	jb_addf(&j, "}, \"tree_count\": ");
	snprintf(path, sizeof(path), "%s/tree", root);
	d = opendir(path);
	if (!d && errno != ENOENT) {
		sys_error(err, n, "opendir", path);
		return -1;
	}
	if (d) {
		while ((de = readdir(d))) {
			struct stat st;

			if (!strcmp(de->d_name, ".") || !strcmp(de->d_name, ".."))
				continue;
			if (count == alloc) {
				char **nl = realloc(list, (alloc = alloc ? alloc * 2 : 64) * sizeof(*list));

				if (!nl) {
					snprintf(err, n, "out of memory");
					closedir(d);
					free(list);
					return -1;
				}
				list = nl;
			}
			list[count] = strdup(de->d_name);
			if (!list[count]) {
				snprintf(err, n, "out of memory");
				closedir(d);
				free(list);
				return -1;
			}
			snprintf(path, sizeof(path), "%s/tree/%s", root, de->d_name);
			if (lstat(path, &st)) {
				sys_error(err, n, "lstat", path);
				closedir(d);
				free(list);
				return -1;
			}
			if (!S_ISREG(st.st_mode)) {
				snprintf(err, n, "%.900s is not a regular file", path);
				closedir(d);
				free(list);
				return -1;
			}
			count++;
		}
		closedir(d);
	}
	sha256_init(&h);
	qsort(list, count, sizeof(*list), cmpstr);
	for (size_t i = 0; i < count; i++) {
		snprintf(path, sizeof(path), "%s/tree/%s", root, list[i]);
		if (hash_file(path, hex, err, n)) {
			free(list);
			return -1;
		}
		sha256_update(&h, list[i], strlen(list[i]) + 1);
		sha256_update(&h, hex, strlen(hex));
		sha256_update(&h, "\n", 1);
	}
	sha256_final(&h, digest);
	hexenc(hex, digest, sizeof(digest));
	for (size_t i = 0; i < count; i++)
		free(list[i]);
	free(list);
	jb_addf(&j, "%zu, \"tree_sha256\": \"%s\"}\n", count, hex);
	if (j.over) {
		snprintf(err, n, "reply too large");
		return -1;
	}
	return 0;
}

static int parse_num(const char *s, uint64_t min, uint64_t max, uint64_t *out)
{
	if (parse_u64_strict(s, out) || *out < min || *out > max)
		return -1;
	return 0;
}

static int unknown_option(const char *s)
{
	return print_local_error("unknown option %s", s);
}

enum command_kind {
	CMD_UNKNOWN, CMD_START, CMD_SIMPLE, CMD_ARM, CMD_RAND, CMD_POKE, CMD_PEEK,
	CMD_FILES_WRITE, CMD_FILES_MUTATE, CMD_FILES_HASH
};

enum option_id {
	OPT_DIR, OPT_SEED, OPT_TICK_MS, OPT_MSG_US,
	OPT_ARENA_MIB, OPT_MS, OPT_BYTES, OPT_PAGE,
	OPT_VALUE, OPT_LEN, OPT_ROOT, OPT_WHICH
};

struct option_def {
	const char *name;
	uint64_t min, max;
	int numeric;
};

static const struct option_def option_defs[] = {
	[OPT_DIR] = { "--dir", 0, 0, 0 }, [OPT_SEED] = { "--seed", 0, 0, 0 },
	[OPT_TICK_MS] = { "--tick-ms", 1, 60000, 1 }, [OPT_MSG_US] = { "--msg-us", 10, 10000000, 1 },
	[OPT_ARENA_MIB] = { "--arena-mib", 1, 128, 1 }, [OPT_MS] = { "--ms", 1, 86400000, 1 },
	[OPT_BYTES] = { "--bytes", 1, 4096, 1 }, [OPT_PAGE] = { "--page", 0, UINT64_MAX, 1 },
	[OPT_VALUE] = { "--value", 0, 0, 0 }, [OPT_LEN] = { "--len", 1, 4096, 1 },
	[OPT_ROOT] = { "--root", 0, 0, 0 }, [OPT_WHICH] = { "--which", 0, 0, 0 },
};

struct command_def {
	const char *name;
	enum command_kind kind;
	unsigned options;
};

static const struct command_def command_defs[] = {
	{ "start", CMD_START,
	    (1u << OPT_DIR) | (1u << OPT_SEED) | (1u << OPT_TICK_MS) | (1u << OPT_MSG_US) | (1u << OPT_ARENA_MIB) },
	{ "query", CMD_SIMPLE, 1u << OPT_DIR }, { "reveal", CMD_SIMPLE, 1u << OPT_DIR },
	{ "mutate", CMD_SIMPLE, 1u << OPT_DIR }, { "mark", CMD_SIMPLE, 1u << OPT_DIR },
	{ "stop", CMD_SIMPLE, 1u << OPT_DIR },
	{ "arm", CMD_ARM, (1u << OPT_DIR) | (1u << OPT_MS) },
	{ "rand", CMD_RAND, (1u << OPT_DIR) | (1u << OPT_BYTES) },
	{ "poke", CMD_POKE, (1u << OPT_DIR) | (1u << OPT_PAGE) | (1u << OPT_VALUE) },
	{ "peek", CMD_PEEK, (1u << OPT_DIR) | (1u << OPT_PAGE) | (1u << OPT_LEN) },
	{ "files-write", CMD_FILES_WRITE,
	    (1u << OPT_DIR) | (1u << OPT_ROOT) | (1u << OPT_WHICH) | (1u << OPT_SEED) },
	{ "files-mutate", CMD_FILES_MUTATE, (1u << OPT_DIR) | (1u << OPT_ROOT) },
	{ "files-hash", CMD_FILES_HASH, (1u << OPT_DIR) | (1u << OPT_ROOT) },
};

int main(int argc, char **argv)
{
	const char *cmd, *dir = NULL, *root = NULL, *which = NULL, *hex = NULL, *value = NULL;
	uint64_t num[OPT_WHICH + 1] = { [OPT_TICK_MS] = 10, [OPT_MSG_US] = 1000, [OPT_ARENA_MIB] = 16 };
	uint8_t seed[32];
	struct cfg cfg;
	char request[REQ_MAX + 1], err[1024], reply[REPLY_CAP];
	unsigned have = 0, options = 0;
	enum command_kind command = CMD_UNKNOWN;

	if (clock_init(err, sizeof(err)))
		return print_local_error("%s", err);
	if (argc < 2)
		return print_local_error("missing command");
	cmd = argv[1];
	for (size_t i = 0; i < sizeof(command_defs) / sizeof(command_defs[0]); i++)
		if (!strcmp(cmd, command_defs[i].name)) {
			command = command_defs[i].kind;
			options = command_defs[i].options;
			break;
		}
	if (command != CMD_UNKNOWN) {
		for (int i = 2; i < argc; i += 2) {
			const char *opt = argv[i], *val;
			const struct option_def *def;
			int optid = -1;

			if (i + 1 == argc)
				return print_local_error("missing value for %s", opt);
			val = argv[i + 1];
			for (size_t j = 0; j < sizeof(option_defs) / sizeof(option_defs[0]); j++)
				if (!strcmp(opt, option_defs[j].name)) {
					optid = (int)j;
					break;
				}
			if (optid < 0 || !(options & (1u << optid)))
				return unknown_option(opt);
			def = &option_defs[optid];
			if (def->numeric) {
				if (parse_num(val, def->min, def->max, &num[optid]))
					return print_local_error("bad %s", opt);
				have |= 1u << optid;
			} else if (optid == OPT_DIR) {
				dir = val;
			} else if (optid == OPT_SEED) {
				if (command == CMD_START) {
					if (parse_hex(seed, sizeof(seed), val))
						return print_local_error("bad --seed");
					have |= 1u << optid;
				} else {
					hex = val;
				}
			} else if (optid == OPT_VALUE) {
				value = val;
			} else if (optid == OPT_ROOT) {
				root = val;
			} else if (optid == OPT_WHICH) {
				which = val;
			}
		}
		if (!dir)
			return print_local_error("missing --dir");
		if (command == CMD_START) {
			memset(&cfg, 0, sizeof(cfg));
			snprintf(cfg.dir, sizeof(cfg.dir), "%s", dir);
			cfg.seeded = !!(have & (1u << OPT_SEED));
			memcpy(cfg.seed, seed, sizeof(seed));
			cfg.tick_ms = num[OPT_TICK_MS];
			cfg.msg_us = num[OPT_MSG_US];
			cfg.arena_mib = num[OPT_ARENA_MIB];
			return start_command(&cfg);
		}
		if (command == CMD_SIMPLE)
			snprintf(request, sizeof(request), "%s", cmd);
		else if (command == CMD_ARM) {
			if (!(have & (1u << OPT_MS)))
				return print_local_error("missing --ms");
			snprintf(request, sizeof(request), "arm %" PRIu64, num[OPT_MS]);
		} else if (command == CMD_RAND) {
			if (!(have & (1u << OPT_BYTES)))
				return print_local_error("missing --bytes");
			snprintf(request, sizeof(request), "rand %" PRIu64, num[OPT_BYTES]);
		} else if (command == CMD_POKE || command == CMD_PEEK) {
			if (!(have & (1u << OPT_PAGE)))
				return print_local_error("missing --page");
			if (command == CMD_POKE) {
				uint8_t tmp[4096];
				size_t got;

				if (!value)
					return print_local_error("missing --value");
				if (strlen(value) > 2 * ARENA_PAGE)
					return print_local_error("--value is longer than 4096 bytes");
				if (parse_hex_var(tmp, sizeof(tmp), value, &got))
					return print_local_error("bad --value");
				if (snprintf(request, sizeof(request), "poke %" PRIu64 " %s", num[OPT_PAGE], value) >= (int)sizeof(request))
					return print_local_error("request too long");
			} else {
				if (!(have & (1u << OPT_LEN)))
					return print_local_error("missing --len");
				snprintf(request, sizeof(request), "peek %" PRIu64 " %" PRIu64, num[OPT_PAGE], num[OPT_LEN]);
			}
			return transact(dir, request);
		}
		if (command == CMD_SIMPLE || command == CMD_ARM || command == CMD_RAND)
			return transact(dir, request);
		if (command == CMD_FILES_WRITE) {
			uint64_t written = 0, total = 0;

			if (!root)
				return print_local_error("missing --root");
			if (!which)
				return print_local_error("missing --which");
			if (strcmp(which, "pre") && strcmp(which, "dirty") && strcmp(which, "post") && strcmp(which, "tree"))
				return print_local_error("bad --which");
			if (!hex)
				return print_local_error("missing --seed");
			if (parse_hex(seed, sizeof(seed), hex))
				return print_local_error("bad --seed");
			if (files_write(root, which, seed, &written, &total, err, sizeof(err)))
				return print_local_error("%s", err);
			printf("{\"ok\": true, \"written\": %" PRIu64 ", \"bytes\": %" PRIu64 "}\n", written, total);
			return 0;
		}
		if (command == CMD_FILES_MUTATE) {
			int post_written;

			if (!root)
				return print_local_error("missing --root");
			if (files_mutate(root, &post_written, err, sizeof(err)))
				return print_local_error("%s", err);
			printf("{\"ok\": true, \"changed\": [\"pre.bin\", \"tree/f007\"%s]}\n",
			    post_written ? ", \"post.bin\"" : "");
			return 0;
		}
		if (command == CMD_FILES_HASH) {
			if (!root)
				return print_local_error("missing --root");
			if (files_hash(root, reply, sizeof(reply), err, sizeof(err)))
				return print_local_error("%s", err);
			printf("%s", reply);
			return 0;
		}
	}
	return print_local_error("unknown command");
}
