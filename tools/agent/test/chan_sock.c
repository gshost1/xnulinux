// SPDX-License-Identifier: GPL-2.0-only
/*
 * In the tests, the channel's device (../chan_dev.c) is a socket the test listens on: an open is a connection to it,
 * and the test is the other end, or carries the bytes to the other program's connection as the device would
 * (test_agent.py).
 */
#include "../xnu_exec.h"
#include <errno.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

int xe_chan_open(const char *path)
{
	struct sockaddr_un a = { .sun_family = AF_UNIX };
	int fd = socket(AF_UNIX, SOCK_STREAM, 0), e;

	strncpy(a.sun_path, path, sizeof(a.sun_path) - 1);
	if (fd < 0 || connect(fd, (struct sockaddr *)&a, sizeof(a))) {
		e = errno;
		if (fd >= 0)
			close(fd);
		errno = e;
		return -1;
	}
	xe_nonblock_cloexec(fd);
	return fd;
}
