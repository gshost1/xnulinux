// SPDX-License-Identifier: MIT
/*
 * The channel's device: /dev/xnu-chan1 on the host (fki-ko/fki_chan.c), /dev/xnuchan1 in the hosted system
 * (kexts/XnuChan). One process has it at a time: a second open fails with EBUSY. A write while the other end is not
 * open fails with EPIPE; the hosted system's device raises SIGPIPE for it as a pipe does, unless told not to.
 * (The tests put a socket in the device's place: test/chan_sock.c.)
 */
#include "xnu_exec.h"
#include <fcntl.h>
#include <unistd.h>

int xe_chan_open(const char *path)
{
	int fd = open(path, O_RDWR | O_NONBLOCK | O_CLOEXEC);

#ifdef F_SETNOSIGPIPE
	if (fd >= 0 && fcntl(fd, F_SETNOSIGPIPE, 1) < 0) {
		close(fd);
		return -1;
	}
#endif
	return fd;
}
