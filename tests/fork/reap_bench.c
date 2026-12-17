// SPDX-License-Identifier: GPL-2.0-only
/*
 * reap_bench: paired host-local measurements of synchronous worker teardown.
 * Each worker is freshly forked, touches 64 MiB of private anonymous memory,
 * reports readiness, and is then either SIGKILLed through its own pidfd or
 * asked over a pipe to _exit.  The measured discard interval starts before
 * the request and ends only after waitpid returns the worker's exact PID and
 * the parent's pidfd and pipe descriptors are closed.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MEMORY_MIB 64L
#define MEMORY_BYTES ((size_t)MEMORY_MIB * 1024U * 1024U)
#define MAX_PAIRS 32
#define READY_TIMEOUT_NS 1000000000LL
#define DISCARD_TIMEOUT_NS 1000000000LL
#define CLEANUP_TIMEOUT_NS 1000000000LL
#define READY_BYTE 'R'
#define EXIT_BYTE 'X'
#define ERR_SIZE 256

typedef char errbuf[ERR_SIZE];

enum reap_mode {
	MODE_PIDFD = 0,
	MODE_COOP = 1,
};

struct measurement {
	int pair;
	int sequence;
	enum reap_mode mode;
	pid_t pid;
	pid_t wait_pid;
	int status_raw;
	long long spawn_mono_ns;
	long long ready_mono_ns;
	long long request_mono_ns;
	long long wait_mono_ns;
	long long closed_mono_ns;
	long long ready_ns;
	long long waitpid_ns;
	long long closure_ns;
	long long discard_ns;
	long child_rss_kb;
	long parent_rss_kb;
	long combined_rss_kb;
};

struct worker {
	pid_t pid;
	int pidfd;
	int cmd_write;
	int ready_read;
	bool reaped;
	int status;
	pid_t wait_pid;
};

struct mode_summary {
	int count;
	long long ready_total_ns;
	long long discard_total_ns;
	long long max_ready_ns;
	long long max_discard_ns;
};

static void err_vcat(errbuf err, const char *fmt, va_list ap)
{
	size_t len = strlen(err);

	if (len >= ERR_SIZE - 1)
		return;
	vsnprintf(err + len, ERR_SIZE - len, fmt, ap);
}

static void err_cat(errbuf err, const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	err_vcat(err, fmt, ap);
	va_end(ap);
}

static void err_set(errbuf err, const char *fmt, ...)
{
	va_list ap;

	err[0] = '\0';
	va_start(ap, fmt);
	err_vcat(err, fmt, ap);
	va_end(ap);
}

static int mono_ns(long long *out, errbuf err)
{
	struct timespec ts;

	if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
		err_set(err, "clock_gettime(CLOCK_MONOTONIC): %s", strerror(errno));
		return -1;
	}
	*out = (long long)ts.tv_sec * 1000000000LL + ts.tv_nsec;
	return 0;
}

static int pidfd_open_wrap(pid_t pid)
{
#if defined(SYS_pidfd_open)
	return (int)syscall(SYS_pidfd_open, pid, 0U);
#elif defined(__NR_pidfd_open)
	return (int)syscall(__NR_pidfd_open, pid, 0U);
#else
	errno = ENOSYS;
	return -1;
#endif
}

static int pidfd_send_signal_wrap(int pidfd, int sig)
{
#if defined(SYS_pidfd_send_signal)
	return (int)syscall(SYS_pidfd_send_signal, pidfd, sig, NULL, 0U);
#elif defined(__NR_pidfd_send_signal)
	return (int)syscall(__NR_pidfd_send_signal, pidfd, sig, NULL, 0U);
#else
	errno = ENOSYS;
	return -1;
#endif
}

static int close_fd(int *fd)
{
	int rc, saved;

	if (*fd < 0)
		return 0;
	rc = close(*fd);
	saved = errno;
	*fd = -1;
	return rc == 0 ? 0 : saved;
}

static int close_worker_fds(struct worker *w)
{
	int first = 0, e;

	e = close_fd(&w->cmd_write);
	if (e && !first)
		first = e;
	e = close_fd(&w->ready_read);
	if (e && !first)
		first = e;
	e = close_fd(&w->pidfd);
	if (e && !first)
		first = e;
	return first;
}

static void worker_init(struct worker *w)
{
	w->pid = -1;
	w->pidfd = -1;
	w->cmd_write = -1;
	w->ready_read = -1;
	w->reaped = false;
	w->status = -1;
	w->wait_pid = -1;
}

static int remaining_ms(long long deadline, long long now)
{
	long long left = deadline - now;
	long long ms;

	if (left <= 0)
		return 0;
	ms = (left + 999999LL) / 1000000LL;
	return ms > INT_MAX ? INT_MAX : (int)ms;
}

static _Noreturn void child_main(int cmd_read, int ready_write, size_t page_size)
{
	unsigned char *base;
	volatile unsigned char *mem;
	char token;
	ssize_t n;

	base = mmap(NULL, MEMORY_BYTES, PROT_READ | PROT_WRITE,
		    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (base == MAP_FAILED)
		_exit(120);
	mem = (volatile unsigned char *)base;
	for (size_t off = 0; off < MEMORY_BYTES; off += page_size)
		mem[off] = (unsigned char)(off / page_size % 255U + 1U);
	mem[MEMORY_BYTES - 1] = 1;

	for (;;) {
		n = write(ready_write, &(char){READY_BYTE}, 1);
		if (n == 1)
			break;
		if (n < 0 && errno == EINTR)
			continue;
		_exit(121);
	}

	for (;;) {
		n = read(cmd_read, &token, 1);
		if (n == 1) {
			if (token == EXIT_BYTE)
				_exit(0);
			_exit(122);
		}
		if (n == 0)
			_exit(123);
		if (n < 0 && errno == EINTR)
			continue;
		_exit(124);
	}
}

static int spawn_worker(struct worker *w, size_t page_size, errbuf err)
{
	int cmd[2] = {-1, -1};
	int ready[2] = {-1, -1};
	pid_t pid;
	int first_close_error = 0;

	if (pipe(cmd) != 0) {
		err_set(err, "pipe(command): %s", strerror(errno));
		return -1;
	}
	if (pipe(ready) != 0) {
		err_set(err, "pipe(ready): %s", strerror(errno));
		close_fd(&cmd[0]);
		close_fd(&cmd[1]);
		return -1;
	}

	pid = fork();
	if (pid < 0) {
		err_set(err, "fork: %s", strerror(errno));
		close_fd(&cmd[0]);
		close_fd(&cmd[1]);
		close_fd(&ready[0]);
		close_fd(&ready[1]);
		return -1;
	}
	if (pid == 0) {
		int child_close_failed = 0;

		if (close(cmd[1]) != 0)
			child_close_failed = 1;
		if (close(ready[0]) != 0)
			child_close_failed = 1;
		if (child_close_failed)
			_exit(119);
		child_main(cmd[0], ready[1], page_size);
	}

	w->pid = pid;
	w->cmd_write = cmd[1];
	w->ready_read = ready[0];

	if (close(cmd[0]) != 0 && !first_close_error)
		first_close_error = errno;
	if (close(ready[1]) != 0 && !first_close_error)
		first_close_error = errno;
	if (first_close_error) {
		err_set(err, "close child pipe end: %s", strerror(first_close_error));
		return -1;
	}

	w->pidfd = pidfd_open_wrap(pid);
	if (w->pidfd < 0) {
		err_set(err, "pidfd_open(%ld): %s", (long)pid, strerror(errno));
		return -1;
	}
	return 0;
}

static int wait_ready(struct worker *w, long long deadline, long long *ready_mono, errbuf err)
{
	struct pollfd pfd;
	long long now;
	int timeout, rc;

	for (;;) {
		if (mono_ns(&now, err) != 0)
			return -1;
		timeout = remaining_ms(deadline, now);
		if (timeout == 0) {
			err_set(err, "worker %ld did not become ready within 1 s", (long)w->pid);
			return -1;
		}
		pfd.fd = w->ready_read;
		pfd.events = POLLIN;
		pfd.revents = 0;
		rc = poll(&pfd, 1, timeout);
		if (rc < 0) {
			if (errno == EINTR)
				continue;
			err_set(err, "poll(ready): %s", strerror(errno));
			return -1;
		}
		if (rc == 0)
			continue;
		for (;;) {
			char token;
			ssize_t n = read(w->ready_read, &token, 1);

			if (n == 1) {
				if (token != READY_BYTE) {
					err_set(err, "worker %ld sent byte 0x%02x instead of readiness",
						(long)w->pid, (unsigned char)token);
					return -1;
				}
				if (mono_ns(ready_mono, err) != 0)
					return -1;
				return 0;
			}
			if (n == 0) {
				err_set(err, "worker %ld exited before readiness", (long)w->pid);
				return -1;
			}
			if (n < 0 && errno == EINTR)
				continue;
			err_set(err, "read(readiness): %s", strerror(errno));
			return -1;
		}
	}
}

static int wait_child_until(struct worker *w, long long deadline, bool use_pidfd,
			    long long *wait_mono, errbuf err)
{
	long long now;
	int timeout, rc;

	for (;;) {
		pid_t r = waitpid(w->pid, &w->status, WNOHANG);

		if (r == w->pid) {
			w->reaped = true;
			w->wait_pid = r;
			if (mono_ns(wait_mono, err) != 0)
				return -1;
			return 0;
		}
		if (r < 0 && errno != EINTR) {
			err_set(err, "waitpid(%ld): %s", (long)w->pid, strerror(errno));
			return -1;
		}
		if (mono_ns(&now, err) != 0)
			return -1;
		timeout = remaining_ms(deadline, now);
		if (timeout == 0) {
			err_set(err, "timed out waiting for worker %ld", (long)w->pid);
			return -1;
		}
		if (use_pidfd) {
			struct pollfd pfd = {
				.fd = w->pidfd,
				.events = POLLIN,
				.revents = 0,
			};

			rc = poll(&pfd, 1, timeout);
		} else {
			if (timeout > 10)
				timeout = 10;
			rc = poll(NULL, 0, timeout);
		}
		if (rc < 0 && errno != EINTR) {
			err_set(err, "poll(worker %ld): %s", (long)w->pid, strerror(errno));
			return -1;
		}
	}
}

static int cleanup_worker(struct worker *w, errbuf err)
{
	errbuf wait_err;
	long long now, deadline, ignored;
	int e;

	err[0] = '\0';
	if (!w->reaped && w->pid > 0) {
		if (w->pidfd >= 0) {
			if (pidfd_send_signal_wrap(w->pidfd, SIGKILL) != 0 && errno != ESRCH)
				err_cat(err, "cleanup pidfd SIGKILL of %ld: %s", (long)w->pid, strerror(errno));
		} else if (kill(w->pid, SIGKILL) != 0 && errno != ESRCH) {
			err_cat(err, "cleanup SIGKILL of %ld: %s", (long)w->pid, strerror(errno));
		}
		if (mono_ns(&now, wait_err) == 0) {
			deadline = now + CLEANUP_TIMEOUT_NS;
			if (wait_child_until(w, deadline, w->pidfd >= 0, &ignored, wait_err) != 0) {
				if (err[0])
					err_cat(err, "; ");
				err_cat(err, "cleanup wait: %s", wait_err);
			}
		} else if (!err[0]) {
			err_cat(err, "cleanup clock: %s", wait_err);
		}
	}
	e = close_worker_fds(w);
	if (e) {
		if (err[0])
			err_cat(err, "; ");
		err_cat(err, "cleanup close: %s", strerror(e));
	}
	return err[0] ? -1 : 0;
}

static int read_resident_kb(pid_t pid, long page_size, long *out, errbuf err)
{
	char path[64];
	unsigned long total, resident;
	FILE *f;
	int scanned, close_rc, path_len;

	path_len = snprintf(path, sizeof(path), "/proc/%ld/statm", (long)pid);
	if (path_len < 0 || (size_t)path_len >= sizeof(path)) {
		err_set(err, "pid %ld: statm path does not fit", (long)pid);
		return -1;
	}
	f = fopen(path, "r");
	if (!f) {
		err_set(err, "open %s: %s", path, strerror(errno));
		return -1;
	}
	scanned = fscanf(f, "%lu %lu", &total, &resident);
	close_rc = fclose(f);
	if (scanned != 2) {
		err_set(err, "%s: expected at least two statm fields", path);
		return -1;
	}
	if (close_rc != 0) {
		err_set(err, "close %s: %s", path, strerror(errno));
		return -1;
	}
	*out = (long)((unsigned long long)resident * (unsigned long long)page_size / 1024U);
	return 0;
}

static int write_exit_command(struct worker *w, errbuf err)
{
	for (;;) {
		ssize_t n = write(w->cmd_write, &(char){EXIT_BYTE}, 1);

		if (n == 1)
			return 0;
		if (n < 0 && errno == EINTR)
			continue;
		if (n == 0)
			err_set(err, "write(exit command) returned zero");
		else
			err_set(err, "write(exit command): %s", strerror(errno));
		return -1;
	}
}

static int run_measurement(enum reap_mode mode, int pair, int sequence,
			   size_t page_size, struct measurement *m, errbuf err)
{
	struct worker w;
	errbuf cleanup_err;
	long long deadline;
	int close_error;

	worker_init(&w);
	memset(m, 0, sizeof(*m));
	m->pair = pair;
	m->sequence = sequence;
	m->mode = mode;

	if (mono_ns(&m->spawn_mono_ns, err) != 0)
		return -1;
	if (spawn_worker(&w, page_size, err) != 0)
		goto fail;
	deadline = m->spawn_mono_ns + READY_TIMEOUT_NS;
	if (wait_ready(&w, deadline, &m->ready_mono_ns, err) != 0)
		goto fail;
	if (read_resident_kb(w.pid, (long)page_size, &m->child_rss_kb, err) != 0)
		goto fail;
	if (read_resident_kb(getpid(), (long)page_size, &m->parent_rss_kb, err) != 0)
		goto fail;
	m->pid = w.pid;
	m->combined_rss_kb = m->child_rss_kb + m->parent_rss_kb;

	if (mono_ns(&m->request_mono_ns, err) != 0)
		goto fail;
	if (mode == MODE_PIDFD) {
		if (pidfd_send_signal_wrap(w.pidfd, SIGKILL) != 0) {
			err_set(err, "pidfd_send_signal(%ld, SIGKILL): %s", (long)w.pid, strerror(errno));
			goto fail;
		}
	} else if (write_exit_command(&w, err) != 0) {
		goto fail;
	}

	deadline = m->request_mono_ns + DISCARD_TIMEOUT_NS;
	if (wait_child_until(&w, deadline, true, &m->wait_mono_ns, err) != 0)
		goto fail;
	m->wait_pid = w.wait_pid;
	m->status_raw = w.status;

	close_error = close_worker_fds(&w);
	if (close_error) {
		err_set(err, "close worker descriptors: %s", strerror(close_error));
		goto fail;
	}
	if (mono_ns(&m->closed_mono_ns, err) != 0)
		goto fail;

	m->ready_ns = m->ready_mono_ns - m->spawn_mono_ns;
	m->waitpid_ns = m->wait_mono_ns - m->request_mono_ns;
	m->closure_ns = m->closed_mono_ns - m->wait_mono_ns;
	m->discard_ns = m->closed_mono_ns - m->request_mono_ns;
	return 0;

fail:
	if (cleanup_worker(&w, cleanup_err) != 0) {
		if (err[0])
			err_cat(err, "; ");
		err_cat(err, "%s", cleanup_err);
	}
	return -1;
}

static const char *mode_name(enum reap_mode mode)
{
	return mode == MODE_PIDFD ? "pidfd" : "cooperative";
}

static void update_summary(struct mode_summary *s, const struct measurement *m)
{
	s->count++;
	s->ready_total_ns += m->ready_ns;
	s->discard_total_ns += m->discard_ns;
	if (m->ready_ns > s->max_ready_ns)
		s->max_ready_ns = m->ready_ns;
	if (m->discard_ns > s->max_discard_ns)
		s->max_discard_ns = m->discard_ns;
}

static void print_mode_summary(const struct mode_summary *s)
{
	printf("{\"count\":%d,\"max_ready_ns\":%lld,\"mean_ready_ns\":%lld,"
	       "\"max_discard_ns\":%lld,\"mean_discard_ns\":%lld}",
	       s->count, s->max_ready_ns, s->ready_total_ns / s->count,
	       s->max_discard_ns, s->discard_total_ns / s->count);
}

static void print_measurement(const struct measurement *m)
{
	const char *kind = "other";
	bool exited = WIFEXITED(m->status_raw);
	bool signaled = WIFSIGNALED(m->status_raw);

	if (exited)
		kind = "exited";
	else if (signaled)
		kind = "signaled";
	printf("{\"pair\":%d,\"sequence\":%d,\"mode\":\"%s\",\"pid\":%lld,"
	       "\"wait_pid\":%lld,\"status_raw\":%d,\"status_kind\":\"%s\",",
	       m->pair, m->sequence, mode_name(m->mode), (long long)m->pid,
	       (long long)m->wait_pid, m->status_raw, kind);
	if (exited)
		printf("\"exit_code\":%d,\"signal\":null,", WEXITSTATUS(m->status_raw));
	else if (signaled)
		printf("\"exit_code\":null,\"signal\":%d,", WTERMSIG(m->status_raw));
	else
		printf("\"exit_code\":null,\"signal\":null,");
	printf("\"spawn_mono_ns\":%lld,\"ready_mono_ns\":%lld,\"request_mono_ns\":%lld,"
	       "\"wait_mono_ns\":%lld,\"closed_mono_ns\":%lld,\"ready_ns\":%lld,"
	       "\"waitpid_ns\":%lld,\"closure_ns\":%lld,\"discard_ns\":%lld,"
	       "\"memory_mib\":%ld,\"child_rss_kb\":%ld,\"parent_rss_kb\":%ld,"
	       "\"combined_rss_kb\":%ld}",
	       m->spawn_mono_ns, m->ready_mono_ns, m->request_mono_ns,
	       m->wait_mono_ns, m->closed_mono_ns, m->ready_ns,
	       m->waitpid_ns, m->closure_ns, m->discard_ns,
	       MEMORY_MIB, m->child_rss_kb, m->parent_rss_kb,
	       m->combined_rss_kb);
}

static int print_report(int pairs, const struct measurement *measurements, int count)
{
	struct mode_summary summaries[2] = {{0}, {0}};
	long long max_combined_rss_kb = 0;
	int i;

	for (i = 0; i < count; i++) {
		const struct measurement *m = &measurements[i];

		update_summary(&summaries[m->mode], m);
		if (m->combined_rss_kb > max_combined_rss_kb)
			max_combined_rss_kb = m->combined_rss_kb;
	}

	printf("{\n");
	printf("  \"schema\": 1,\n");
	printf("  \"pairs\": %d,\n", pairs);
	printf("  \"memory_mib\": %ld,\n", MEMORY_MIB);
	printf("  \"measurements\": [\n");
	for (i = 0; i < count; i++) {
		if (i)
			printf(",\n");
		printf("    ");
		print_measurement(&measurements[i]);
	}
	printf("\n  ],\n");
	printf("  \"summary\": {\n");
	printf("    \"pidfd\": ");
	print_mode_summary(&summaries[MODE_PIDFD]);
	printf(",\n    \"cooperative\": ");
	print_mode_summary(&summaries[MODE_COOP]);
	printf(",\n    \"max_combined_rss_kb\": %lld\n", max_combined_rss_kb);
	printf("  }\n");
	printf("}\n");
	if (fflush(stdout) != 0 || ferror(stdout)) {
		fprintf(stderr, "write report: %s\n", strerror(errno));
		return -1;
	}
	return 0;
}

static int parse_pairs(const char *text, int *out)
{
	long value = 0;
	const unsigned char *p = (const unsigned char *)text;

	if (!*p)
		return -1;
	for (; *p; p++) {
		if (*p < '0' || *p > '9')
			return -1;
		value = value * 10 + (*p - '0');
		if (value > MAX_PAIRS)
			return -1;
	}
	if (value < 1) {
		return -1;
	}
	*out = (int)value;
	return 0;
}

static void usage(FILE *f)
{
	fprintf(f, "usage: reap_bench --pairs N\n");
	fprintf(f, "Run N paired reps (N = 1..%d); each pair uses one fresh 64 MiB worker\n", MAX_PAIRS);
	fprintf(f, "for pidfd SIGKILL teardown and one for cooperative _exit teardown in ABBA order.\n");
}

int main(int argc, char **argv)
{
	struct measurement *measurements;
	errbuf err;
	long page_size;
	int pairs, count, sequence = 0;

	if (argc == 2 && strcmp(argv[1], "--help") == 0) {
		usage(stdout);
		return 0;
	}
	if (argc != 3 || strcmp(argv[1], "--pairs") != 0 || parse_pairs(argv[2], &pairs) != 0) {
		usage(stderr);
		return 2;
	}

	page_size = sysconf(_SC_PAGESIZE);
	if (page_size <= 0) {
		fprintf(stderr, "sysconf(_SC_PAGESIZE): %s\n", strerror(errno));
		return 1;
	}
	count = pairs * 2;
	measurements = calloc((size_t)count, sizeof(*measurements));
	if (!measurements) {
		fprintf(stderr, "calloc measurements: %s\n", strerror(errno));
		return 1;
	}

	for (int pair = 0; pair < pairs; pair++) {
		enum reap_mode first = pair % 2 == 0 ? MODE_PIDFD : MODE_COOP;
		enum reap_mode second = first == MODE_PIDFD ? MODE_COOP : MODE_PIDFD;
		enum reap_mode order[2] = {first, second};

		for (int slot = 0; slot < 2; slot++) {
			if (run_measurement(order[slot], pair, sequence, (size_t)page_size,
					    &measurements[sequence], err) != 0) {
				fprintf(stderr, "pair %d %s measurement: %s\n",
					pair, mode_name(order[slot]), err);
				free(measurements);
				return 1;
			}
			sequence++;
		}
	}

	if (print_report(pairs, measurements, count) != 0) {
		free(measurements);
		return 1;
	}
	free(measurements);
	return 0;
}
