// SPDX-License-Identifier: GPL-2.0-only
/*
 * xnu-mount-workspace: in the hosted system, as root, mounts the host's workspace at /workspace.
 *
 *   /usr/local/libexec/xnu-mount-workspace          (no argument: one is an error)
 *
 * The one thing the hosted system's user may do as root (sudoers.d/xnulinux-workspace), so nothing here is the
 * caller's to choose: what is mounted, from where and how is in root's /etc/xnulinux/workspace.conf,
 *
 *   server=192.168.77.1       the host: an IPv4 address on a network this system is directly on, not its own
 *   export=/workspace         the path the host exports
 *   generation=7              the lease this workspace is of, a number that only grows (not 0)
 *
 * and the mount's options are fixed: NFSv4.0 over TCP to port 2049, no ACLs, no set-user-ID files, no devices (and
 * the file locks the server keeps: XNU's NFS refuses a version 4 mount without them). The highest
 * generation mounted so far is kept in /var/db/xnulinux/workspace.generation, and a configuration of an older one is
 * refused: put back, an old lease's configuration mounts nothing. What this helper has mounted, once mount_nfs has
 * said it is, is kept in /var/db/xnulinux/workspace.mounted (server:export), and only what is there and on that
 * record is the helper's own. Mounted already, by this generation: nothing to do. Mounted by an older generation:
 * that workspace is a lease's that is over, and is unmounted, by force, for this one. Anything else mounted there is
 * left alone, another NFS mount too (somebody's own, or one after a mount of this helper's that failed), and nothing
 * is mounted over it. One call at a time does all this (a lock in /var/db/xnulinux, which mount_nfs holds with the
 * helper): the agent's and anybody's own `sudo xnu-mount-workspace` do not meet in the middle.
 *
 * Exit status: 0 with the workspace mounted, otherwise an errno of this system: EINVAL (an argument, or the
 * configuration), EPERM (not root, or a file that is not root's alone to write), ENOENT (no configuration),
 * EADDRNOTAVAIL (the server is not on a directly connected network), ESTALE (an older generation), EBUSY (something
 * else is mounted there, or this generation's workspace from another place), what the unmount of an older
 * generation's failed with, what mount_nfs exited with, or EINTR (a signal ended mount_nfs).
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <netinet/in.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mount.h>
#include <sys/param.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef XMW_CONF	/* (the tests have their own places and owner: test/mount_test.h) */
#define XMW_CONF "/etc/xnulinux/workspace.conf"
#define XMW_STATE_DIR "/var/db/xnulinux"
#define XMW_MOUNTPOINT "/workspace"
#define XMW_MOUNT_NFS "/sbin/mount_nfs"
#define XMW_OWNER 0
#define XMW_STATFS statfs	/* what is mounted where */
#define XMW_UNMOUNT unmount
#endif
#define XMW_OPTIONS "vers=4.0,tcp,port=2049,noacl,nosuid,nodev"

static void fail(int code, const char *fmt, ...) __attribute__((format(printf, 2, 3), noreturn));
static void fail(int code, const char *fmt, ...)
{
	va_list ap;

	fputs("xnu-mount-workspace: ", stderr);
	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
	exit(code);
}

/* A file of root's that no one else can write, read whole (it is small). 0 with *text NULL: there is none. */
static void read_owned(const char *path, char **text)
{
	static char buf[3][4097];	/* (the configuration, the generation, what is mounted) */
	static int used;
	struct stat st;
	ssize_t n;
	int fd = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);

	*text = NULL;
	if (fd < 0 && errno == ENOENT)
		return;
	if (fd < 0 || fstat(fd, &st))
		fail(errno, "%s: %s", path, strerror(errno));
	if (!S_ISREG(st.st_mode) || st.st_uid != (uid_t)XMW_OWNER || st.st_mode & 022)
		fail(EPERM, "%s: not a file of root's that only root can write", path);
	n = read(fd, buf[used], sizeof(buf[0]));
	if (n < 0)
		fail(errno, "%s: %s", path, strerror(errno));
	if (n == sizeof(buf[0]))
		fail(EINVAL, "%s: too long", path);
	close(fd);
	buf[used][n] = 0;
	if (strlen(buf[used]) != (size_t)n)
		fail(EINVAL, "%s: a 0 byte", path);
	*text = buf[used++];
}

/* A line, as a file of root's that is there whole or not at all, and on the disk when this returns */
static void write_owned(const char *path, const char *line)
{
	char tmp[MAXPATHLEN];
	int fd;

	snprintf(tmp, sizeof(tmp), "%s.new", path);
	if ((fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0644)) < 0 || dprintf(fd, "%s\n", line) < 0 ||
	    fchmod(fd, 0644) || fsync(fd) || close(fd) || rename(tmp, path))
		fail(errno, "%s: %s", path, strerror(errno));
}

static uint64_t generation(const char *path, const char *s)
{
	uint64_t v = 0;

	if (!*s)
		fail(EINVAL, "%s: no generation", path);
	for (; *s; s++) {
		if (*s < '0' || *s > '9' || v > (UINT64_MAX - (uint64_t)(*s - '0')) / 10)
			fail(EINVAL, "%s: the generation is not a number", path);
		v = v * 10 + (uint64_t)(*s - '0');
	}
	if (!v)
		fail(EINVAL, "%s: generation 0", path);
	return v;
}

/* The host is the other end of a network this system is directly on: not this system, not somewhere a router leads. */
static void server_ok(const char *server)
{
	struct ifaddrs *all, *i;
	struct in_addr a;

	if (inet_pton(AF_INET, server, &a) != 1)
		fail(EINVAL, XMW_CONF ": server is not an IPv4 address");
	if (getifaddrs(&all))
		fail(errno, "getifaddrs: %s", strerror(errno));
	for (i = all; i; i = i->ifa_next) {
		uint32_t own, mask;

		if (!i->ifa_addr || i->ifa_addr->sa_family != AF_INET || !i->ifa_netmask || i->ifa_flags & IFF_LOOPBACK || !(i->ifa_flags & IFF_UP))
			continue;
		own = ((struct sockaddr_in *)(void *)i->ifa_addr)->sin_addr.s_addr;
		mask = ((struct sockaddr_in *)(void *)i->ifa_netmask)->sin_addr.s_addr;
		if (mask && own != a.s_addr && (own & mask) == (a.s_addr & mask)) {
			freeifaddrs(all);
			return;
		}
	}
	fail(EADDRNOTAVAIL, XMW_CONF ": server %s is not on a network this system is directly on", server);
}

static void export_ok(const char *e)
{
	if (*e != '/' || strlen(e) > 255 || strstr(e, "..") || e[strspn(e, "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/-")])
		fail(EINVAL, XMW_CONF ": export is not a plain absolute path");
}

int main(int argc, char **argv)
{
	const char *server = NULL, *export = NULL, *gen = NULL;
	const char *state = XMW_STATE_DIR "/workspace.generation", *record = XMW_STATE_DIR "/workspace.mounted";
	char *conf, *old, *mounted, *line, *next, from[320], number[24];
	uint64_t now, before = 0;
	struct statfs fs;
	int lock, status;
	pid_t pid;

	(void)argv;
	if (argc != 1)
		fail(EINVAL, "takes no argument");
	if (geteuid() != (uid_t)XMW_OWNER)
		fail(EPERM, "not root");
	read_owned(XMW_CONF, &conf);
	if (!conf)
		fail(ENOENT, XMW_CONF ": no configuration");
	for (line = conf; *line; line = next) {
		const char **to;
		char *eq;

		next = line + strcspn(line, "\n");
		if (*next)
			*next++ = 0;
		if (!*line || *line == '#')
			continue;
		if (!(eq = strchr(line, '=')))
			fail(EINVAL, XMW_CONF ": not NAME=value: %s", line);
		*eq = 0;
		to = !strcmp(line, "server") ? &server : !strcmp(line, "export") ? &export : !strcmp(line, "generation") ? &gen : NULL;
		if (!to || *to)
			fail(EINVAL, XMW_CONF ": %s: %s", to ? "said twice" : "not a setting", line);
		*to = eq + 1;
	}
	if (!server || !export || !gen)
		fail(EINVAL, XMW_CONF ": server, export and generation are all needed");
	server_ok(server);
	export_ok(export);
	now = generation(XMW_CONF, gen);
	/* from here to the end one call at a time. mount_nfs has the lock too (no O_CLOEXEC): should this process be ended
	 * while it waits for it, the next call still waits until that mount has come to its end */
	if (mkdir(XMW_STATE_DIR, 0755) && errno != EEXIST)
		fail(errno, "%s: %s", XMW_STATE_DIR, strerror(errno));
	if ((lock = open(XMW_STATE_DIR "/workspace.lock", O_RDWR | O_CREAT | O_NOFOLLOW, 0600)) < 0 || flock(lock, LOCK_EX))
		fail(errno, "%s: %s", XMW_STATE_DIR "/workspace.lock", strerror(errno));
	read_owned(state, &old);
	if (old) {
		old[strcspn(old, "\n")] = 0;
		before = generation(state, old);
	}
	if (now < before)
		fail(ESTALE, XMW_CONF ": generation %llu is older than %llu, which was mounted", (unsigned long long)now, (unsigned long long)before);
	read_owned(record, &mounted);
	if (mounted)
		mounted[strcspn(mounted, "\n")] = 0;
	snprintf(from, sizeof(from), "%s:%s", server, export);
	if (XMW_STATFS(XMW_MOUNTPOINT, &fs))
		fail(errno, "%s: %s", XMW_MOUNTPOINT, strerror(errno));
	if (!strcmp(fs.f_mntonname, XMW_MOUNTPOINT)) {	/* a file system is mounted there */
		/* the helper's own is an NFS mount that is on its record, written when it was mounted: nothing else is its to
		 * take for the workspace or to unmount, and this generation's is from where the configuration says */
		if (strcmp(fs.f_fstypename, "nfs") || !mounted || strcmp(fs.f_mntfromname, mounted) || (now == before && strcmp(fs.f_mntfromname, from)))
			fail(EBUSY, "%s: %s (%s) is mounted there", XMW_MOUNTPOINT, fs.f_mntfromname, fs.f_fstypename);
		if (now == before)
			return 0;
		/* an older generation's: what is open in it belongs to a lease that is over */
		if (XMW_UNMOUNT(XMW_MOUNTPOINT, MNT_FORCE))
			fail(errno, "%s: the workspace of generation %llu is not unmounted: %s", XMW_MOUNTPOINT, (unsigned long long)before, strerror(errno));
	}
	/* nothing of this helper's is mounted now, and whatever becomes of the mount, an older generation is refused from here on */
	if (unlink(record) && errno != ENOENT)
		fail(errno, "%s: %s", record, strerror(errno));
	snprintf(number, sizeof(number), "%llu", (unsigned long long)now);
	write_owned(state, number);
	if ((pid = fork()) < 0)
		fail(errno, "fork: %s", strerror(errno));
	if (!pid) {
		execve(XMW_MOUNT_NFS, (char *[]){ "mount_nfs", "-o", XMW_OPTIONS, from, XMW_MOUNTPOINT, NULL }, (char *[]){ NULL });
		status = errno;
		fprintf(stderr, "xnu-mount-workspace: %s: %s\n", XMW_MOUNT_NFS, strerror(status));
		_exit(status);
	}
	while (waitpid(pid, &status, 0) < 0)
		if (errno != EINTR)
			fail(errno, "waitpid: %s", strerror(errno));
	if (!WIFEXITED(status))
		fail(EINTR, "%s: ended by signal %d", XMW_MOUNT_NFS, WTERMSIG(status));
	if (WEXITSTATUS(status))
		return WEXITSTATUS(status);	/* (it has said why) */
	write_owned(record, from);
	return 0;
}
