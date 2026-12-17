#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# scripts/vm-xnu-build.sh up to its clone of macOS-DroidVM (VM_XNU_BUILD_STOP_AFTER=clone), or up to its Command Line
# Tools fetch (=fetch: every python3 a stand-in, nothing is built).
# PATH is $T/bin, $T/tools (the tools the script checks for: stand-ins, one left out when a test says so) and $T/sys
# (dirname, sed, mkdir, rm, mv, find, grep and sleep, links to the real ones). $LLVM21_DIR is $T/llvm, whose bin/clang is
# a stand-in. git is a stand-in: clone makes its last argument a directory with a .git in it, checkout fails (status
# 128) while $T/checkout-fails exists, and rev-parse HEAD prints $T/head (fails, status 128, when there is none); diff
# and "checkout -q -- ." are the real git's, on real repositories the test makes. python3's fetch call fails (status 7)
# as many more times as $T/fetch-fails says.
. "$(dirname "$0")/lib.sh"
sandbox_repo tools/cloud/vm/build-disk-linux.lock
S=$T/repo/scripts/vm-xnu-build.sh; LOCK=$T/repo/tools/cloud/vm/build-disk-linux.lock
PIN=$(sed -n 's/^DROIDVM_COMMIT=//p' "$REPO/tools/cloud/vm/build-disk-linux.lock")
OTHER=0123456789abcdef0123456789abcdef01234567
mkdir -p "$T/sys" "$T/tools" "$T/llvm/bin"
for c in dirname sed mkdir rm mv find grep sleep; do ln -s "$(command -v $c)" "$T/sys/$c"; done
ln -s "$(command -v git)" "$T/realgit"
stub git <<'EOF2'
case $1 in
  clone) for a; do :; done; mkdir -p "$a/.git";;
  -C) case $3 in
    diff) exec "$T/realgit" "$@";;
    checkout) [ "$5" != -- ] || exec "$T/realgit" "$@"; [ ! -e "$T/checkout-fails" ] || { echo "fatal: reference is not a tree" >&2; exit 128; };;
    rev-parse) [ -f "$T/head" ] || exit 128; echo "$(< "$T/head")";;
  esac;;
esac
EOF2
for c in cmake ninja 7z; do stub $c "$T/tools" < /dev/null; done
stub python3 "$T/tools" <<'EOF2'
case "$*" in *'setup-appleclang.py fetch '*)
  n=0; [ ! -f "$T/fetch-fails" ] || n=$(< "$T/fetch-fails")
  [ "$n" = 0 ] || { echo $((n - 1)) > "$T/fetch-fails"; echo "ConnectionResetError: [Errno 104] Connection reset by peer" >&2; exit 7; };;
esac
EOF2
stub clang "$T/llvm/bin" < /dev/null
D=$HOME/w/dvm
run() {	# run [VAR=VALUE...]: the script up to its clone; $s its status, $T/err its stderr
  : > "$T/calls"
  env -i HOME="$HOME" PATH="$T/bin:$T/tools:$T/sys" LLVM21_DIR="$T/llvm" VM_XNU_BUILD_STOP_AFTER=clone "$@" \
    /bin/bash "$S" > "$T/out" 2> "$T/err"
  s=$?
}
gits() { [ "$(grep '^git ' "$T/calls")" = "$1" ]; }
one_line() { [ "$(wc -l < "$T/err")" -eq 1 ] && grep -q -- "$1" "$T/err"; }

run
check 'a fresh host: status 0' [ $s = 0 ]
check '... a clone, then a checkout of exactly the lock'"'"'s commit, and no other git call' \
  gits "$(printf 'git clone -q https://github.com/Droid-VM/macOS-DroidVM dvm.tmp\ngit -C dvm.tmp checkout -q --detach %s' "$PIN")"
check '... the checkout moved to ~/w/dvm, no ~/w/dvm.tmp left' eval '[ -d "$D/.git" ] && [ ! -e "$HOME/w/dvm.tmp" ]'
check '... the pin is 40 hex digits' eval '[[ $PIN =~ ^[0-9a-f]{40}$ ]]'

echo "$PIN" > "$T/head"; run
check 'an existing dvm at the pin: status 0, no clone, no checkout' \
  eval '[ $s = 0 ] && gits "git -C dvm rev-parse HEAD"'

echo "$OTHER" > "$T/head"; run
check 'an existing dvm at another commit: status 1, one line naming both commits' \
  eval '[ $s = 1 ] && one_line "$OTHER" && grep -q "$PIN" "$T/err"'
check '... no clone, checkout, fetch or reset' gits "git -C dvm rev-parse HEAD"
run DROIDVM_ALLOW_OTHER=1
check '... with DROIDVM_ALLOW_OTHER=1: status 0, one warning line naming both, nothing but rev-parse' \
  eval '[ $s = 0 ] && one_line "warning.*$OTHER" && grep -q "$PIN" "$T/err" && gits "git -C dvm rev-parse HEAD"'
rm "$T/head"; run
check 'an existing dvm whose rev-parse HEAD fails (no commit): status 1, one line naming ~/w/dvm' \
  eval '[ $s = 1 ] && one_line "~/w/dvm is not a git checkout"'
rm -r "$D"; mkdir "$D"; run
check 'an existing dvm that is not a git checkout: status 1, one line naming ~/w/dvm, no git call' \
  eval '[ $s = 1 ] && one_line "~/w/dvm is not a git checkout" && not called "^git"'
check '... it is left as it was' eval '[ -d "$D" ] && [ -z "$(ls -A "$D")" ]'
rm -r "$HOME/w"

: > "$T/checkout-fails"; run; rm "$T/checkout-fails"
check 'the checkout failing: status 128 (git'"'"'s), no ~/w/dvm' eval '[ $s = 128 ] && [ ! -e "$D" ]'
: > "$HOME/w/dvm.tmp/stale"; run
check '... the next run: status 0, the old dvm.tmp removed before the clone, ~/w/dvm at the pin' \
  eval '[ $s = 0 ] && [ -d "$D/.git" ] && [ ! -e "$D/stale" ] && [ ! -e "$HOME/w/dvm.tmp" ] &&
    gits "$(printf "git clone -q https://github.com/Droid-VM/macOS-DroidVM dvm.tmp\ngit -C dvm.tmp checkout -q --detach %s" "$PIN")"'
rm -r "$HOME/w"

for c in clang git cmake ninja 7z python3; do
  case $c in clang) f=$T/llvm/bin/clang;; git) f=$T/bin/git;; *) f=$T/tools/$c;; esac
  mv "$f" "$T/away"; run; mv "$T/away" "$f"
  check "$c missing: status 2, one line naming it and host-packages.sh, no git call, nothing cloned" \
    eval '[ $s = 2 ] && one_line "$c is missing: run tools/cloud/host/host-packages.sh first" && not called "^git" &&
      [ ! -e "$HOME/w" ]'
done

cp "$LOCK" "$T/lock"
bad_lock() {	# bad_lock WHAT: status 2, one line naming the lock, no git call
  check "$1: status 2, one line naming the lock, no git call" \
    eval '[ $s = 2 ] && one_line "build-disk-linux.lock" && not called "^git"'
}
grep -v '^DROIDVM_COMMIT=' "$T/lock" > "$LOCK"; run; bad_lock 'a lock without DROIDVM_COMMIT'
sed "s/^DROIDVM_COMMIT=.*/DROIDVM_COMMIT=${PIN%?}/" "$T/lock" > "$LOCK"; run; bad_lock 'a DROIDVM_COMMIT of 39 hex digits'
sed "s/^DROIDVM_COMMIT=.*/DROIDVM_COMMIT=main/" "$T/lock" > "$LOCK"; run; bad_lock 'DROIDVM_COMMIT=main'
{ cat "$T/lock"; echo "DROIDVM_COMMIT=$OTHER"; } > "$LOCK"; run; bad_lock 'two DROIDVM_COMMIT lines'
rm "$LOCK"; run; bad_lock 'no lock file'
cp "$T/lock" "$LOCK"

run VM_XNU_BUILD_STOP_AFTER=build
check 'VM_XNU_BUILD_STOP_AFTER=build: status 2, one line naming it, no git call' \
  eval '[ $s = 2 ] && one_line "VM_XNU_BUILD_STOP_AFTER=build" && not called "^git"'
run FETCH_RETRY_SLEEP=x VM_XNU_BUILD_STOP_AFTER=fetch
check 'FETCH_RETRY_SLEEP=x: status 2, one line naming it, no git or python3 call' \
  eval '[ $s = 2 ] && one_line "FETCH_RETRY_SLEEP=x" && not called "^(git|python3)"'

# a rerun: ~/w/dvm at the pin, with three entries in toolchains/linux-sources
echo "$PIN" > "$T/head"; mkdir -p "$D/.git"
LS=$D/toolchains/linux-sources
for r in clean patched; do
  mkdir -p "$LS/$r"; echo committed > "$LS/$r/f.h"
  "$T/realgit" -C "$LS/$r" init -q && "$T/realgit" -C "$LS/$r" add f.h &&
    "$T/realgit" -C "$LS/$r" -c user.name=t -c user.email=t@example.com commit -q -m f
done
mkdir -p "$LS/plain"; echo mine > "$LS/plain/f.h"
fetch() { run VM_XNU_BUILD_STOP_AFTER=fetch FETCH_RETRY_SLEEP=0 "$@"; }
resets() { grep -c '^vm-xnu-build: .* was patched by an earlier run: tracked files reset$' "$T/err"; }
retries() { grep -c "^vm-xnu-build: fetching the Command Line Tools failed (status $1), try [123] of 3\$" "$T/err"; }
fetches() { grep -c '^python3 compat/xnu-linux/scripts/setup-appleclang.py fetch --directory toolchains/linux/appleclang$' "$T/calls"; }
line() { grep -n -m1 -- "$1" "$T/calls" | sed 's/:.*//'; }

echo patched > "$LS/patched/f.h"; echo new > "$LS/patched/untracked.h"; fetch
check 'a rerun to the fetch: status 0, one fetch call, no retry line' \
  eval '[ $s = 0 ] && [ "$(fetches)" = 1 ] && [ "$(retries 7)" = 0 ]'
check '... one reset line, naming the edited checkout' \
  eval '[ "$(resets)" = 1 ] && grep -qx "vm-xnu-build: toolchains/linux-sources/patched was patched by an earlier run: tracked files reset" "$T/err"'
check '... its tracked file back to the committed content, its untracked file still there' \
  eval '[ "$(< "$LS/patched/f.h")" = committed ] && [ "$(< "$LS/patched/untracked.h")" = new ]'
check '... the reset before the setup-env.py toolchain call' \
  eval 'a=$(line "^git -C toolchains/linux-sources/patched checkout -q -- \.$") b=$(line "^python3 scripts/setup-env.py toolchain ") &&
    [ -n "$a" ] && [ -n "$b" ] && [ "$a" -lt "$b" ]'
check '... the clean checkout untouched: no reset of it' \
  eval '[ "$(< "$LS/clean/f.h")" = committed ] && not called "^git -C toolchains/linux-sources/clean checkout"'
check '... the entry that is not a git checkout left alone: no git call on it' \
  eval '[ "$(< "$LS/plain/f.h")" = mine ] && not called "^git -C toolchains/linux-sources/plain"'
fetch
check 'the run after it, all clean: status 0, no reset line, no reset call' \
  eval '[ $s = 0 ] && [ "$(resets)" = 0 ] && not called "checkout -q -- \.$"'
rm -r "$LS"; fetch
check 'no toolchains/linux-sources at all (a first run): status 0, no reset line' eval '[ $s = 0 ] && [ "$(resets)" = 0 ]'

echo 2 > "$T/fetch-fails"; fetch
check 'the fetch failing twice, then passing: status 0, two retry lines naming status 7, three fetch calls' \
  eval '[ $s = 0 ] && [ "$(retries 7)" = 2 ] && [ "$(fetches)" = 3 ]'
echo 5 > "$T/fetch-fails"; fetch; rm "$T/fetch-fails"
check 'the fetch failing three times: status 7 (the fetch'"'"'s), three retry lines, exactly three fetch calls' \
  eval '[ $s = 7 ] && [ "$(retries 7)" = 3 ] && [ "$(fetches)" = 3 ]'
check '... nothing after the fetch ran' not called '^python3 compat/xnu-linux/scripts/setup-appleclang.py extract'
rm -r "$HOME/w"

before=$(sed '/^cd dvm$/q' "$REPO/scripts/vm-xnu-build.sh")
check 'the script before "cd dvm" names no apt.llvm.org, apt-get, wget or sudo' \
  not eval 'printf "%s\n" "$before" | grep -Eq "apt\.llvm\.org|apt-get|wget|sudo"'
check '... and has a "cd dvm" line' eval 'grep -qx "cd dvm" "$REPO/scripts/vm-xnu-build.sh"'

steps() {	# steps WORKFLOW: "R L P", the numbers of the first step that runs scripts/vm-xnu-build.sh, of the first that runs
  # tools/cloud/host/host-llvm-repo.sh and of the first that runs tools/cloud/host/host-packages.sh (0 for none); a step
  # starts at a "- name:" or "- uses:" line, and a step's name or a paths: entry is not a run of it
  awk '/^[[:space:]]*- (name|uses):/ { n++ } /^[[:space:]]*(- )?name:|^[[:space:]]*- [^ ]+$/ { next }
    !r && /(^|[[:space:]])(bash[[:space:]]+)?scripts\/vm-xnu-build\.sh([[:space:]]|$)/ { r = n }
    !l && /sudo bash tools\/cloud\/host\/host-llvm-repo\.sh/ { l = n }
    !p && /sudo bash tools\/cloud\/host\/host-packages\.sh/ { p = n }
    END { print r + 0, l + 0, p + 0 }' "$1"
}
ran=0
for w in "$REPO"/.github/workflows/*.yml; do
  read -r r l p <<< "$(steps "$w")"
  [ "$r" != 0 ] || continue
  ran=$((ran + 1))
  check "${w#"$REPO"/}: host-llvm-repo.sh and host-packages.sh run in a step before the one that runs scripts/vm-xnu-build.sh" \
    eval '[ "$l" -gt 0 ] && [ "$l" -lt "$r" ] && [ "$p" -gt 0 ] && [ "$p" -lt "$r" ]'
done
check '... xnu-kernel.yml and release.yml are among the workflows that run it' [ $ran -ge 2 ]
finish
