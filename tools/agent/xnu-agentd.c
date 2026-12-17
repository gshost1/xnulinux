// SPDX-License-Identifier: GPL-2.0-only
/*
 * xnu-agentd: in the hosted system, runs the commands the host asks for (xnu-exec-v1, xnu_exec.h) over /dev/xnuchan1.
 *
 *   xnu-agentd [--gui] [DEVICE (/dev/xnuchan1)]
 *
 * launchd starts it in the session its commands are to run in, as the user they run as (docs/agent.md): every
 * command is its child and has its Mach bootstrap and audit session, so a START says nothing about either. Started as
 * root (a system whose launchd has no per-user domains), it becomes the device's owner before it does anything else.
 * With --gui it opens the device only once the desktop is there (agentd_gui.c): the host's HELLO then means that a
 * command can use the window server.
 *
 * A command does not outlive what asked for it: when the broker's end of the device goes away, and when the agent is
 * told to end (SIGTERM, as launchd ends a job), every command's process group is killed.
 *
 * One thread, nothing blocks: the device, every command's descriptors and the children's exits are waited for
 * together. A command whose output nobody takes fills its stream's window and then its own pipe, and waits there; the
 * device stays free for the other commands and for this one's signals.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE	/* glibc: the pseudo-terminal calls */
#endif
#include "xnu_exec.h"
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/ioctl.h>
#include <sys/select.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <termios.h>
#include <unistd.h>

#ifndef XE_MOUNT_ARGV	/* (the tests have a stand-in: test/agentd_test.h) */
/* root's helper takes no argument and decides everything itself; sudoers lets this user run exactly this */
#define XE_MOUNT_ARGV "/usr/bin/sudo", "-n", "/usr/local/libexec/xnu-mount-workspace"
#endif
#define MAX_SESS 128

void xe_gui_wait(void);	/* agentd_gui.c */

struct sess {
	int used;
	uint32_t sid;
	pid_t pid;			/* the child, until it is waited for, which is at the session's end; 0: none */
	pid_t pgid;			/* the command's process group, from the moment the child has made it; it can outlive the command. 0: none */
	int gone;			/* the child has ended (seen, not waited for: its number stays its own, and its group's) */
	int report;			/* while the child is on its way to its exec: where it says what kept it from one */
	int fd[XE_STREAMS];		/* the command's stdin (written here), stdout and stderr (read here); -1: closed */
	int pty, slave;			/* a terminal: fd[XE_STDIN] and fd[XE_STDOUT] are its master */
	struct xe_stream st[XE_STREAMS];
	uint8_t *start;			/* the START's payload */
	int64_t deadline;		/* 0: none */
	int waiting;			/* for the workspace */
	int signal;			/* asked for before it started */
	int timed_out;
	int over;			/* the command has ended (gone: how is read when it is waited for), or was never started (kind and value) */
	uint32_t kind, value;
};

static struct sess sess[MAX_SESS];
static pid_t *stray;	/* children whose sessions ended before they had: waited for when they have */
static size_t strays, stray_cap;

static struct xe_link chan;
static struct xe_hello hello;
static const char *chan_path = "/dev/xnuchan1";
static pid_t mount_pid;
static int chld[2];		/* SIGCHLD writes a byte here; so does a signal to end, which sets ending */
static volatile sig_atomic_t ending;
static unsigned rr;		/* whose stream made the last DATA frame */

static void shut(int *fd)
{
	if (*fd >= 0) {
		xe_ev_set(*fd, 0);
		close(*fd);
	}
	*fd = -1;
}

/* Its descriptors closed: the command reads end of file and writes to nobody, and what it had written is dropped. */
static void sess_shut(struct sess *s)
{
	if (s->pty)
		s->fd[XE_STDOUT] = -1;	/* the same descriptor as stdin's */
	for (int k = 0; k < XE_STREAMS; k++) {
		shut(&s->fd[k]);
		xe_stream_close(&s->st[k]);
	}
	shut(&s->slave);
	shut(&s->report);
}

/* The command's end of one of its output streams, closed: a pipe's reader, or the terminal (its master, then the slave) */
static void out_shut(struct sess *s, int k)
{
	if (s->pty && k == XE_STDOUT) {
		s->fd[XE_STDIN] = -1;	/* the same descriptor */
		shut(&s->fd[XE_STDOUT]);
		shut(&s->slave);
	} else {
		shut(&s->fd[k]);
	}
}

/*
 * To the command's process group, which the child made before the agent went on (sess_spawn): on its way to its exec
 * or past it, whatever is in the group gets the signal. The group gets it also after the command itself has ended,
 * as long as the session is there: that is what it left running with its output still open. The group's number is
 * the child's, and the child is not waited for before the session's end (reap, sess_free): until then no other
 * process of the system can get that number, so the signal reaches this session's group or nobody. A child that
 * could not make its group is on its way out, and is signalled alone.
 */
static void sess_signal(struct sess *s, int sig)
{
	if (s->pgid > 0)
		killpg(s->pgid, sig);
	else if (s->pid > 0)
		kill(s->pid, sig);
}

/* The session is over, and nothing is sent to its command's group any more: the child is waited for, now or when it has ended. */
static void sess_free(struct sess *s)
{
	sess_shut(s);
	if (s->pid > 0 && waitpid(s->pid, NULL, WNOHANG) != s->pid) {
		if (strays == stray_cap && !(stray = realloc(stray, (stray_cap = stray_cap ? 2 * stray_cap : 16) * sizeof(*stray))))
			xe_die("out of memory");
		stray[strays++] = s->pid;
	}
	free(s->start);
	s->used = 0;
}

static void sess_kill(struct sess *s)
{
	sess_signal(s, SIGKILL);
	sess_free(s);
}

static struct sess *sess_find(uint32_t sid)
{
	for (struct sess *s = sess; s < sess + MAX_SESS; s++)
		if (s->used && s->sid == sid)
			return s;
	return NULL;
}

/* The session ends without a command's exit status: it was not started, or its time ran out before it was. */
static void sess_fail(struct sess *s, uint32_t kind, uint32_t value)
{
	sess_shut(s);
	s->waiting = 0;
	s->over = 1;
	s->kind = kind;
	s->value = value;
}

static int cloexec_pipe(int p[2])
{
	if (pipe(p))
		return -1;
	fcntl(p[0], F_SETFD, FD_CLOEXEC);
	fcntl(p[1], F_SETFD, FD_CLOEXEC);
	return 0;
}

/*
 * The child's way from fork to exec, with nothing but system calls. First what cannot wait on anything: its own
 * process group, or with a terminal its own session with that terminal as the controlling one (TIOCSCTTY: on Darwin
 * the open alone does not make it that, and posix_spawn cannot ask), its three descriptors, and every other
 * descriptor closed but the pipe it reports on (the agent's are all below FD_SETSIZE, select's limit). Then a byte to
 * the pipe, 1 if all that was done (the group is there, and is what the agent signals from now on) and 0 if not: from
 * there on the agent does not wait for it, and it holds nothing of the agent's, neither the channel's device, which
 * one opener has, nor another command's pipes. Then what can take as long as a file server does: the directory and
 * the program. What failed is written to the pipe, which the exec closes otherwise.
 * It starts with every signal blocked (sess_spawn) and takes them once its dispositions are the defaults.
 */
static void child(int report, const char *tty, const int fd[3], const char *cwd, char **argv, char **envp)
{
	struct sigaction dfl = { .sa_handler = SIG_DFL };
	sigset_t none;
	int e = 0, t;

	for (int sig = 1; sig < NSIG; sig++)	/* this process ignores SIGPIPE and catches SIGCHLD: a command starts with neither */
		sigaction(sig, &dfl, NULL);
	sigemptyset(&none);
	sigprocmask(SIG_SETMASK, &none, NULL);
	if (tty) {
		if (setsid() < 0 || (t = open(tty, O_RDWR)) < 0 || ioctl(t, TIOCSCTTY, 0) || dup2(t, 0) < 0 || dup2(t, 1) < 0 || dup2(t, 2) < 0)
			e = errno;
	} else if (setpgid(0, 0) || dup2(fd[0], 0) < 0 || dup2(fd[1], 1) < 0 || dup2(fd[2], 2) < 0) {
		e = errno;
	}
	for (t = 3; t < FD_SETSIZE; t++)
		if (t != report)
			close(t);
	(void)!write(report, e ? "\0" : "\1", 1);
	if (!e && *cwd && chdir(cwd))
		e = errno;
	if (!e) {
		execve(argv[0], argv, envp);
		e = errno;
	}
	(void)!write(report, &e, sizeof(e));
	_exit(127);
}

/*
 * The child has said what kept it from its exec, or its exec has closed the pipe: the session is one that was not
 * started (XE_SPAWN_ERRNO; the child is exiting), or one whose command runs.
 */
static void sess_report(struct sess *s)
{
	int e;
	ssize_t n = read(s->report, &e, sizeof(e));

	if (n < 0 && (errno == EAGAIN || errno == EINTR))
		return;
	shut(&s->report);
	if (n == sizeof(e))
		sess_fail(s, XE_SPAWN_ERRNO, (uint32_t)e);
}

/*
 * Start the command: fork here, and the child goes on to its exec by itself (child). It is waited for only until it
 * has let go of what is the agent's, which it does at once; its way to the directory and the program is not waited
 * for: a file server that does not answer holds up the child, and this session, and no other. Until the exec the
 * session takes signals and its time limit like any other. What fails is the session's end: XE_SPAWN_ERRNO with the
 * error, here or when the child reports it (sess_report).
 */
static void sess_spawn(struct sess *s)
{
	uint32_t flags = xe_get32(s->start), argc = xe_get32(s->start + 16), envc = xe_get32(s->start + 20);
	char *cwd = (char *)s->start + XE_START_FIXED, *p = cwd;	/* the strings: the directory, the arguments, the environment */
	char **argv = calloc(argc + envc + 2, sizeof(*argv)), **envp = argv + argc + 1, tty[128] = "";
	int in[2] = { -1, -1 }, out[2] = { -1, -1 }, err[2] = { -1, -1 }, report[2] = { -1, -1 }, master = -1, e = 0;
	sigset_t all, mask;
	pid_t pid = -1;
	char let_go = 0;

	if (!argv)
		xe_die("out of memory");
	for (uint32_t i = 0; i < argc + envc; i++) {
		p += strlen(p) + 1;
		*(i < argc ? &argv[i] : &envp[i - argc]) = p;
	}
	s->waiting = 0;
	if (flags & XE_START_PTY) {
		const uint8_t *w = s->start + 8;
		struct winsize ws = { xe_get16(w), xe_get16(w + 2), xe_get16(w + 4), xe_get16(w + 6) };
		const char *name;

		/*
		 * The slave is kept open here until the command has ended and its output was read: what a command wrote
		 * just before it exited is otherwise dropped with the slave's last close, before the master read it.
		 * The master is this process's alone (close-on-exec before the fork): a command that had it too would
		 * keep its own terminal from ever hanging up.
		 */
		if ((master = posix_openpt(O_RDWR | O_NOCTTY)) < 0 || fcntl(master, F_SETFD, FD_CLOEXEC) || grantpt(master) ||
		    unlockpt(master) || !(name = ptsname(master)) ||
		    strlen(name) >= sizeof(tty) || (s->slave = open(name, O_RDWR | O_NOCTTY | O_CLOEXEC)) < 0 || ioctl(master, TIOCSWINSZ, &ws))
			e = errno ? errno : EIO;
		else
			strcpy(tty, name);
	} else if (cloexec_pipe(in) || cloexec_pipe(out) || cloexec_pipe(err)) {
		e = errno;
	}
	if (out[0] >= 0 && s->st[XE_STDOUT].closed)	/* not wanted, said while it waited for the workspace: no reader from the start */
		close(out[0]), out[0] = -1;
	if (err[0] >= 0 && s->st[XE_STDERR].closed)
		close(err[0]), err[0] = -1;
	if (!e && cloexec_pipe(report))
		e = errno;
	/* no signal is taken between the fork and the child's own dispositions: one sent to it meanwhile waits for those */
	sigfillset(&all);
	sigprocmask(SIG_BLOCK, &all, &mask);
	if (!e && (pid = fork()) < 0)
		e = errno;
	if (!pid)
		child(report[1], *tty ? tty : NULL, (int[]){ in[0], out[1], err[1] }, cwd, argv, envp);
	free(argv);
	if (in[0] >= 0) close(in[0]);
	if (out[1] >= 0) close(out[1]);
	if (err[1] >= 0) close(err[1]);
	if (report[1] >= 0) close(report[1]);
	while (pid > 0 && read(report[0], &let_go, 1) < 0 && errno == EINTR)	/* its byte, or the pipe's end if it is gone already */
		;
	sigprocmask(SIG_SETMASK, &mask, NULL);
	if (e) {
		if (in[1] >= 0) close(in[1]);
		if (out[0] >= 0) close(out[0]);
		if (err[0] >= 0) close(err[0]);
		if (report[0] >= 0) close(report[0]);
		if (master >= 0) close(master);
		sess_fail(s, XE_SPAWN_ERRNO, (uint32_t)e);
		return;
	}
	s->pid = pid;
	s->pgid = let_go == 1 ? pid : 0;	/* (0: no group, and its error is on its way) */
	s->report = report[0];
	xe_nonblock_cloexec(s->report);
	if (flags & XE_START_PTY) {
		s->pty = 1;
		s->fd[XE_STDIN] = s->fd[XE_STDOUT] = master;
		xe_nonblock_cloexec(master);
		s->st[XE_STDERR].eof = 1;	/* the terminal is the command's stderr too */
	} else {
		s->fd[XE_STDIN] = in[1], s->fd[XE_STDOUT] = out[0], s->fd[XE_STDERR] = err[0];
		for (int k = 0; k < XE_STREAMS; k++)
			if (s->fd[k] >= 0)
				xe_nonblock_cloexec(s->fd[k]);
	}
	if (s->pty && s->st[XE_STDOUT].closed)	/* a terminal nobody wanted to hear from, likewise: it hangs up */
		out_shut(s, XE_STDOUT);
	if (s->signal)
		sess_signal(s, s->signal);
}

/* The workspace's helper, one at a time: every session that waits for the workspace takes its result. */
static int mount_start(void)
{
	char *argv[] = { XE_MOUNT_ARGV, NULL }, *envp[] = { "PATH=/usr/bin:/bin:/usr/sbin:/sbin", NULL };
	posix_spawnattr_t at;
	sigset_t all, none;
	int e;

	sigfillset(&all);
	sigemptyset(&none);
	posix_spawnattr_init(&at);
	posix_spawnattr_setsigdefault(&at, &all);
	posix_spawnattr_setsigmask(&at, &none);
	posix_spawnattr_setflags(&at, POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETSIGMASK);
	e = posix_spawn(&mount_pid, argv[0], NULL, &at, argv, envp);
	posix_spawnattr_destroy(&at);
	if (e)
		mount_pid = 0;
	return e;
}

static void mount_done(int status)
{
	uint32_t code = WIFEXITED(status) ? (uint32_t)WEXITSTATUS(status) : EINTR;

	mount_pid = 0;
	for (struct sess *s = sess; s < sess + MAX_SESS; s++) {
		if (!s->used || !s->waiting)
			continue;
		if (code)
			sess_fail(s, XE_SPAWN_ERRNO, code);
		else
			sess_spawn(s);
	}
}

/*
 * A child has ended. A command's is seen and left as it is (waitid, WNOWAIT): how it ended is read when it is waited
 * for, at its session's end (sess_exit), so that the number of its process group stays the session's to signal.
 */
static void reap(void)
{
	char drop[64];
	int status;

	while (read(chld[0], drop, sizeof(drop)) > 0)
		;
	if (mount_pid > 0 && waitpid(mount_pid, &status, WNOHANG) == mount_pid)
		mount_done(status);
	for (struct sess *s = sess; s < sess + MAX_SESS; s++) {
		siginfo_t info;

		if (!s->used || s->pid <= 0 || s->over)
			continue;
		memset(&info, 0, sizeof(info));	/* (with no child that has ended, waitid may leave it as it is) */
		if (waitid(P_PID, (id_t)s->pid, &info, WEXITED | WNOHANG | WNOWAIT) || info.si_pid != s->pid)
			continue;
		if (s->report >= 0)	/* gone before or at its exec: it may have said why */
			sess_report(s);
		if (!s->over)
			s->gone = s->over = 1;
	}
	for (size_t i = 0; i < strays;) {
		if (waitpid(stray[i], NULL, WNOHANG))
			stray[i] = stray[--strays];
		else
			i++;
	}
}

/* The session's last frame. A command that ran is waited for here, which says how it ended. */
static void sess_exit(struct sess *s)
{
	uint8_t p[8];
	int status;

	if (s->gone) {
		if (waitpid(s->pid, &status, WNOHANG) != s->pid)
			xe_die("the command of session %u had ended, and is not there to wait for", (unsigned)s->sid);
		s->pid = 0;
		s->kind = s->timed_out ? XE_TIMED_OUT : WIFEXITED(status) ? XE_EXITED : XE_SIGNALED;
		s->value = s->timed_out ? 0 : WIFEXITED(status) ? (uint32_t)WEXITSTATUS(status) : (uint32_t)WTERMSIG(status);
	}
	xe_put32(p, s->kind);
	xe_put32(p + 4, s->value);
	xe_ctl(&chan, XE_EXIT, 0, s->sid, p, 8);
	sess_free(s);
}

static void sess_timeout(struct sess *s)
{
	s->deadline = 0;
	if (s->report >= 0)
		sess_report(s);
	if (s->over) {	/* the command ended in time; what it left running still has its output open, and ends here */
		sess_signal(s, SIGKILL);
		sess_shut(s);
	} else if (!s->pid) {	/* not started */
		sess_fail(s, XE_TIMED_OUT, 0);
	} else if (s->report >= 0) {	/* not at its exec yet, and maybe held where no signal reaches it: its end is not waited for */
		sess_signal(s, SIGKILL);
		sess_fail(s, XE_TIMED_OUT, 0);
	} else {
		s->timed_out = 1;	/* said when the command has ended */
		sess_signal(s, SIGKILL);
		sess_shut(s);
	}
}

/* One round of a session's descriptors, after the wait. */
static void sess_pump(struct sess *s)
{
	struct xe_stream *in = &s->st[XE_STDIN];
	ssize_t n;

	if (s->report >= 0 && xe_ev_ready(s->report))
		sess_report(s);
	if (s->fd[XE_STDIN] >= 0 && in->len && xe_ev_ready(s->fd[XE_STDIN]) & XE_OUT) {
		n = xe_stream_drain(in, s->fd[XE_STDIN]);
		if (n > 0) {
			in->window += (uint32_t)n;
			xe_ctl32(&chan, XE_CREDIT, XE_STDIN, s->sid, (uint32_t)n);
		} else if (n < 0 && errno != EAGAIN && errno != EINTR) {	/* the command closed its stdin */
			if (!s->pty)
				shut(&s->fd[XE_STDIN]);
			xe_stream_close(in);
			xe_ctl(&chan, XE_CLOSE, XE_STDIN, s->sid, NULL, 0);
		}
	}
	if (s->fd[XE_STDIN] >= 0 && !s->pty && in->eof && !in->len)
		shut(&s->fd[XE_STDIN]);
	for (int k = XE_STDOUT; k <= XE_STDERR; k++) {
		struct xe_stream *o = &s->st[k];
		int ended = s->pty && s->gone;	/* a terminal's end: its command has ended and what it wrote is read */

		while (s->fd[k] >= 0 && xe_stream_room(o) && (ended || xe_ev_ready(s->fd[k]) & XE_IN)) {
			n = xe_stream_fill(o, s->fd[k]);
			if (n > 0 && ended)
				continue;
			if (n > 0 || (n < 0 && errno == EINTR) || (n < 0 && errno == EAGAIN && !ended))
				break;
			out_shut(s, k);
			o->eof = 1;
		}
		if (o->eof && !o->closed && !o->len) {
			o->closed = 1;
			xe_ctl(&chan, XE_CLOSE, (uint8_t)k, s->sid, NULL, 0);
		}
	}
	if (s->over && s->st[XE_STDOUT].closed && s->st[XE_STDERR].closed)
		sess_exit(s);
}

static uint32_t next_data(void *ctx, uint8_t *payload, uint8_t *stream, uint32_t *sid)
{
	(void)ctx;
	for (unsigned i = 1; i <= 2 * MAX_SESS; i++) {
		unsigned j = (rr + i) % (2 * MAX_SESS);
		struct sess *s = &sess[j / 2];
		uint32_t n = s->used ? xe_stream_frame(&s->st[XE_STDOUT + j % 2], payload) : 0;

		if (n) {
			rr = j;
			*stream = (uint8_t)(XE_STDOUT + j % 2);
			*sid = s->sid;
			return n;
		}
	}
	return 0;
}

static int on_start(const struct xe_frame *f)
{
	struct sess *s;
	uint32_t timeout;
	int e;

	if (!xe_start_ok(f->data, f->len))
		return -1;
	for (s = sess; s < sess + MAX_SESS && s->used; s++)
		;
	if (s == sess + MAX_SESS) {	/* as many commands as this agent runs at once */
		uint8_t p[8];

		xe_put32(p, XE_SPAWN_ERRNO);
		xe_put32(p + 4, EAGAIN);
		xe_ctl(&chan, XE_EXIT, 0, f->sid, p, 8);
		return 0;
	}
	memset(s, 0, sizeof(*s));
	s->used = 1;
	s->sid = f->sid;
	s->slave = s->report = -1;
	for (int k = 0; k < XE_STREAMS; k++) {
		s->fd[k] = -1;
		xe_stream_init(&s->st[k]);
	}
	if (!(s->start = malloc(f->len)))
		xe_die("out of memory");
	memcpy(s->start, f->data, f->len);
	timeout = xe_get32(f->data + 4);
	s->deadline = timeout ? xe_now_ms() + timeout + 1 : 0;	/* (the clock's milliseconds are whole: not before the limit has passed) */
	if (!(xe_get32(f->data) & XE_START_WORKSPACE)) {
		sess_spawn(s);
	} else if (!mount_pid && (e = mount_start()) != 0) {
		sess_fail(s, XE_SPAWN_ERRNO, (uint32_t)e);
	} else {
		s->waiting = 1;
	}
	return 0;
}

static int on_frame(void *ctx, const struct xe_frame *f)
{
	struct sess *s;
	uint32_t n;

	(void)ctx;
	if (f->type == XE_HELLO) {
		int r = xe_hello_recv(&chan, &hello, f);

		if (r == XE_PEER_NEW)	/* another broker: the commands of the one before are nobody's */
			for (s = sess; s < sess + MAX_SESS; s++)
				if (s->used)
					sess_kill(s);
		return r < 0 ? -1 : 0;
	}
	if (!hello.up)
		return 0;	/* from before the broker knew this agent */
	s = sess_find(f->sid);
	if (f->type == XE_START)
		return s ? -1 : on_start(f);
	if (f->type == XE_EXIT)
		return -1;
	if (!s)
		return 0;	/* the session is over: this frame and its EXIT passed each other */
	switch (f->type) {
	case XE_DATA:
		/* after the command closed its stdin, what was on its way is dropped (xe_stream_recv); after the sender's CLOSE, none may come */
		if (f->arg != XE_STDIN || (s->st[XE_STDIN].eof && !s->st[XE_STDIN].closed))
			return -1;
		return xe_stream_recv(&s->st[XE_STDIN], f->data, f->len);
	case XE_CREDIT:
		n = xe_get32(f->data);
		if (f->arg == XE_STDIN || n > XE_WINDOW - s->st[f->arg].credit)
			return -1;
		s->st[f->arg].credit += n;
		return 0;
	case XE_CLOSE:
		if (f->arg == XE_STDIN) {
			s->st[XE_STDIN].eof = 1;
		} else if (!(xe_get32(s->start) & XE_START_PTY && f->arg == XE_STDERR)) {
			/* the output is not wanted: the command writes to a closed pipe, or its terminal hangs up
			 * (a terminal's stderr is no stream of its own: its end was said at the start, and this says nothing new) */
			out_shut(s, f->arg);
			xe_stream_close(&s->st[f->arg]);
		}
		return 0;
	case XE_SIGNAL:
		n = xe_get32(f->data);
		if (!xe_signal_ok(n))
			return -1;
		if (s->report >= 0)	/* (what kept it from its exec, if something did: then there is nothing to signal) */
			sess_report(s);
		if (s->pid)
			sess_signal(s, (int)n);
		else if (n == SIGKILL && s->waiting)	/* a command that is not to live is not started when the workspace is there */
			sess_fail(s, XE_SIGNALED, SIGKILL);
		else
			s->signal = (int)n;
		return 0;
	default: {	/* XE_WINCH */
		struct winsize ws = { xe_get16(f->data), xe_get16(f->data + 2), xe_get16(f->data + 4), xe_get16(f->data + 6) };

		if (s->pty && s->fd[XE_STDOUT] >= 0)
			ioctl(s->fd[XE_STDOUT], TIOCSWINSZ, &ws);	/* the terminal tells its foreground processes: SIGWINCH */
		else if (!s->pid)
			memcpy(s->start + 8, f->data, 8);	/* not started yet: the size it starts with */
		return 0;
	}
	}
}

static void on_signal(int sig)
{
	int e = errno;

	if (sig != SIGCHLD)
		ending = 1;
	(void)!write(chld[1], "", 1);
	errno = e;
}

/* Open the device and say HELLO. A device that cannot be opened ends the agent: launchd starts it again. */
static void chan_open(void)
{
	int fd = xe_chan_open(chan_path);

	if (fd < 0)
		xe_die("%s: %s", chan_path, strerror(errno));
	xe_link_init(&chan, fd);
	xe_hello_open(&chan, &hello);
}

/* The broker closed its device, or what came from it is no frame: its commands end, and the device is opened anew. */
static void chan_reset(const char *why)
{
	xe_log("%s: %s", chan_path, why);
	for (struct sess *s = sess; s < sess + MAX_SESS; s++)
		if (s->used)
			sess_kill(s);
	xe_ev_set(chan.fd, 0);
	close(chan.fd);
	xe_link_free(&chan);
	chan_open();
}

int main(int argc, char **argv)
{
	struct sigaction sa = { .sa_handler = on_signal, .sa_flags = SA_RESTART | SA_NOCLDSTOP };
	int gui = 0, i = 1, fd;

	xe_prog = "xnu-agentd";
	if (i < argc && !strcmp(argv[i], "--gui"))
		gui = 1, i++;
	if (i < argc && argv[i][0] != '-')
		chan_path = argv[i++];
	if (i != argc) {
		fprintf(stderr, "usage: xnu-agentd [--gui] [DEVICE]\n");
		return 2;
	}
	fd = open("/dev/null", O_RDWR);	/* 0, 1 and 2 are open: no pipe of a command's gets their numbers */
	while (fd >= 0 && fd < 3)
		fd = dup(fd);
	if (fd >= 3)
		close(fd);
	signal(SIGPIPE, SIG_IGN);
	if (pipe(chld))
		xe_die("pipe: %s", strerror(errno));
	xe_nonblock_cloexec(chld[0]);
	xe_nonblock_cloexec(chld[1]);
	sigaction(SIGCHLD, &sa, NULL);
	sigaction(SIGTERM, &sa, NULL);	/* launchd's way to end a job: the commands, each in a process group of its own, end with it */
	sigaction(SIGINT, &sa, NULL);
	sigaction(SIGHUP, &sa, NULL);
	if (gui)
		xe_gui_wait();
	xe_ev_init();
	chan_open();
	if (geteuid() == 0) {	/* as the device's owner, the user the commands are for */
		struct stat st;
		gid_t gid;

		if (fstat(chan.fd, &st) || !st.st_uid)
			xe_die("%s: no user owns it", chan_path);
		gid = st.st_gid;
		if (setgroups(1, &gid) || setgid(gid) || setuid(st.st_uid))
			xe_die("cannot become user %u: %s", (unsigned)st.st_uid, strerror(errno));
	}
	for (;;) {
		int64_t now = xe_now_ms(), next = 0;
		int sendable = xe_link_queued(&chan), r;

		for (struct sess *s = sess; s < sess + MAX_SESS; s++) {
			if (!s->used)
				continue;
			if (s->deadline && (!next || s->deadline < next))
				next = s->deadline;
			for (int k = XE_STDOUT; k <= XE_STDERR; k++) {
				struct xe_stream *o = &s->st[k];

				sendable |= o->len && o->credit;
				if (s->fd[k] >= 0 && !(s->pty && k == XE_STDOUT))
					xe_ev_set(s->fd[k], xe_stream_room(o) ? XE_IN : 0);
			}
			if (s->report >= 0)
				xe_ev_set(s->report, XE_IN);
			if (s->pty && s->fd[XE_STDOUT] >= 0)
				xe_ev_set(s->fd[XE_STDOUT], (xe_stream_room(&s->st[XE_STDOUT]) ? XE_IN : 0) | (s->st[XE_STDIN].len ? XE_OUT : 0));
			else if (s->fd[XE_STDIN] >= 0)
				xe_ev_set(s->fd[XE_STDIN], s->st[XE_STDIN].len ? XE_OUT : 0);
			/* (a terminal whose command has ended is read without waiting: sess_pump) */
			if (s->pty && s->gone && s->fd[XE_STDOUT] >= 0 && xe_stream_room(&s->st[XE_STDOUT]))
				next = now;
			if (s->over && s->st[XE_STDOUT].closed && s->st[XE_STDERR].closed)
				next = now;
			if ((s->st[XE_STDOUT].eof && !s->st[XE_STDOUT].closed && !s->st[XE_STDOUT].len) ||
			    (s->st[XE_STDERR].eof && !s->st[XE_STDERR].closed && !s->st[XE_STDERR].len))
				next = now;
		}
		xe_ev_set(chld[0], XE_IN);
		xe_ev_set(chan.fd, XE_IN | (sendable ? XE_OUT : 0));
		xe_ev_wait(xe_wait_ms(now, next));

		if (ending) {
			for (struct sess *s = sess; s < sess + MAX_SESS; s++)
				if (s->used)
					sess_kill(s);
			return 0;
		}
		if (xe_ev_ready(chld[0]))
			reap();
		if (xe_ev_ready(chan.fd) & XE_IN && (r = xe_link_read(&chan, on_frame, NULL)) != XE_OK) {
			chan_reset(xe_link_why(r));
			continue;
		}
		now = xe_now_ms();
		for (struct sess *s = sess; s < sess + MAX_SESS; s++) {
			if (s->used && s->deadline && s->deadline <= now)
				sess_timeout(s);
			if (s->used)
				sess_pump(s);
		}
		if (xe_ev_ready(chan.fd) & XE_OUT && xe_link_write(&chan, next_data, NULL) != XE_OK)
			chan_reset(xe_link_why(XE_ERR));
	}
}
