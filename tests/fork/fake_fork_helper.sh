#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
set -eu

usage() {
    echo "usage: fake_fork_helper.sh net-up N | net-down N | spawn N DIR CMD..." >&2
    exit 2
}

if [ -z "${FAKE_HELPER_STATE:-}" ]; then
    echo "fake_fork_helper: FAKE_HELPER_STATE is not set" >&2
    exit 2
fi
[ $# -ge 2 ] || usage
cmd=$1
n=$2
case $n in
    ''|*[!0-9]*)
        echo "fake_fork_helper: N must be a number from 0 to 1023" >&2
        exit 2
        ;;
esac
if [ "$((10#$n))" -gt 1023 ]; then
    echo "fake_fork_helper: N must be a number from 0 to 1023" >&2
    exit 2
fi
marker=$FAKE_HELPER_STATE/net-$n

case $cmd in
    net-up)
        [ $# -eq 2 ] || usage
        if [ -e "$marker" ]; then
            echo "fake_fork_helper: net-up $n: $marker exists" >&2
            exit 1
        fi
        : > "$marker"
        ;;
    net-down)
        [ $# -eq 2 ] || usage
        rm -f "$marker"
        ;;
    spawn)
        [ $# -ge 4 ] || usage
        dir=$3
        if [ ! -d "$dir" ]; then
            echo "fake_fork_helper: spawn $n: $dir is not a directory" >&2
            exit 1
        fi
        if [ ! -e "$marker" ]; then
            echo "fake_fork_helper: spawn $n: $marker does not exist" >&2
            exit 1
        fi
        shift 3
        exec "$@"
        ;;
    *)
        usage
        ;;
esac
