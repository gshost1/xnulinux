/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * The tests' xnu-mount-workspace (run.sh: -include): its files and mount_nfs are the test's, "root" is whoever runs
 * it, and what is mounted at the mount point is what the test's file "mounted" says ("TYPE FROM"; without the file,
 * what the system says). An unmount is written down in "unmounted" and takes "mounted" away; with a file
 * "unmount-fails" it fails.
 */
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/param.h>
#include <unistd.h>

static int test_statfs(const char *path, struct statfs *fs)
{
	FILE *f = fopen("mounted", "r");

	if (!f)
		return statfs(path, fs);
	memset(fs, 0, sizeof(*fs));
	if (fscanf(f, "%15s %1023s", fs->f_fstypename, fs->f_mntfromname) != 2)
		abort();
	fclose(f);
	strlcpy(fs->f_mntonname, path, sizeof(fs->f_mntonname));
	return 0;
}

static int test_unmount(const char *path, int flags)
{
	FILE *f = fopen("unmounted", "a");

	if (!f)
		abort();
	fprintf(f, "%s %s\n", path, flags == MNT_FORCE ? "by force" : "not by force");
	fclose(f);
	if (!access("unmount-fails", F_OK)) {
		errno = EBUSY;
		return -1;
	}
	return remove("mounted");
}

#define XMW_CONF "workspace.conf"
#define XMW_STATE_DIR "state"
#define XMW_MOUNTPOINT getenv("XMW_TEST_MOUNTPOINT")
#define XMW_MOUNT_NFS "./mount_nfs"
#define XMW_OWNER getuid()
#define XMW_STATFS test_statfs
#define XMW_UNMOUNT test_unmount
