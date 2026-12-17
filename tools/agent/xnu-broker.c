// SPDX-License-Identifier: GPL-2.0-only
/*
 * xnu-broker: on the host, gives its processes the hosted system's xnu-agentd (xnu-exec-v1, xnu_exec.h).
 *
 *   xnu-broker [--chan DEVICE (/dev/xnu-chan1)] [--socket PATH (/run/xnulinux/agent.sock)]
 *   xnu-broker --wait-ready [--socket PATH]      returns once the hosted system's agent is there
 *
 * It has the channel's device, which one process can have, and listens on a socket of its user's alone (mode 0600).
 * A connection there is one command: the client waits for HELLO, sends START, and the broker carries the session's
 * frames between the connection and the channel, under a session number of its own choosing. EXIT is the last frame:
 * after it the broker sends no more (the client reads the end of the stream) and waits for the client to close.
 *
 * Each stream of each session has its own credit on both sides (the channel and the connection), and the broker
 * passes credit on only for bytes it has passed on. A client that does not read holds 64 KiB of each of its command's
 * output streams here and as much in the agent, and nothing of the channel.
 *
 * When the channel ends (the hosted system halted or was stopped, its agent died) or carries what is no frame, every
 * session on it ends with EXIT InstanceLost, and the device is closed and opened again for the next agent's HELLO.
 * A client that goes away takes its command with it: SIGKILL to its process group, its streams closed.
 */
#include "xnu_exec.h"
#include <errno.h>
#include <fcntl.h>
#include <libgen.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#define MAX_CONN 256
#define MAX_ORPHANS 1024
#define CTL_BACKLOG (1u << 20)	/* with this much waiting for the channel, the clients are not read */
#define HOSTED_SIGKILL 9u

enum { C_IDLE, C_RUN, C_DONE };

struct conn {
	int used, state;
	struct xe_link link;
	uint32_t sid;			/* the session's number on the channel */
	int agent_over;			/* the agent's part of the session is over: nothing more goes to it */
	struct xe_stream st[XE_STREAMS];	/* stdin on its way to the channel, stdout and stderr to the client */
	int turn;			/* which of the two the last DATA frame to the client was of */
	int ended;			/* EXIT was written and this side of the connection shut down */
	int have_exit;
	uint32_t kind, value;
};

static struct conn conn[MAX_CONN];
static uint32_t orphan[MAX_ORPHANS];	/* sessions whose client is gone, until the agent's EXIT */
static unsigned orphans;
static struct xe_link chan;
static struct xe_hello hello;
static const char *chan_path = "/dev/xnu-chan1", *sock_path = "/run/xnulinux/agent.sock";
static int lsock = -1, bound;
static uint32_t last_sid;
static unsigned rr;
static volatile sig_atomic_t stopping;
static int wake[2];		/* a signal to stop writes a byte here: it ends the wait it may have come just before */

static void conn_free(struct conn *c)
{
	xe_ev_set(c->link.fd, 0);
	close(c->link.fd);
	xe_link_free(&c->link);
	for (int k = 0; k < XE_STREAMS; k++)
		xe_stream_close(&c->st[k]);
	c->used = 0;
}

static struct conn *by_sid(uint32_t sid)
{
	for (struct conn *c = conn; c < conn + MAX_CONN; c++)
		if (c->used && c->state == C_RUN && !c->agent_over && c->sid == sid)
			return c;
	return NULL;
}

static int is_orphan(uint32_t sid, int forget)
{
	for (unsigned i = 0; i < orphans; i++) {
		if (orphan[i] != sid)
			continue;
		if (forget)
			orphan[i] = orphan[--orphans];
		return 1;
	}
	return 0;
}

static void say_hello(struct conn *c)	/* the agent is there: its epoch tells one agent from the next */
{
	uint8_t p[XE_HELLO_LEN];

	xe_hello_put(p, hello.peer, 0);
	xe_ctl(&c->link, XE_HELLO, 0, 0, p, sizeof(p));
}

/* The session's end as the client will be told it, once its output has been passed on. */
static void conn_exit(struct conn *c, uint32_t kind, uint32_t value)
{
	c->agent_over = c->have_exit = 1;
	c->kind = kind;
	c->value = value;
	xe_stream_close(&c->st[XE_STDIN]);
	c->st[XE_STDOUT].eof = c->st[XE_STDERR].eof = 1;
}

static void chan_open(void)
{
	int fd = xe_chan_open(chan_path);

	if (fd < 0)
		xe_die("%s: %s", chan_path, strerror(errno));
	xe_link_init(&chan, fd);
	xe_hello_open(&chan, &hello);
}

static void lose_sessions(void)
{
	for (struct conn *c = conn; c < conn + MAX_CONN; c++)
		if (c->used && c->state == C_RUN && !c->agent_over)
			conn_exit(c, XE_INSTANCE_LOST, 0);
	orphans = 0;
}

static void chan_reset(const char *why)
{
	xe_log("%s: %s", chan_path, why);
	lose_sessions();
	xe_ev_set(chan.fd, 0);
	close(chan.fd);
	xe_link_free(&chan);
	chan_open();
}

/* The client is gone, or broke the protocol: its command is ended. */
static void conn_drop(struct conn *c)
{
	if (c->state == C_RUN && !c->agent_over) {
		xe_ctl32(&chan, XE_SIGNAL, 0, c->sid, HOSTED_SIGKILL);
		for (int k = 0; k < XE_STREAMS; k++)
			xe_ctl(&chan, XE_CLOSE, (uint8_t)k, c->sid, NULL, 0);
		if (orphans < MAX_ORPHANS)
			orphan[orphans++] = c->sid;
		else	/* (the agent ends sessions faster than clients come and go, or it is not one) */
			chan_reset("too many sessions the agent has not ended");
	}
	conn_free(c);
}

static uint32_t new_sid(void)
{
	do
		last_sid++;
	while (!last_sid || by_sid(last_sid) || is_orphan(last_sid, 0));
	return last_sid;
}

static int on_chan_frame(void *ctx, const struct xe_frame *f)
{
	struct conn *c;
	uint32_t n;

	(void)ctx;
	if (f->type == XE_HELLO) {
		int was = hello.up, r = xe_hello_recv(&chan, &hello, f);

		if (r < 0)
			return -1;
		if (r == XE_PEER_NEW)
			lose_sessions();
		if (hello.up && (!was || r == XE_PEER_NEW))
			for (c = conn; c < conn + MAX_CONN; c++)
				if (c->used && c->state == C_IDLE)
					say_hello(c);
		return 0;
	}
	if (!hello.up)
		return 0;	/* from before the agent knew this broker */
	if (!(c = by_sid(f->sid)))
		return is_orphan(f->sid, f->type == XE_EXIT) ? 0 : -1;
	switch (f->type) {
	case XE_DATA:
		if (f->arg == XE_STDIN || (c->st[f->arg].eof && !c->st[f->arg].closed))
			return -1;
		return xe_stream_recv(&c->st[f->arg], f->data, f->len);
	case XE_CREDIT:
		n = xe_get32(f->data);
		if (f->arg != XE_STDIN || n > XE_WINDOW - c->st[XE_STDIN].credit)
			return -1;
		c->st[XE_STDIN].credit += n;
		return 0;
	case XE_CLOSE:
		if (f->arg != XE_STDIN) {
			c->st[f->arg].eof = 1;
		} else if (!c->st[XE_STDIN].closed) {	/* the command closed its stdin: the client need send no more */
			xe_stream_close(&c->st[XE_STDIN]);
			xe_ctl(&c->link, XE_CLOSE, XE_STDIN, 0, NULL, 0);
		}
		return 0;
	case XE_EXIT:
		n = xe_get32(f->data);
		if (n < XE_EXITED || n > XE_TIMED_OUT)
			return -1;
		conn_exit(c, n, xe_get32(f->data + 4));
		return 0;
	default:	/* START, SIGNAL, WINCH: the host's to send */
		return -1;
	}
}

static int on_client_frame(void *ctx, const struct xe_frame *f)
{
	struct conn *c = ctx;
	uint32_t n;

	if (f->sid || f->type == XE_HELLO || f->type == XE_EXIT)
		return -1;
	if (f->type == XE_START) {
		if (c->state != C_IDLE || !xe_start_ok(f->data, f->len))
			return -1;
		c->state = C_RUN;
		if (!hello.up) {
			conn_exit(c, XE_INSTANCE_LOST, 0);
		} else {
			c->sid = new_sid();
			xe_ctl(&chan, XE_START, 0, c->sid, f->data, f->len);
		}
		return 0;
	}
	if (c->state == C_DONE)
		return 0;	/* this frame and the session's EXIT passed each other */
	if (c->state != C_RUN)
		return -1;
	switch (f->type) {
	case XE_DATA:
		if (f->arg != XE_STDIN || (c->st[XE_STDIN].eof && !c->st[XE_STDIN].closed))
			return -1;
		return xe_stream_recv(&c->st[XE_STDIN], f->data, f->len);
	case XE_CREDIT:
		n = xe_get32(f->data);
		if (f->arg == XE_STDIN || n > XE_WINDOW - c->st[f->arg].credit)
			return -1;
		c->st[f->arg].credit += n;
		return 0;
	case XE_CLOSE:
		if (f->arg == XE_STDIN) {
			c->st[XE_STDIN].eof = 1;
		} else if (!c->st[f->arg].closed) {	/* the client wants no more of it */
			xe_stream_close(&c->st[f->arg]);
			if (!c->agent_over)
				xe_ctl(&chan, XE_CLOSE, f->arg, c->sid, NULL, 0);
		}
		return 0;
	case XE_SIGNAL:
		if (!xe_signal_ok(xe_get32(f->data)))
			return -1;
		__attribute__((fallthrough));
	default:	/* WINCH */
		if (!c->agent_over)
			xe_ctl(&chan, f->type, 0, c->sid, f->data, f->len);
		return 0;
	}
}

/*
 * What a session's state asks for: the ends of its streams and its EXIT, each once what goes before it has gone.
 * That changes when frames are read and when bytes are written, so this runs after both.
 */
static void conn_pump(struct conn *c)
{
	struct xe_stream *in = &c->st[XE_STDIN];

	if (c->state == C_RUN && in->eof && !in->closed && !in->len) {
		in->closed = 1;
		if (!c->agent_over)
			xe_ctl(&chan, XE_CLOSE, XE_STDIN, c->sid, NULL, 0);
	}
	for (int k = XE_STDOUT; k <= XE_STDERR && c->state == C_RUN; k++) {
		if (c->st[k].eof && !c->st[k].closed && !c->st[k].len) {
			c->st[k].closed = 1;
			xe_ctl(&c->link, XE_CLOSE, (uint8_t)k, 0, NULL, 0);
		}
	}
	if (c->state == C_RUN && c->have_exit && c->st[XE_STDOUT].closed && c->st[XE_STDERR].closed) {
		uint8_t p[8];

		xe_put32(p, c->kind);
		xe_put32(p + 4, c->value);
		xe_ctl(&c->link, XE_EXIT, 0, 0, p, 8);
		c->state = C_DONE;
	}
	/*
	 * After the EXIT only this side is shut down: the client may still be sending (credit for what it is reading),
	 * and a close here would fail its writes before it has read the EXIT. Its own close ends the connection.
	 */
	if (c->state == C_DONE && !c->ended && !xe_link_queued(&c->link)) {
		shutdown(c->link.fd, SHUT_WR);
		c->ended = 1;
	}
}

/* stdin for the channel, the sessions in turn; the client is given credit for what goes on */
static uint32_t chan_data(void *ctx, uint8_t *payload, uint8_t *stream, uint32_t *sid)
{
	(void)ctx;
	for (unsigned i = 1; i <= MAX_CONN; i++) {
		struct conn *c = &conn[(rr + i) % MAX_CONN];
		uint32_t n = c->used && c->state == C_RUN && !c->agent_over ? xe_stream_frame(&c->st[XE_STDIN], payload) : 0;

		if (n) {
			rr = (rr + i) % MAX_CONN;
			*stream = XE_STDIN;
			*sid = c->sid;
			c->st[XE_STDIN].window += n;
			xe_ctl32(&c->link, XE_CREDIT, XE_STDIN, 0, n);
			return n;
		}
	}
	return 0;
}

/* stdout and stderr for a client, in turn; the agent is given credit for what goes on */
static uint32_t client_data(void *ctx, uint8_t *payload, uint8_t *stream, uint32_t *sid)
{
	struct conn *c = ctx;

	for (int i = 1; i <= 2; i++) {
		int k = XE_STDOUT + (c->turn + i) % 2;
		uint32_t n = c->state == C_RUN ? xe_stream_frame(&c->st[k], payload) : 0;

		if (n) {
			c->turn = k - XE_STDOUT;
			*stream = (uint8_t)k;
			*sid = 0;
			c->st[k].window += n;
			if (!c->agent_over)
				xe_ctl32(&chan, XE_CREDIT, (uint8_t)k, c->sid, n);
			return n;
		}
	}
	return 0;
}

static void accept_client(void)
{
	int fd = accept(lsock, NULL, NULL);
	struct conn *c;

	if (fd < 0)
		return;
	for (c = conn; c < conn + MAX_CONN && c->used; c++)
		;
	if (c == conn + MAX_CONN) {	/* as many clients as this broker takes at once */
		close(fd);
		return;
	}
	xe_nonblock_cloexec(fd);
	memset(c, 0, sizeof(*c));
	c->used = 1;
	xe_link_init(&c->link, fd);
	for (int k = 0; k < XE_STREAMS; k++)
		xe_stream_init(&c->st[k]);
	if (hello.up)
		say_hello(c);
}

static void sock_address(struct sockaddr_un *a)
{
	memset(a, 0, sizeof(*a));
	a->sun_family = AF_UNIX;
	if (strlen(sock_path) >= sizeof(a->sun_path))
		xe_die("%s: too long for a socket's path", sock_path);
	strcpy(a->sun_path, sock_path);
}

static void unlink_socket(void)
{
	if (bound)
		unlink(sock_path);
}

static void listen_socket(void)
{
	struct sockaddr_un a;
	char *dir = strdup(sock_path);

	sock_address(&a);
	if (!dir)
		xe_die("out of memory");
	if (mkdir(dirname(dir), 0755) && errno != EEXIST)
		xe_die("%s: %s", sock_path, strerror(errno));
	free(dir);
	/* the device is this broker's alone, so a socket left there is a dead broker's */
	if (unlink(sock_path) && errno != ENOENT)
		xe_die("%s: %s", sock_path, strerror(errno));
	umask(077);
	if ((lsock = socket(AF_UNIX, SOCK_STREAM, 0)) < 0 || bind(lsock, (struct sockaddr *)&a, sizeof(a)) || listen(lsock, 64))
		xe_die("%s: %s", sock_path, strerror(errno));
	bound = 1;
	atexit(unlink_socket);
	if (chmod(sock_path, 0600))
		xe_die("%s: %s", sock_path, strerror(errno));
	xe_nonblock_cloexec(lsock);
}

static int wait_ready(void)
{
	uint8_t f[XE_HDR + XE_HELLO_LEN];
	struct sockaddr_un a;
	size_t have = 0;
	ssize_t n;
	int fd;

	sock_address(&a);
	if ((fd = socket(AF_UNIX, SOCK_STREAM, 0)) < 0 || connect(fd, (struct sockaddr *)&a, sizeof(a)))
		xe_die("%s: %s", sock_path, strerror(errno));
	while (have < sizeof(f)) {	/* the first frame to a client that has sent none is the HELLO */
		n = read(fd, f + have, sizeof(f) - have);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			xe_die("%s: the broker went away", sock_path);
		have += (size_t)n;
	}
	if (f[4] != XE_HELLO || xe_get32(f) != XE_HELLO_LEN || memcmp(f + XE_HDR, XE_MAGIC, 8))
		xe_die("%s: not an xnu-exec-v1 broker", sock_path);
	return 0;
}

static void on_stop(int sig)
{
	int e = errno;

	(void)sig;
	stopping = 1;
	(void)!write(wake[1], "", 1);
	errno = e;
}

int main(int argc, char **argv)
{
	struct sigaction sa = { .sa_handler = on_stop };
	int ready = 0, r;

	xe_prog = "xnu-broker";
	for (int i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--wait-ready"))
			ready = 1;
		else if (!strcmp(argv[i], "--chan") && i + 1 < argc)
			chan_path = argv[++i];
		else if (!strcmp(argv[i], "--socket") && i + 1 < argc)
			sock_path = argv[++i];
		else {
			fprintf(stderr, "usage: xnu-broker [--chan DEVICE] [--socket PATH]\n       xnu-broker --wait-ready [--socket PATH]\n");
			return 2;
		}
	}
	if (ready)
		return wait_ready();
	signal(SIGPIPE, SIG_IGN);
	if (pipe(wake))
		xe_die("pipe: %s", strerror(errno));
	xe_nonblock_cloexec(wake[0]);
	xe_nonblock_cloexec(wake[1]);
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	xe_ev_init();
	chan_open();	/* first: a second broker stops here (EBUSY), before it touches the first one's socket */
	listen_socket();
	while (!stopping) {
		int sendable = xe_link_queued(&chan), paused = chan.ctl_len - chan.ctl_off > CTL_BACKLOG;

		for (struct conn *c = conn; c < conn + MAX_CONN; c++) {
			struct xe_stream *s = c->st;
			int out;

			if (!c->used)
				continue;
			sendable |= c->state == C_RUN && !c->agent_over && s[XE_STDIN].len && s[XE_STDIN].credit;
			out = xe_link_queued(&c->link) || (c->state == C_RUN && ((s[XE_STDOUT].len && s[XE_STDOUT].credit) ||
										 (s[XE_STDERR].len && s[XE_STDERR].credit)));
			xe_ev_set(c->link.fd, (paused ? 0 : XE_IN) | (out ? XE_OUT : 0));
		}
		xe_ev_set(lsock, XE_IN);
		xe_ev_set(wake[0], XE_IN);
		xe_ev_set(chan.fd, XE_IN | (sendable ? XE_OUT : 0));
		xe_ev_wait(-1);

		if (xe_ev_ready(lsock))
			accept_client();
		if (xe_ev_ready(chan.fd) & XE_IN && (r = xe_link_read(&chan, on_chan_frame, NULL)) != XE_OK) {
			chan_reset(xe_link_why(r));
			continue;
		}
		for (struct conn *c = conn; c < conn + MAX_CONN; c++) {
			if (c->used && xe_ev_ready(c->link.fd) & XE_IN && xe_link_read(&c->link, on_client_frame, c) != XE_OK) {
				conn_drop(c);
				continue;
			}
			if (c->used)
				conn_pump(c);
			if (c->used && xe_ev_ready(c->link.fd) & XE_OUT && xe_link_write(&c->link, client_data, c) != XE_OK)
				conn_drop(c);
		}
		if (xe_ev_ready(chan.fd) & XE_OUT && xe_link_write(&chan, chan_data, NULL) != XE_OK) {
			chan_reset(xe_link_why(XE_ERR));
			continue;
		}
		for (struct conn *c = conn; c < conn + MAX_CONN; c++)	/* what the writes made due is queued before the next wait */
			if (c->used)
				conn_pump(c);
	}
	return 0;
}
