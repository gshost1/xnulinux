// SPDX-License-Identifier: MIT
/* xnu-exec-v1 (xnu_exec.h): the frames, the streams' buffers and the HELLO, as xnu-broker and xnu-agentd both use them. */
#include "xnu_exec.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/random.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/epoll.h>
#else
#include <sys/select.h>
#endif

const char *xe_prog = "xnu-exec";

void xe_log(const char *fmt, ...)
{
	va_list ap;

	fprintf(stderr, "%s: ", xe_prog);
	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
}

void xe_die(const char *fmt, ...)
{
	va_list ap;

	fprintf(stderr, "%s: ", xe_prog);
	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
	exit(1);
}

static void *xe_grow(void *p, size_t *cap, size_t need)
{
	size_t n = *cap ? *cap : 4096;

	if (need <= *cap)
		return p;
	while (n < need)
		n *= 2;
	p = realloc(p, n);
	if (!p)
		xe_die("out of memory");
	*cap = n;
	return p;
}

int64_t xe_now_ms(void)
{
	struct timespec t;

	clock_gettime(CLOCK_MONOTONIC, &t);
	return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}

int xe_wait_ms(int64_t now, int64_t at)
{
	return !at ? -1 : at <= now ? 0 : at - now > INT_MAX ? INT_MAX : (int)(at - now);
}

void xe_nonblock_cloexec(int fd)
{
	if (fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK) < 0 || fcntl(fd, F_SETFD, FD_CLOEXEC) < 0)
		xe_die("fcntl: %s", strerror(errno));
}

/* ---- a framed byte stream ---- */

void xe_link_init(struct xe_link *l, int fd)
{
	memset(l, 0, offsetof(struct xe_link, out));
	l->out_len = l->out_off = 0;
	l->fd = fd;
}

void xe_link_free(struct xe_link *l)
{
	free(l->in);
	free(l->ctl);
	xe_link_init(l, -1);
}

static void xe_header(uint8_t *h, uint8_t type, uint8_t arg, uint32_t sid, uint32_t len)
{
	xe_put32(h, len);
	h[4] = type;
	h[5] = arg;
	xe_put16(h + 6, 0);
	xe_put32(h + 8, sid);
}

/*
 * The queue holds what the stream has not taken yet, and its size follows that, not everything that ever went
 * through it: when it is full, what was written already gives its room back (the rest moves to the front), and only
 * then, if the rest still fills more than half, the queue grows. So a move is paid for by as many bytes queued since.
 */
void xe_ctl(struct xe_link *l, uint8_t type, uint8_t arg, uint32_t sid, const void *payload, uint32_t len)
{
	size_t need = XE_HDR + len;

	if (l->ctl_off == l->ctl_len)
		l->ctl_off = l->ctl_len = 0;
	if (l->ctl_len + need > l->ctl_cap) {
		if (l->ctl_off) {
			memmove(l->ctl, l->ctl + l->ctl_off, l->ctl_len - l->ctl_off);
			l->ctl_len -= l->ctl_off;
			l->ctl_off = 0;
		}
		if (2 * (l->ctl_len + need) > l->ctl_cap)
			l->ctl = xe_grow(l->ctl, &l->ctl_cap, 2 * (l->ctl_len + need));
	}
	xe_header(l->ctl + l->ctl_len, type, arg, sid, len);
	if (len)
		memcpy(l->ctl + l->ctl_len + XE_HDR, payload, len);
	l->ctl_len += need;
}

void xe_ctl32(struct xe_link *l, uint8_t type, uint8_t arg, uint32_t sid, uint32_t value)
{
	uint8_t p[4];

	xe_put32(p, value);
	xe_ctl(l, type, arg, sid, p, 4);
}

/* What a frame's header may say, whoever sent it: 0, or -1. */
static int xe_header_ok(const struct xe_frame *f, unsigned zero)
{
	int stream = f->type == XE_DATA || f->type == XE_CREDIT || f->type == XE_CLOSE;

	if (zero || f->type < XE_HELLO || f->type >= XE_TYPES || f->arg >= (stream ? XE_STREAMS : 1))
		return -1;
	switch (f->type) {
	case XE_HELLO:	return f->len == XE_HELLO_LEN && !f->sid ? 0 : -1;
	case XE_START:	return f->len > XE_START_FIXED && f->len <= XE_START_MAX ? 0 : -1;
	case XE_DATA:	return f->len && f->len <= XE_DATA_MAX ? 0 : -1;
	case XE_CLOSE:	return f->len == 0 ? 0 : -1;
	case XE_CREDIT:
	case XE_SIGNAL:	return f->len == 4 ? 0 : -1;
	default:	return f->len == 8 ? 0 : -1;	/* WINCH, EXIT */
	}
}

int xe_link_read(struct xe_link *l, xe_frame_fn fn, void *ctx)
{
	size_t off = 0;
	ssize_t n;

	l->in = xe_grow(l->in, &l->in_cap, l->in_len + 65536);
	n = read(l->fd, l->in + l->in_len, l->in_cap - l->in_len);
	if (n < 0)
		return errno == EAGAIN || errno == EINTR ? XE_OK : XE_ERR;
	if (n == 0)
		return XE_EOF;
	l->in_len += (size_t)n;
	while (l->in_len - off >= XE_HDR) {
		const uint8_t *h = l->in + off;
		struct xe_frame f = { h[4], h[5], xe_get32(h + 8), xe_get32(h), h + XE_HDR };

		if (xe_header_ok(&f, xe_get16(h + 6)))
			return XE_BAD;
		if (l->in_len - off < XE_HDR + f.len)
			break;
		if (fn(ctx, &f))
			return XE_BAD;
		off += XE_HDR + f.len;
	}
	memmove(l->in, l->in + off, l->in_len - off);
	l->in_len -= off;
	return XE_OK;
}

const char *xe_link_why(int result)
{
	return result == XE_EOF ? "the other end closed it" : result == XE_BAD ? "not a frame of xnu-exec-v1" : strerror(errno);
}

/*
 * Control frames first, wherever a frame can start: a DATA frame is made only when none waits, one at a time, and
 * finished before the next choice.
 */
int xe_link_write(struct xe_link *l, xe_data_fn next, void *ctx)
{
	for (;;) {
		const uint8_t *p;
		size_t left, *off;
		ssize_t n;

		if (l->out_off < l->out_len) {
			p = l->out + l->out_off, left = l->out_len - l->out_off, off = &l->out_off;
		} else if (l->ctl_off < l->ctl_len) {
			p = l->ctl + l->ctl_off, left = l->ctl_len - l->ctl_off, off = &l->ctl_off;
		} else {
			uint8_t stream = 0;
			uint32_t sid = 0, len = next ? next(ctx, l->out + XE_HDR, &stream, &sid) : 0;

			if (!len)
				return XE_OK;
			xe_header(l->out, XE_DATA, stream, sid, len);
			l->out_len = XE_HDR + len;
			l->out_off = 0;
			continue;
		}
		n = write(l->fd, p, left);
		if (n < 0) {
			if (errno == EINTR)
				continue;
			return errno == EAGAIN ? XE_OK : XE_ERR;
		}
		*off += (size_t)n;
	}
}

/* A START's payload as the agent can run it: the flags it knows, an argv[0], and exactly the strings it counts. */
int xe_start_ok(const uint8_t *p, uint32_t len)
{
	uint32_t argc = xe_get32(p + 16), envc = xe_get32(p + 20), strings = 0;

	if (xe_get32(p) & ~(XE_START_PTY | XE_START_WORKSPACE) || !argc || argc > len || envc > len || p[len - 1])
		return 0;
	for (uint32_t i = XE_START_FIXED; i < len; i++)
		strings += !p[i];
	/* (two strings at least, so the directory's 0 byte is not the last: argv[0] starts after it, and is not "") */
	return strings == 1 + argc + envc && p[XE_START_FIXED + strlen((const char *)p + XE_START_FIXED) + 1];
}

/* ---- a stream's bytes ---- */

void xe_stream_init(struct xe_stream *s)
{
	memset(s, 0, sizeof(*s));
	s->credit = s->window = XE_WINDOW;
}

void xe_stream_close(struct xe_stream *s)
{
	free(s->buf);
	s->buf = NULL;
	s->head = s->len = 0;
	s->eof = s->closed = 1;
}

static void xe_stream_buf(struct xe_stream *s)
{
	if (!s->buf && !(s->buf = malloc(XE_WINDOW)))
		xe_die("out of memory");
}

int xe_stream_recv(struct xe_stream *s, const uint8_t *p, uint32_t n)
{
	uint32_t tail, first;

	if (n > s->window)
		return -1;
	s->window -= n;
	if (s->closed)
		return 0;
	xe_stream_buf(s);
	tail = (s->head + s->len) % XE_WINDOW;	/* the window is never more than the room: n fits */
	first = n < XE_WINDOW - tail ? n : XE_WINDOW - tail;
	memcpy(s->buf + tail, p, first);
	memcpy(s->buf, p + first, n - first);
	s->len += n;
	return 0;
}

uint32_t xe_stream_frame(struct xe_stream *s, uint8_t *payload)
{
	uint32_t n = s->len < s->credit ? s->len : s->credit, first;

	if (n > XE_DATA_MAX)
		n = XE_DATA_MAX;
	if (!n)
		return 0;
	first = n < XE_WINDOW - s->head ? n : XE_WINDOW - s->head;
	memcpy(payload, s->buf + s->head, first);
	memcpy(payload + first, s->buf, n - first);
	s->head = (s->head + n) % XE_WINDOW;
	s->len -= n;
	s->credit -= n;
	return n;
}

ssize_t xe_stream_fill(struct xe_stream *s, int fd)
{
	uint32_t tail = (s->head + s->len) % XE_WINDOW, room = xe_stream_room(s);
	ssize_t n;

	xe_stream_buf(s);
	n = read(fd, s->buf + tail, room < XE_WINDOW - tail ? room : XE_WINDOW - tail);
	if (n > 0)
		s->len += (uint32_t)n;
	return n;
}

ssize_t xe_stream_drain(struct xe_stream *s, int fd)
{
	ssize_t n = write(fd, s->buf + s->head, s->len < XE_WINDOW - s->head ? s->len : XE_WINDOW - s->head);

	if (n > 0) {
		s->head = (s->head + (uint32_t)n) % XE_WINDOW;
		s->len -= (uint32_t)n;
	}
	return n;
}

/* ---- the channel's HELLO ---- */

void xe_hello_put(uint8_t *p, uint64_t epoch, uint64_t ack)
{
	memcpy(p, XE_MAGIC, 8);
	xe_put32(p + 8, XE_VERSION);
	xe_put64(p + 12, epoch);
	xe_put64(p + 20, ack);
}

static void xe_hello_say(struct xe_link *l, const struct xe_hello *h)
{
	uint8_t p[XE_HELLO_LEN];

	xe_hello_put(p, h->epoch, h->peer);
	xe_ctl(l, XE_HELLO, 0, 0, p, sizeof(p));
}

void xe_hello_open(struct xe_link *l, struct xe_hello *h)
{
	h->peer = 0;
	h->up = 0;
	do {
		if (getentropy(&h->epoch, sizeof(h->epoch)))
			xe_die("getentropy: %s", strerror(errno));
	} while (!h->epoch);
	xe_hello_say(l, h);
}

int xe_hello_recv(struct xe_link *l, struct xe_hello *h, const struct xe_frame *f)
{
	uint64_t epoch = xe_get64(f->data + 12);
	int fresh = epoch != h->peer;

	if (memcmp(f->data, XE_MAGIC, 8) || xe_get32(f->data + 8) != XE_VERSION || !epoch)
		return -1;
	h->peer = epoch;
	h->up = xe_get64(f->data + 20) == h->epoch;
	if (fresh || !h->up)	/* it does not know this end's epoch, or not yet that its own is known here */
		xe_hello_say(l, h);
	return fresh ? XE_PEER_NEW : 0;
}

/* ---- waiting for descriptors ---- */

static struct { unsigned char want, have, ready; } *ev;	/* by descriptor; have: what the kernel was told (epoll) */
static size_t ev_cap;
#ifdef __linux__
static int ev_fd = -1;
#endif

void xe_ev_init(void)
{
#ifdef __linux__
	ev_fd = epoll_create1(EPOLL_CLOEXEC);
	if (ev_fd < 0)
		xe_die("epoll_create1: %s", strerror(errno));
#endif
}

void xe_ev_set(int fd, int mask)
{
	size_t was = ev_cap, need = ((size_t)fd + 1) * sizeof(*ev);

	if (need > was) {
		ev = xe_grow(ev, &ev_cap, need);
		memset((char *)ev + was, 0, ev_cap - was);
	}
#ifdef __linux__
	if (ev[fd].have != mask) {
		struct epoll_event e = { .events = (mask & XE_IN ? EPOLLIN : 0) | (mask & XE_OUT ? EPOLLOUT : 0), .data.fd = fd };

		if (epoll_ctl(ev_fd, !mask ? EPOLL_CTL_DEL : ev[fd].have ? EPOLL_CTL_MOD : EPOLL_CTL_ADD, fd, &e))
			xe_die("epoll_ctl: %s", strerror(errno));
		ev[fd].have = (unsigned char)mask;
	}
#else
	if (mask && fd >= FD_SETSIZE)
		xe_die("descriptor %d is beyond what select takes", fd);
#endif
	ev[fd].want = (unsigned char)mask;
	if (!mask)
		ev[fd].ready = 0;
}

int xe_ev_ready(int fd)
{
	return fd >= 0 && (size_t)fd < ev_cap / sizeof(*ev) ? ev[fd].ready & ev[fd].want : 0;
}

void xe_ev_wait(int timeout_ms)
{
	size_t n = ev_cap / sizeof(*ev), i;

	for (i = 0; i < n; i++)
		ev[i].ready = 0;
#ifdef __linux__
	struct epoll_event got[64];
	int k = epoll_wait(ev_fd, got, 64, timeout_ms);

	if (k < 0 && errno != EINTR)
		xe_die("epoll_wait: %s", strerror(errno));
	for (i = 0; k > 0 && i < (size_t)k; i++)
		/* an end or an error is for whoever waits, to find at its next read or write (as select has it) */
		ev[got[i].data.fd].ready = (got[i].events & (EPOLLIN | EPOLLHUP | EPOLLERR) ? XE_IN : 0) |
					   (got[i].events & (EPOLLOUT | EPOLLHUP | EPOLLERR) ? XE_OUT : 0);
#else
	struct timeval tv = { timeout_ms / 1000, timeout_ms % 1000 * 1000 };
	fd_set r, w;
	int max = -1, k;

	FD_ZERO(&r);
	FD_ZERO(&w);
	for (i = 0; i < n; i++) {
		if (ev[i].want & XE_IN)
			FD_SET((int)i, &r);
		if (ev[i].want & XE_OUT)
			FD_SET((int)i, &w);
		if (ev[i].want)
			max = (int)i;
	}
	k = select(max + 1, &r, &w, NULL, timeout_ms < 0 ? NULL : &tv);
	if (k < 0 && errno != EINTR)
		xe_die("select: %s", strerror(errno));
	for (i = 0; k > 0 && (int)i <= max; i++)
		ev[i].ready = (FD_ISSET((int)i, &r) ? XE_IN : 0) | (FD_ISSET((int)i, &w) ? XE_OUT : 0);
#endif
}
