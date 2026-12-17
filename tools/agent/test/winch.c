// SPDX-License-Identifier: GPL-2.0-only
/* A command for the tests' terminals: says what its terminal is, then its size again at each SIGWINCH. */
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <sys/ioctl.h>
#include <unistd.h>

static volatile sig_atomic_t winched;

static void on_winch(int sig)
{
	(void)sig;
	winched = 1;
}

int main(void)
{
	struct winsize w = { 0 };
	sigset_t winch, others;
	int tty = open("/dev/tty", O_RDWR);	/* the controlling terminal, when there is one */

	signal(SIGWINCH, on_winch);
	sigemptyset(&winch);
	sigaddset(&winch, SIGWINCH);
	sigprocmask(SIG_BLOCK, &winch, &others);	/* taken only in sigsuspend: none comes between the test and the wait */
	ioctl(0, TIOCGWINSZ, &w);
	printf("size %d %d tty %d%d%d controlling %d leader %d\n", w.ws_row, w.ws_col, isatty(0), isatty(1), isatty(2), tty >= 0, getsid(0) == getpid());
	fflush(stdout);
	for (;;) {
		while (!winched)
			sigsuspend(&others);
		winched = 0;
		ioctl(0, TIOCGWINSZ, &w);
		printf("size %d %d\n", w.ws_row, w.ws_col);
		fflush(stdout);
	}
}
