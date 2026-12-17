/* SPDX-License-Identifier: MIT */
/*
 * xnu-exec-v1: commands of the hosted system, run from its host.
 *
 * Two byte streams carry it. The channel (the host's /dev/xnu-chan1, the hosted system's /dev/xnuchan1) is between
 * xnu-broker, on the host, and xnu-agentd, in the hosted system; it carries every command at once, each a session with
 * a number the broker gives it. A client's connection to the broker's socket carries one command, in the same frames,
 * with session number 0.
 *
 * A frame is a header of 12 bytes and a payload, integers little-endian:
 *
 *   u32 len      the payload's length
 *   u8  type     XE_*
 *   u8  arg      the stream (XE_STDIN, XE_STDOUT, XE_STDERR) of a DATA, CREDIT or CLOSE; otherwise 0
 *   u16 zero
 *   u32 sid      the session; 0 in a HELLO
 *
 *   HELLO   "XNUEXEC1", u32 version, u64 epoch, u64 ack. Each end of the channel says it when it opens its device, with a
 *           new random epoch and the other end's epoch as it knows it (0: not yet). An end answers a HELLO with its own
 *           when the epoch in it is new to it, or when the ack in it is not its epoch. A new epoch is a new process on
 *           the other end: every session with the old one is over (the broker's clients get EXIT InstanceLost, the
 *           agent ends its commands). An end takes other frames only after a HELLO that acks its epoch: what is in the
 *           channel from before is not for it. To a client, the broker's HELLO says that the hosted system's agent is
 *           there; a client waits for it before its START.
 *   START   u32 flags (XE_START_*), u32 timeout_ms (0: none), u16 rows, cols, xpixel, ypixel (the terminal's size, with
 *           XE_START_PTY), u32 argc, u32 envc, then argc + envc + 1 strings, each ended by a 0 byte: the working
 *           directory ("": the agent's), the arguments, the environment ("NAME=value"). The command is argv[0] as
 *           execve takes it (no search of PATH), with exactly that environment, in a process group of its own. With
 *           XE_START_PTY its three descriptors are one new terminal, which it is the session leader of, and all its
 *           output is the session's stdout. With XE_START_WORKSPACE the workspace is mounted first
 *           (xnu-mount-workspace.c).
 *   DATA    bytes of a stream, XE_DATA_MAX at most in a frame: stdin to the command, stdout and stderr from it.
 *   CREDIT  u32 n: the receiver of a stream has passed n bytes of it on and takes n more. A sender starts with
 *           XE_WINDOW bytes of credit for each stream and never sends beyond its credit, so the receiver of a frame
 *           always has room for it and no stream holds up the channel for the others.
 *   CLOSE   the end of a stream. From its sender: no more bytes (stdin: the command reads end of file). From its
 *           receiver: no more are wanted (the command's descriptor is closed, as a pipe's reader closes it).
 *   SIGNAL  u32 signal, the hosted system's number: sent to the command's process group. While the session waits
 *           for the workspace it has no command yet: the signal is sent when it starts, but SIGKILL ends the session
 *           there (XE_SIGNALED) and nothing is started.
 *   WINCH   u16 rows, cols, xpixel, ypixel: the terminal's new size.
 *   EXIT    u32 kind, u32 value: how the session ended, its last frame. XE_EXITED (the exit status), XE_SIGNALED (the
 *           signal), XE_SPAWN_ERRNO (the command was not started: the hosted system's errno of the chdir or the
 *           exec, or what the workspace helper exited with), XE_TIMED_OUT (timeout_ms passed: the process group was
 *           killed), XE_INSTANCE_LOST (from the broker: the hosted system's agent went away, or is not there).
 *           It comes after the command has ended and both of its output streams have.
 *
 * Control frames (all but DATA) go before DATA frames wherever a frame can start, and a DATA frame is XE_DATA_MAX
 * bytes at most, so a SIGNAL or a WINCH waits for one such frame at most, however much output is on its way.
 * A frame that breaks these rules ends the stream it came on: the channel's two ends close and open their devices
 * (every session is lost), the broker closes a client's connection.
 */
#ifndef XNU_EXEC_H
#define XNU_EXEC_H

#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <sys/types.h>

#define XE_VERSION 1u
#define XE_MAGIC "XNUEXEC1"
#define XE_HDR 12u
#define XE_WINDOW 65536u		/* a stream's credit to start with, and the most a receiver ever holds of it */
#define XE_DATA_MAX 16384u		/* the largest DATA frame: a longer one is refused */
#define XE_START_MAX 262144u		/* the largest START */
#define XE_HELLO_LEN 28u
#define XE_START_FIXED 24u

enum { XE_HELLO = 1, XE_START, XE_DATA, XE_CREDIT, XE_CLOSE, XE_SIGNAL, XE_WINCH, XE_EXIT, XE_TYPES };
enum { XE_STDIN, XE_STDOUT, XE_STDERR, XE_STREAMS };
enum { XE_EXITED = 1, XE_SIGNALED, XE_SPAWN_ERRNO, XE_TIMED_OUT, XE_INSTANCE_LOST };

#define XE_START_PTY 1u
#define XE_START_WORKSPACE 2u

static inline void xe_put16(uint8_t *p, uint16_t v) { p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); }
static inline void xe_put32(uint8_t *p, uint32_t v) { xe_put16(p, (uint16_t)v); xe_put16(p + 2, (uint16_t)(v >> 16)); }
static inline void xe_put64(uint8_t *p, uint64_t v) { xe_put32(p, (uint32_t)v); xe_put32(p + 4, (uint32_t)(v >> 32)); }
static inline uint16_t xe_get16(const uint8_t *p) { return (uint16_t)(p[0] | p[1] << 8); }
static inline uint32_t xe_get32(const uint8_t *p) { return xe_get16(p) | (uint32_t)xe_get16(p + 2) << 16; }
static inline uint64_t xe_get64(const uint8_t *p) { return xe_get32(p) | (uint64_t)xe_get32(p + 4) << 32; }

/* ---- a framed byte stream: the channel, or a client's connection ---- */

struct xe_frame {
	uint8_t type, arg;
	uint32_t sid, len;
	const uint8_t *data;
};

struct xe_link {
	int fd;
	uint8_t *in;			/* what was read and is not a whole frame yet */
	size_t in_len, in_cap;
	uint8_t *ctl;			/* control frames to write, whole, in order */
	size_t ctl_len, ctl_off, ctl_cap;
	uint8_t out[XE_HDR + XE_DATA_MAX];	/* the DATA frame being written */
	size_t out_len, out_off;
};

/* A frame that was read. -1: it breaks the protocol. */
typedef int (*xe_frame_fn)(void *ctx, const struct xe_frame *f);
/* The next DATA frame to write: its payload's length (0: none now), the payload, its stream and session. */
typedef uint32_t (*xe_data_fn)(void *ctx, uint8_t *payload, uint8_t *stream, uint32_t *sid);

enum { XE_ERR = -1, XE_OK, XE_EOF, XE_BAD };	/* XE_ERR: errno says; XE_BAD: what was read breaks the protocol */

void xe_link_init(struct xe_link *l, int fd);
void xe_link_free(struct xe_link *l);		/* its buffers; the descriptor is the caller's */
void xe_ctl(struct xe_link *l, uint8_t type, uint8_t arg, uint32_t sid, const void *payload, uint32_t len);
void xe_ctl32(struct xe_link *l, uint8_t type, uint8_t arg, uint32_t sid, uint32_t value);
int xe_link_read(struct xe_link *l, xe_frame_fn fn, void *ctx);	/* one read(2): XE_OK, XE_EOF, XE_ERR, XE_BAD */
const char *xe_link_why(int result);	/* why a stream ended, for the log: of a result that is not XE_OK */
int xe_link_write(struct xe_link *l, xe_data_fn next, void *ctx);	/* until nothing is left or it would block: XE_OK, XE_ERR */
static inline int xe_link_queued(const struct xe_link *l) { return l->out_off < l->out_len || l->ctl_off < l->ctl_len; }

int xe_start_ok(const uint8_t *payload, uint32_t len);	/* a START whose header was right: is its payload? */
static inline int xe_signal_ok(uint32_t n) { return n > 0 && n < 32; }

/* ---- the bytes of one stream on their way through a process ---- */

struct xe_stream {
	uint8_t *buf;			/* a ring of XE_WINDOW bytes, there while it holds any */
	uint32_t head, len;
	uint32_t credit;		/* what the next hop still takes */
	uint32_t window;		/* what the previous hop may still send */
	uint8_t eof;			/* no more comes in */
	uint8_t closed;			/* no more goes out: what comes in is dropped */
};

void xe_stream_init(struct xe_stream *s);
void xe_stream_close(struct xe_stream *s);	/* closed, and what it held is gone */
static inline uint32_t xe_stream_room(const struct xe_stream *s) { return XE_WINDOW - s->len; }
int xe_stream_recv(struct xe_stream *s, const uint8_t *p, uint32_t n);	/* a DATA frame's bytes; -1: beyond the window */
uint32_t xe_stream_frame(struct xe_stream *s, uint8_t *payload);	/* into a DATA frame, within the credit; 0: none */
ssize_t xe_stream_fill(struct xe_stream *s, int fd);			/* one read(2) into its room */
ssize_t xe_stream_drain(struct xe_stream *s, int fd);			/* one write(2) of what it holds */

/* ---- the channel's HELLO ---- */

struct xe_hello {
	uint64_t epoch, peer;
	int up;				/* the other end has acked this epoch */
};

#define XE_PEER_NEW 1	/* xe_hello_recv: the other end is a new process, the sessions with the old one are over */
void xe_hello_open(struct xe_link *l, struct xe_hello *h);	/* after the device's open: a new epoch, said */
int xe_hello_recv(struct xe_link *l, struct xe_hello *h, const struct xe_frame *f);	/* -1, 0 or XE_PEER_NEW */
void xe_hello_put(uint8_t *payload, uint64_t epoch, uint64_t ack);

/* ---- waiting for descriptors (epoll on Linux, select elsewhere) ---- */

#define XE_IN 1
#define XE_OUT 2
void xe_ev_init(void);
void xe_ev_set(int fd, int mask);	/* what to wait for on fd from now on; 0 before it is closed */
void xe_ev_wait(int timeout_ms);	/* -1: no timeout. Returns on a signal too, with nothing ready. */
int xe_ev_ready(int fd);		/* XE_IN (an end of file or an error is readable), XE_OUT */

/* ---- shared by the programs ---- */

int xe_chan_open(const char *path);	/* the channel's device, non-blocking (chan_dev.c): the descriptor, or -1 with errno */
int64_t xe_now_ms(void);		/* a monotonic clock */
/* What xe_ev_wait takes to wait until that time: -1 with none (0), 0 once it has come, and no more than an int holds
 * (a time further away than that is waited for again). */
int xe_wait_ms(int64_t now, int64_t at);
void xe_nonblock_cloexec(int fd);
void xe_die(const char *fmt, ...) __attribute__((format(printf, 1, 2), noreturn));
void xe_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
extern const char *xe_prog;		/* the program's name in what it logs */

#endif
