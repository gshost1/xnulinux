// SPDX-License-Identifier: GPL-2.0-only
/*
 * xnu-exec-v1's shared part (../xnu_exec.c) by itself, over socket pairs: where a control frame goes among DATA
 * frames, what a reader refuses, a stream's window and credit, and the HELLO's rounds.
 */
#include "../xnu_exec.h"
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

static int checks, failed;
#define CHECK(what, cond) do { checks++; if (cond) printf("ok    %s\n", what); else { failed++; printf("FAIL  %s (line %d)\n", what, __LINE__); } } while (0)

int xe_chan_open(const char *path) { (void)path; return -1; }

static void pair(int fd[2])
{
	if (socketpair(AF_UNIX, SOCK_STREAM, 0, fd))
		xe_die("socketpair: %s", strerror(errno));
	xe_nonblock_cloexec(fd[0]);
	xe_nonblock_cloexec(fd[1]);
}

/* ---- control frames among DATA ---- */

static unsigned made;	/* DATA frames made so far; each one's payload starts with its number */
static uint32_t endless(void *ctx, uint8_t *payload, uint8_t *stream, uint32_t *sid)
{
	(void)ctx;
	memset(payload, 0x5a, XE_DATA_MAX);
	xe_put32(payload, made++);
	*stream = XE_STDOUT;
	*sid = 7;
	return XE_DATA_MAX;
}

static struct { uint8_t type; uint32_t number; } seen[4096];
static unsigned nseen;
static int note(void *ctx, const struct xe_frame *f)
{
	(void)ctx;
	if (nseen < 4096) {
		seen[nseen].type = f->type;
		seen[nseen++].number = xe_get32(f->data);	/* a DATA frame's number, a SIGNAL's signal */
	}
	return 0;
}

static void test_priority(void)
{
	struct xe_link w, r;
	unsigned at_signal, i, signal_at = 0;
	int fd[2];

	pair(fd);
	xe_link_init(&w, fd[0]);
	xe_link_init(&r, fd[1]);
	CHECK("a writer with endless DATA writes until the stream is full", xe_link_write(&w, endless, NULL) == XE_OK && made > 0);	/* (a frame or many: a Mac's socket holds 8 KiB) */
	at_signal = made;	/* the last one made is partly written, or waits whole */
	xe_ctl32(&w, XE_SIGNAL, 0, 7, 9);
	while (!signal_at) {	/* the reader takes what there is, the writer goes on */
		if (xe_link_read(&r, note, NULL) != XE_OK)
			break;
		for (i = 0; i < nseen; i++)
			if (seen[i].type == XE_SIGNAL)
				signal_at = i;
		if (!signal_at && xe_link_write(&w, endless, NULL) != XE_OK)
			break;
	}
	CHECK("the control frame is read right after the DATA frame that was being written when it was queued, before any made later",
	      signal_at == at_signal && seen[signal_at - 1].type == XE_DATA && seen[signal_at - 1].number == at_signal - 1);
	for (i = 0; i < signal_at && seen[i].type == XE_DATA && seen[i].number == i; i++)
		;
	CHECK("... and every DATA frame before it came whole and in order", i == signal_at);
	at_signal = made;
	xe_ctl32(&w, XE_SIGNAL, 0, 7, 2);
	xe_ctl32(&w, XE_SIGNAL, 0, 7, 15);
	nseen = 0;
	for (signal_at = 4096; signal_at + 1 >= nseen;) {	/* until both are read */
		if (xe_link_write(&w, endless, NULL) != XE_OK || xe_link_read(&r, note, NULL) != XE_OK)
			break;
		for (i = 0; i < nseen && seen[i].type == XE_DATA; i++)
			;
		signal_at = i;
	}
	CHECK("two control frames queued together go out together, in order, before any DATA frame made after them",
	      signal_at + 1 < nseen && seen[signal_at].type == XE_SIGNAL && seen[signal_at].number == 2 && seen[signal_at + 1].type == XE_SIGNAL &&
	      seen[signal_at + 1].number == 15 && (!signal_at || seen[signal_at - 1].number == at_signal - 1));
	xe_link_free(&w); xe_link_free(&r);
	close(fd[0]); close(fd[1]);
}

static struct xe_frame got;
static uint8_t got_data[64];
static unsigned ngot;
static int reads(const uint8_t *bytes, size_t n);

/* ---- the control queue's size ---- */

static void test_queue(void)
{
	enum { BURST = 1 << 16, STEADY = 200000 };	/* frames of 16 bytes: a megabyte that waits, then 3 MB through it */
	struct xe_link w;
	uint8_t frame[XE_HDR + 4];
	size_t cap = 0;
	uint32_t i, read_next = 0, bad = 0;
	int fd[2];

	pair(fd);
	xe_link_init(&w, fd[0]);
	for (i = 0; i < BURST; i++)	/* far more than the stream takes at once: most of it stays queued */
		xe_ctl32(&w, XE_SIGNAL, 0, i, 1);
	for (; i < BURST + STEADY && !bad; i++) {	/* from here the stream takes a frame for each one queued */
		if (xe_link_write(&w, NULL, NULL) != XE_OK || read(fd[1], frame, sizeof(frame)) != sizeof(frame) || xe_get32(frame + 8) != read_next++)
			bad = 1;
		xe_ctl32(&w, XE_SIGNAL, 0, i, 1);
		if (i == BURST + 1000)
			cap = w.ctl_cap;
	}
	CHECK("a queue that is never empty, with as much taken as is put in, does not grow", !bad && cap && w.ctl_cap == cap && cap < 16 * (size_t)STEADY);
	while (!bad && read_next < i) {	/* and what comes out of it is every frame, in order */
		if (xe_link_write(&w, NULL, NULL) != XE_OK)
			bad = 1;
		while (!bad && read(fd[1], frame, sizeof(frame)) == sizeof(frame))
			bad = xe_get32(frame + 8) != read_next++;
	}
	CHECK("... and every frame comes out of it once, in order", !bad && read_next == i && !xe_link_queued(&w));
	xe_link_free(&w);
	close(fd[0]); close(fd[1]);
}

/* ---- the bytes on the wire ---- */

static void test_wire(void)
{
	/* HELLO, epoch 0x1122334455667788, ack 0x99aabbccddeeff00 */
	static const uint8_t hello[] = {
		0x1c, 0, 0, 0, 0x01, 0, 0, 0, 0, 0, 0, 0,
		'X', 'N', 'U', 'E', 'X', 'E', 'C', '1', 0x01, 0, 0, 0,
		0x88, 0x77, 0x66, 0x55, 0x44, 0x33, 0x22, 0x11, 0x00, 0xff, 0xee, 0xdd, 0xcc, 0xbb, 0xaa, 0x99,
	};
	/* START of session 0x01020304: a terminal of 24 rows and 80 columns, the workspace, 5000 ms, in /tmp: /bin/echo hi, A=b */
	static const uint8_t start[] = {
		0x2e, 0, 0, 0, 0x02, 0, 0, 0, 0x04, 0x03, 0x02, 0x01,
		0x03, 0, 0, 0, 0x88, 0x13, 0, 0, 24, 0, 80, 0, 0, 0, 0, 0, 0x02, 0, 0, 0, 0x01, 0, 0, 0,
		'/', 't', 'm', 'p', 0, '/', 'b', 'i', 'n', '/', 'e', 'c', 'h', 'o', 0, 'h', 'i', 0, 'A', '=', 'b', 0,
	};
	uint8_t p[64], wire[128];
	struct xe_link w;
	int fd[2];

	pair(fd);
	xe_link_init(&w, fd[0]);
	xe_hello_put(p, 0x1122334455667788ull, 0x99aabbccddeeff00ull);
	xe_ctl(&w, XE_HELLO, 0, 0, p, XE_HELLO_LEN);
	CHECK("a HELLO is these 40 bytes: little-endian, the header's 12 and the payload's 28",
	      xe_link_write(&w, NULL, NULL) == XE_OK && read(fd[1], wire, sizeof(wire)) == sizeof(hello) && !memcmp(wire, hello, sizeof(hello)));
	xe_put32(p, XE_START_PTY | XE_START_WORKSPACE); xe_put32(p + 4, 5000);
	xe_put16(p + 8, 24); xe_put16(p + 10, 80); xe_put16(p + 12, 0); xe_put16(p + 14, 0);
	xe_put32(p + 16, 2); xe_put32(p + 20, 1);
	memcpy(p + XE_START_FIXED, "/tmp\0/bin/echo\0hi\0A=b", 22);
	xe_ctl(&w, XE_START, 0, 0x01020304, p, XE_START_FIXED + 22);
	CHECK("a START is these 58 bytes: the flags, the time limit, the terminal's size, the counts, the strings",
	      xe_link_write(&w, NULL, NULL) == XE_OK && read(fd[1], wire, sizeof(wire)) == sizeof(start) && !memcmp(wire, start, sizeof(start)));
	ngot = 0;
	CHECK("... and read back they are that START", reads(start, sizeof(start)) == XE_OK && ngot == 1 && got.type == XE_START &&
	      got.sid == 0x01020304 && got.len == 46 && xe_get32(got_data) == 3 && xe_get32(got_data + 4) == 5000 && xe_get16(got_data + 8) == 24 &&
	      xe_get16(got_data + 10) == 80 && xe_get32(got_data + 16) == 2 && xe_get32(got_data + 20) == 1 && xe_start_ok(start + XE_HDR, 46));
	xe_link_free(&w);
	close(fd[0]); close(fd[1]);
}

/* ---- what a reader takes ---- */

static int keep(void *ctx, const struct xe_frame *f)
{
	(void)ctx;
	got = *f;
	memcpy(got_data, f->data, f->len < sizeof(got_data) ? f->len : sizeof(got_data));
	ngot++;
	return 0;
}

static int reads(const uint8_t *bytes, size_t n)	/* what a reader makes of these bytes: xe_link_read's result */
{
	struct xe_link r;
	int fd[2], res;

	pair(fd);
	xe_link_init(&r, fd[1]);
	if (write(fd[0], bytes, n) != (ssize_t)n)
		xe_die("write");
	res = xe_link_read(&r, keep, NULL);
	xe_link_free(&r);
	close(fd[0]); close(fd[1]);
	return res;
}

static void test_reader(void)
{
	uint8_t f[XE_HDR + 8] = { 0 };
	struct xe_link r;
	unsigned i;
	int fd[2];

	xe_put32(f, 8); f[4] = XE_WINCH; xe_put32(f + 8, 3); xe_put16(f + XE_HDR, 50); xe_put16(f + XE_HDR + 2, 132);
	pair(fd);
	xe_link_init(&r, fd[1]);
	ngot = 0;
	for (i = 0; i < sizeof(f); i++) {	/* a byte at a time */
		if (write(fd[0], f + i, 1) != 1 || xe_link_read(&r, keep, NULL) != XE_OK)
			break;
		if (i < sizeof(f) - 1 && ngot)
			break;
	}
	CHECK("a frame that comes a byte at a time is one frame, when its last byte is there",
	      i == sizeof(f) && ngot == 1 && got.type == XE_WINCH && got.sid == 3 && got.len == 8 && xe_get16(got_data) == 50 && xe_get16(got_data + 2) == 132);
	close(fd[0]);
	CHECK("the other end's close is the end of the stream", xe_link_read(&r, keep, NULL) == XE_EOF);
	xe_link_free(&r);
	close(fd[1]);

	CHECK("a whole frame in one read", (ngot = 0, reads(f, sizeof(f)) == XE_OK && ngot == 1));
	f[6] = 1;
	CHECK("a header whose reserved bytes are not 0 is refused", reads(f, sizeof(f)) == XE_BAD);
	f[6] = 0; f[4] = XE_TYPES;
	CHECK("an unknown type is refused", reads(f, sizeof(f)) == XE_BAD);
	f[4] = 0;
	CHECK("type 0 is refused", reads(f, sizeof(f)) == XE_BAD);
	f[4] = XE_WINCH; f[5] = 1;
	CHECK("a stream on a frame that has none is refused", reads(f, sizeof(f)) == XE_BAD);
	f[5] = 0; xe_put32(f, 7);
	CHECK("a WINCH of another length is refused", reads(f, sizeof(f)) == XE_BAD);
	xe_put32(f, XE_DATA_MAX + 1); f[4] = XE_DATA; f[5] = XE_STDOUT;
	CHECK("a DATA longer than XE_DATA_MAX is refused at its header", reads(f, XE_HDR) == XE_BAD);
	xe_put32(f, 0);
	CHECK("an empty DATA is refused", reads(f, XE_HDR) == XE_BAD);
	f[5] = XE_STREAMS; xe_put32(f, 1);
	CHECK("a DATA of no stream is refused", reads(f, XE_HDR + 1) == XE_BAD);
	f[4] = XE_START; f[5] = 0; xe_put32(f, XE_START_MAX + 1);
	CHECK("a START longer than the limit is refused at its header", reads(f, XE_HDR) == XE_BAD);
}

/* ---- a stream ---- */

static void test_stream(void)
{
	static uint8_t src[XE_WINDOW], dst[XE_DATA_MAX];
	struct xe_stream s;
	uint32_t in = 0, out = 0, n, i, bad = 0, step = 1;

	for (i = 0; i < XE_WINDOW; i++)
		src[i] = (uint8_t)(i * 31 + (i >> 7));
	xe_stream_init(&s);
	CHECK("a stream takes a whole window", xe_stream_recv(&s, src, XE_WINDOW) == 0 && s.len == XE_WINDOW && s.window == 0);
	CHECK("... and not a byte more", xe_stream_recv(&s, src, 1) == -1);
	n = xe_stream_frame(&s, dst);
	CHECK("a frame is XE_DATA_MAX bytes at most", n == XE_DATA_MAX && !memcmp(dst, src, n) && s.credit == XE_WINDOW - n);
	s.credit = 5;
	CHECK("... and never beyond the credit", xe_stream_frame(&s, dst) == 5 && xe_stream_frame(&s, dst) == 0);
	xe_stream_close(&s);
	s.window = 10;
	CHECK("a closed stream drops what comes, within its window", xe_stream_recv(&s, src, 10) == 0 && s.len == 0 && xe_stream_recv(&s, src, 1) == -1);

	xe_stream_init(&s);	/* bytes through the ring in pieces of changing sizes, around its end many times */
	while (out < 20 * XE_WINDOW && !bad) {
		n = step % 9001 + 1; step = step * 7 + 3;
		if (n > s.window)
			n = s.window;
		for (i = 0; i < n; i++)
			src[i] = (uint8_t)((in + i) * 131 >> 3);
		if (xe_stream_recv(&s, src, n))
			bad = 1;
		in += n;
		s.credit = step % 5000;
		n = xe_stream_frame(&s, dst);
		for (i = 0; i < n; i++)
			bad |= dst[i] != (uint8_t)((out + i) * 131 >> 3);
		out += n;
		s.window += n;
	}
	CHECK("bytes come out of a stream as they went in, around the ring's end", !bad && out >= 20 * XE_WINDOW);
	xe_stream_close(&s);
}

/* ---- HELLO ---- */

struct end { struct xe_link l; struct xe_hello h; int fresh, said; };
static int end_frame(void *ctx, const struct xe_frame *f)
{
	struct end *e = ctx;
	int r;

	if (f->type != XE_HELLO)
		return -1;
	r = xe_hello_recv(&e->l, &e->h, f);
	if (r == XE_PEER_NEW)
		e->fresh++;
	return r < 0 ? -1 : 0;
}

/* Carry what both ends have to say until neither says more; count the HELLOs each said. */
static int settle(struct end *a, struct end *b)
{
	int rounds = 0;

	while (xe_link_queued(&a->l) || xe_link_queued(&b->l)) {
		struct end *e[2] = { a, b };

		for (int i = 0; i < 2; i++) {
			e[i]->said += (int)((e[i]->l.ctl_len - e[i]->l.ctl_off) / (XE_HDR + XE_HELLO_LEN));
			if (xe_link_write(&e[i]->l, NULL, NULL) != XE_OK || xe_link_read(&e[!i]->l, end_frame, e[!i]) != XE_OK)
				return -1;
		}
		if (++rounds > 20)
			return -1;
	}
	return 0;
}

static void test_hello(void)
{
	struct end a = { .said = 0 }, b = { .said = 0 };
	uint64_t old;
	int fd[2];

	pair(fd);
	xe_link_init(&a.l, fd[0]);
	xe_link_init(&b.l, fd[1]);
	xe_hello_open(&a.l, &a.h);
	xe_hello_open(&b.l, &b.h);
	CHECK("two ends that open together are both up, each knowing the other's epoch",
	      settle(&a, &b) == 0 && a.h.up && b.h.up && a.h.peer == b.h.epoch && b.h.peer == a.h.epoch);
	CHECK("... after two HELLOs each, and each saw one new peer", a.said == 2 && b.said == 2 && a.fresh == 1 && b.fresh == 1);

	old = b.h.epoch; a.said = b.said = 0;
	xe_hello_open(&b.l, &b.h);	/* b is a new process (its device closed and opened without a seeing it) */
	CHECK("an end that opens again has a new epoch and is up again", settle(&a, &b) == 0 && b.h.epoch != old && a.h.up && b.h.up && a.h.peer == b.h.epoch);
	CHECK("... the other saw a new peer, and three HELLOs did it", a.fresh == 2 && b.fresh == 2 && a.said + b.said == 3);

	a.said = b.said = 0;
	xe_hello_open(&a.l, &a.h);
	a.l.ctl_off = a.l.ctl_len;	/* a opened again and its HELLO was lost (b opened its device after it was written) */
	xe_hello_open(&b.l, &b.h);
	CHECK("a HELLO that was lost is made up for by the other end's", settle(&a, &b) == 0 && a.h.up && b.h.up && a.h.peer == b.h.epoch && b.h.peer == a.h.epoch);
	xe_link_free(&a.l); xe_link_free(&b.l);
	close(fd[0]); close(fd[1]);
}

/* ---- START ---- */

static uint32_t start(uint8_t *p, uint32_t flags, uint32_t argc, uint32_t envc, const char *strings, uint32_t n)
{
	memset(p, 0, XE_START_FIXED);
	xe_put32(p, flags); xe_put32(p + 16, argc); xe_put32(p + 20, envc);
	memcpy(p + XE_START_FIXED, strings, n);
	return XE_START_FIXED + n;
}

static void test_start(void)
{
	uint8_t p[256];

	CHECK("a START with a directory, two arguments and a variable", xe_start_ok(p, start(p, XE_START_PTY, 2, 1, "/tmp\0/bin/echo\0hi\0A=b", 22)));
	CHECK("... with no directory", xe_start_ok(p, start(p, 0, 1, 0, "\0/bin/true", 11)));
	CHECK("a flag it does not know is refused", !xe_start_ok(p, start(p, 4, 1, 0, "\0/bin/true", 11)));
	CHECK("no argument is refused", !xe_start_ok(p, start(p, 0, 0, 1, "\0A=b", 5)));
	CHECK("an empty argv[0] is refused", !xe_start_ok(p, start(p, 0, 1, 1, "\0\0A=b", 6)));
	CHECK("fewer strings than counted are refused", !xe_start_ok(p, start(p, 0, 2, 0, "\0/bin/true", 11)));
	CHECK("more strings than counted are refused", !xe_start_ok(p, start(p, 0, 1, 0, "\0/bin/true\0x", 13)));
	CHECK("a last string that does not end is refused", !xe_start_ok(p, start(p, 0, 1, 0, "\0/bin/true", 10)));
	CHECK("a count beyond the payload is refused", !xe_start_ok(p, start(p, 0, 0xffffffff, 2, "\0/bin/true", 11)));
}

/* ---- how long to wait for a time ---- */

static void test_wait(void)
{
	CHECK("no time to wait for is no timeout", xe_wait_ms(5000, 0) == -1);
	CHECK("a time that has come, or has passed, is not waited for", xe_wait_ms(5000, 5000) == 0 && xe_wait_ms(5000, 4000) == 0);
	CHECK("a time ahead is waited for, to the millisecond", xe_wait_ms(5000, 5300) == 300);
	/* (a time limit of 0x80000000 ms: taken as an int it is negative, which an epoll_wait takes for "no timeout" and a select for an error) */
	CHECK("a time further ahead than an int holds is waited for as long as an int holds",
	      xe_wait_ms(5000, 5000 + 0x7fffffffLL) == INT_MAX && xe_wait_ms(5000, 5001 + 0x80000000LL) == INT_MAX &&
	      xe_wait_ms(5000, 5001 + 0xffffffffLL) == INT_MAX);
}

int main(void)
{
	xe_prog = "core_test";
	test_wait();
	test_priority();
	test_queue();
	test_wire();
	test_reader();
	test_stream();
	test_hello();
	test_start();
	printf("%d of %d checks passed\n", checks - failed, checks);
	return failed != 0;
}
