/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * The tests' xnu-agentd (run.sh: -include). The workspace's helper is ./mount-helper, where the test started the
 * agent. And a command whose path has "held-before-exec" in it first waits, in the child, for the test to open the
 * FIFO ./exec-gate: the stand-in for an exec that waits on a file server that does not answer. With
 * "with-a-child" in the path too it first has a child of its own, in its process group, which says its pid on its
 * stdout and stays: the stand-in for what a command has started by the time the agent learns of its exec.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static inline int test_execve(const char *path, char *const argv[], char *const envp[])
{
	if (strstr(path, "held-before-exec")) {
		int gate;

		if (strstr(path, "with-a-child")) {
			pid_t child = fork();

			if (!child) {
				dprintf(1, "%d\n", (int)getpid());
				for (;;)
					pause();
			}
		}
		gate = open("exec-gate", O_RDONLY);	/* until the test opens it to write */
		if (gate >= 0)
			close(gate);
	}
	return execve(path, argv, envp);
}

#define execve test_execve
#define XE_MOUNT_ARGV "./mount-helper"
