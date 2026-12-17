// SPDX-License-Identifier: GPL-2.0-only
/*
 * xnu-agentd --gui: wait until the desktop is there before the device is opened, so that the host's HELLO means a
 * command can use the window server at once. There: this process is in a login session that is on the console, whose
 * login is done and whose screen is not locked, and the Dock has a window on the screen.
 *
 * CoreGraphics and CoreFoundation are loaded here, at run time, when --gui asks for them: xnu-agentd itself links
 * against the C library alone, and the same program runs where there is no window server and neither framework
 * (PureDarwin). The session dictionary's keys are the strings CGSession.h's kCGSession*Key macros stand for;
 * CGSSessionScreenIsLocked is the one loginwindow sets while the screen is locked.
 */
#include "xnu_exec.h"
#ifdef __APPLE__
#include <dlfcn.h>
#include <time.h>

typedef const void *ref;	/* a CFTypeRef */

static void *sym(void *lib, const char *name)
{
	void *p = dlsym(lib, name);

	if (!p)
		xe_die("--gui: no %s: %s", name, dlerror());
	return p;
}

static void *lib(const char *path)
{
	void *l = dlopen(path, RTLD_NOW | RTLD_LOCAL);

	if (!l)
		xe_die("--gui: %s", dlerror());
	return l;
}

void xe_gui_wait(void)
{
	void *cf = lib("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation");
	void *cg = lib("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics");
	ref (*session)(void) = sym(cg, "CGSessionCopyCurrentDictionary");
	ref (*windows)(uint32_t, uint32_t) = sym(cg, "CGWindowListCopyWindowInfo");
	ref (*string)(ref, const char *, uint32_t) = sym(cf, "CFStringCreateWithCString");
	ref (*value)(ref, ref) = sym(cf, "CFDictionaryGetValue");
	long (*count)(ref) = sym(cf, "CFArrayGetCount");
	ref (*at)(ref, long) = sym(cf, "CFArrayGetValueAtIndex");
	unsigned char (*equal)(ref, ref) = sym(cf, "CFEqual");
	void (*release)(ref) = sym(cf, "CFRelease");
	ref yes = *(ref *)sym(cf, "kCFBooleanTrue");
	enum { utf8 = 0x08000100, on_screen = 1 };	/* kCFStringEncodingUTF8, kCGWindowListOptionOnScreenOnly */
	ref on_console = string(NULL, "kCGSSessionOnConsoleKey", utf8), login_done = string(NULL, "kCGSessionLoginDoneKey", utf8);
	ref locked = string(NULL, "CGSSessionScreenIsLocked", utf8), owner = string(NULL, "kCGWindowOwnerName", utf8);
	ref dock = string(NULL, "Dock", utf8);

	for (;;) {
		struct timespec t = { 0, 200 * 1000 * 1000 };
		ref s = session(), w;
		int ready = s && value(s, on_console) == yes && value(s, login_done) == yes && value(s, locked) != yes, found = 0;

		if (s)
			release(s);
		if (ready && (w = windows(on_screen, 0)) != NULL) {
			for (long i = count(w); i-- > 0 && !found;) {
				ref name = value(at(w, i), owner);

				found = name && equal(name, dock);
			}
			release(w);
		}
		if (found)
			return;
		nanosleep(&t, NULL);	/* the session's state has no descriptor to wait on */
	}
}
#else
void xe_gui_wait(void)
{
	xe_die("--gui: this system has no window server");
}
#endif
