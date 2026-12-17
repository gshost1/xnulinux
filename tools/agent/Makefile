# SPDX-License-Identifier: GPL-2.0-only
# xnu-exec-v1's programs: for the Linux host xnu-broker; for the hosted system (built on a Mac) xnu-agentd and the
# workspace's helper. O= puts them elsewhere. The tests build their own (test/run.sh).
O ?= .
CFLAGS ?= -O2 -g
# what a caller's CFLAGS do not replace: the warnings, and the oldest hosted system the programs run on
FLAGS = -Wall -Wextra
CORE = xnu_exec.c chan_dev.c

# `make` builds what this system runs; `make host` and `make hosted` say which.
ifeq ($(shell uname -s),Linux)
all: host
else
FLAGS += -mmacosx-version-min=11.0
all: hosted
endif
host: $(O)/xnu-broker
hosted: $(O)/xnu-agentd $(O)/xnu-mount-workspace

$(O)/xnu-broker: xnu-broker.c $(CORE) xnu_exec.h
	$(CC) $(CFLAGS) $(FLAGS) -o $@ xnu-broker.c $(CORE)
$(O)/xnu-agentd: xnu-agentd.c agentd_gui.c $(CORE) xnu_exec.h
	$(CC) $(CFLAGS) $(FLAGS) -o $@ xnu-agentd.c agentd_gui.c $(CORE)
$(O)/xnu-mount-workspace: xnu-mount-workspace.c
	$(CC) $(CFLAGS) $(FLAGS) -o $@ xnu-mount-workspace.c

clean:
	rm -f $(O)/xnu-broker $(O)/xnu-agentd $(O)/xnu-mount-workspace
.PHONY: all host hosted clean
