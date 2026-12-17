#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# xnu-exec-v1's programs (tools/agent) on this host, Linux or a Mac, with AddressSanitizer and
# UndefinedBehaviorSanitizer: the shared part by itself (core_test.c), then xnu-broker and xnu-agentd as they are but
# for the channel's device, which is a socket of the test's (chan_sock.c), each against the test and both together
# (test_agent.py). On a Mac the workspace's helper as well, with the test's files and a stand-in mount_nfs.
# A warning is an error. Any compiler (CC); python3.
set -euo pipefail
D=$(cd "$(dirname "$0")" && pwd)
W=${W:-$D/build}; mkdir -p "$W"
SAN="-O1 -g -fsanitize=address,undefined -fno-sanitize-recover=undefined -Wall -Wextra -Werror"
[ "$(uname -s)" != Darwin ] || SAN="$SAN -mmacosx-version-min=11.0"	# as the Makefile builds them for the hosted system
build() { local out=$1; shift; "${CC:-cc}" $SAN "$@" -o "$W/$out"; }
build core_test "$D/core_test.c" "$D/../xnu_exec.c"
build xnu-broker "$D/../xnu-broker.c" "$D/../xnu_exec.c" "$D/chan_sock.c"
build xnu-agentd -include "$D/agentd_test.h" "$D/../xnu-agentd.c" "$D/../agentd_gui.c" "$D/../xnu_exec.c" "$D/chan_sock.c"
"${CC:-cc}" -O1 -Wall -Wextra -Werror "$D/winch.c" -o "$W/winch"
if [ "$(uname -s)" = Darwin ]; then
  build xnu-mount-workspace -include "$D/mount_test.h" "$D/../xnu-mount-workspace.c"
fi
# the programs as they are installed build without a warning too
mkdir -p "$W/real"
make -s -C "$D/.." O="$W/real" CFLAGS="-O2 -Werror"
"$W/core_test"
XNU_AGENT_BUILD=$W python3 "$D/test_agent.py" "$@"
