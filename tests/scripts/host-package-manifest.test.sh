#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-package-manifest.py on synthetic package lists and dpkg inventories. Every input is a small
# fixture in the test's temporary directory; no apt, dpkg or system state is read or changed.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/host-package-manifest.py
K=7.0.0-test

fixture() {
  cat > "$T/packages" <<'EOF'
# direct host inputs
zeta

  # an indented comment
alpha
linux-headers-@KERNEL@
alpha
EOF
  printf 'unrelated\tarm64\t9.9\nzeta\tall\t1:2.0+dfsg-1\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nalpha\tarm64\t3.4+really1.2-5\nother\tall\t0.1\n' > "$T/inventory"
  printf 'alpha\tarm64\t3.4+really1.2-5\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nzeta\tall\t1:2.0+dfsg-1\n' > "$T/want"
}
fixture
run() {	# run ARGS...: the Python CLI; status in $s, stdout in $T/out, stderr in $T/err
  PYTHONDONTWRITEBYTECODE=1 python3 "$S" "$@" > "$T/out" 2> "$T/err"; s=$?
}
runf() { run --kernel "$K" --inventory "$T/inventory" --packages "$T/packages" "$@"; }
for c in apt-get dpkg-query sudo reboot systemctl; do stub "$c" < /dev/null; done
ok() { [ $s = 0 ] && [ ! -s "$T/err" ]; }
refused() {	# refused [PREFIX]: status 2, nothing on stdout, one own stderr line, optionally containing PREFIX
  [ $s = 2 ] && [ ! -s "$T/out" ] && [ "$(wc -l < "$T/err")" = 1 ] &&
    grep -q '^host-package-manifest: ' "$T/err" && { [ $# = 0 ] || grep -q -- "$1" "$T/err"; }
}

runf
check 'generation: status 0, no stderr' ok
check '... exactly the sorted direct inputs, with epoch and + versions, LF tab-separated rows' \
  eval 'cmp -s "$T/out" "$T/want"'
check '... the kernel header package is included' grep -q '^linux-headers-7\.0\.0-test' "$T/out"

printf 'other\tall\t0.1\nalpha\tarm64\t3.4+really1.2-5\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nunrelated\tarm64\t9.9\nzeta\tall\t1:2.0+dfsg-1\n' > "$T/inventory"
cp "$T/out" "$T/first"
runf
check 'reordered inventory and unrelated rows: byte-identical output' \
  eval '[ $s = 0 ] && cmp -s "$T/out" "$T/first" && cmp -s "$T/out" "$T/want"'
fixture

mkdir "$T/tool"
cp "$S" "$T/tool/host-package-manifest.py"
cp "$T/packages" "$T/tool/host-packages.txt"
PYTHONDONTWRITEBYTECODE=1 python3 "$T/tool/host-package-manifest.py" --kernel "$K" --inventory "$T/inventory" > "$T/out" 2> "$T/err"; s=$?
check 'without --packages: host-packages.txt next to the script is the default' \
  eval '[ $s = 0 ] && cmp -s "$T/out" "$T/want" && [ ! -s "$T/err" ]'

cp "$T/want" "$T/canonical"
runf --check "$T/canonical"
check '--check with the same manifest: status 0, one ok line, no stderr' \
  eval '[ $s = 0 ] && [ "$(cat "$T/out")" = "host-package-manifest: ok (3 packages)" ] && [ ! -s "$T/err" ]'

drift() {	# drift WORD: status 1, nothing on stdout, stderr names WORD
  [ $s = 1 ] && [ ! -s "$T/out" ] && grep -q -- "$1" "$T/err"
}
cp "$T/want" "$T/canonical"; printf 'oldpkg\tall\t1.0\n' >> "$T/canonical"
runf --check "$T/canonical"
check '--check a canonical row no longer observed: nonzero, missing diagnostic' drift 'missing oldpkg'
printf 'linux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nzeta\tall\t1:2.0+dfsg-1\n' > "$T/canonical"
runf --check "$T/canonical"
check '--check an observed row absent canonically: nonzero, extra diagnostic' drift 'extra alpha'
printf 'alpha\tarm64\t3.5+really1.2-5\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nzeta\tall\t1:2.0+dfsg-1\n' > "$T/canonical"
runf --check "$T/canonical"
check '--check another exact version: nonzero, version drift diagnostic' drift 'version drift alpha'
printf 'alpha\tamd64\t3.4+really1.2-5\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nzeta\tall\t1:2.0+dfsg-1\n' > "$T/canonical"
runf --check "$T/canonical"
check '--check another architecture: nonzero, arch drift diagnostic' drift 'arch drift alpha'
printf 'alpha\tamd64\t3.5+really1.2-5\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\noldpkg\tall\t1.0\n' > "$T/canonical"
runf --check "$T/canonical"
check '--check several differences: every useful class in the diagnostics' \
  eval 'drift "arch drift alpha" && grep -q "version drift alpha" "$T/err" &&
    grep -q "missing oldpkg" "$T/err" && grep -q "extra zeta" "$T/err"'

bad_inv() {	# bad_inv DATA: malformed inventory refused as input, not emitted
  printf '%b' "$1" > "$T/bad-inventory"
  run --kernel "$K" --inventory "$T/bad-inventory" --packages "$T/packages"
  refused inventory
}
check 'inventory row with two fields: refused' bad_inv 'alpha\tarm64\n'
check 'inventory row with four fields: refused' bad_inv 'alpha\tarm64\t1\textra\n'
check 'inventory package with uppercase letters: refused' bad_inv 'Alpha\tarm64\t1\n'
check 'inventory architecture with uppercase letters: refused' bad_inv 'alpha\tARM64\t1\n'
check 'inventory architecture starting with a digit: refused' bad_inv 'alpha\t64bit\t1\n'
check 'inventory version not starting with a digit: refused' bad_inv 'alpha\tarm64\t+1\n'
check 'inventory with an empty row: refused' bad_inv 'alpha\tarm64\t1\n\n'
check 'inventory with CRLF line ends: refused' bad_inv 'alpha\tarm64\t1\r\n'
printf '' > "$T/bad-inventory"
run --kernel "$K" --inventory "$T/bad-inventory" --packages "$T/packages"
check 'an empty inventory: refused' refused inventory

printf 'alpha\tarm64\t1\nalpha\tarm64\t1\nzeta\tall\t1:2.0+dfsg-1\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\n' > "$T/inventory"
runf
check 'the same package and architecture twice in inventory: refused' refused 'duplicate alpha arm64'
printf 'alpha\tarm64\t1\nalpha\tamd64\t1\nzeta\tall\t1:2.0+dfsg-1\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\n' > "$T/inventory"
runf
check 'a required package in two architectures: refused as ambiguous' refused 'ambiguous required package input'
fixture
printf 'zeta\tall\t1:2.0+dfsg-1\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\n' > "$T/inventory"
runf
check 'a required package missing from inventory: refused and named' refused 'missing required package input: alpha'
printf 'zeta\tall\t1:2.0+dfsg-1\nalpha\tarm64\t3.4+really1.2-5\n' > "$T/inventory"
runf
check 'missing listed kernel header package: refused' refused 'missing required package input: linux-headers-7.0.0-test'
runf --check "$T/canonical"
check 'missing listed headers in check mode: refused' refused 'missing required package input: linux-headers-7.0.0-test'
fixture

printf 'alpha\nBad_Name\n' > "$T/bad-packages"
run --kernel "$K" --inventory "$T/inventory" --packages "$T/bad-packages"
check 'a package list line that is not a package name: refused' refused 'package list'
printf '# only a comment\n\n' > "$T/bad-packages"
run --kernel "$K" --inventory "$T/inventory" --packages "$T/bad-packages"
check 'a package list naming no package: refused' refused 'names no package'
run --kernel 'bad release' --inventory "$T/inventory" --packages "$T/packages"
check 'a kernel release containing whitespace: refused' refused 'invalid kernel release'
run --kernel '' --inventory "$T/inventory" --packages "$T/packages"
check 'an empty kernel release: refused' refused 'invalid kernel release'
run --kernel '7.0.0/test' --inventory "$T/inventory" --packages "$T/packages"
check 'a kernel release containing a slash: refused' refused 'invalid kernel release'
run --kernel "$K" --inventory "$T/no-such-inventory" --packages "$T/packages"
check 'a missing inventory file: refused' refused inventory
run --kernel "$K" --inventory "$T/inventory" --packages "$T/no-such-package-list"
check 'a missing package list: refused' refused 'package list'
runf --check "$T/no-such-manifest"
check 'a missing canonical manifest: refused' refused manifest
runf --unknown
check 'an unknown option: argparse refuses it' eval '[ $s = 2 ] && [ ! -s "$T/out" ] && grep -q "unrecognized arguments" "$T/err"'

bad_manifest() {	# bad_manifest DATA: malformed canonical refused as input, not compared
  printf '%b' "$1" > "$T/bad-manifest"
  runf --check "$T/bad-manifest"
  refused manifest
}
check 'manifest row with two fields: refused' bad_manifest 'alpha\tarm64\n'
check 'manifest row with four fields: refused' bad_manifest 'alpha\tarm64\t1\textra\n'
check 'manifest invalid package name: refused' bad_manifest 'Alpha\tarm64\t1\n'
check 'manifest invalid architecture: refused' bad_manifest 'alpha\tARM64\t1\n'
check 'manifest invalid version: refused' bad_manifest 'alpha\tarm64\t+1\n'
check 'manifest duplicate package: refused' bad_manifest 'alpha\tarm64\t1\nalpha\tamd64\t1\n'
check 'manifest with CRLF line ends: refused' bad_manifest 'alpha\tarm64\t1\r\n'
printf '' > "$T/bad-manifest"
runf --check "$T/bad-manifest"
check 'an empty canonical manifest: refused' refused manifest

lines=$(grep -Ev '^[[:space:]]*(#|$)' "$REPO/tools/cloud/host/host-packages.txt")
printf '%s\n' "$lines" | sed "s/@KERNEL@/$K/g" | LC_ALL=C sort -u > "$T/shipped-names"
while IFS= read -r p; do printf '%s\tarm64\t1:1.0+test\n' "$p"; done < "$T/shipped-names" > "$T/shipped-inventory"
run --kernel "$K" --inventory "$T/shipped-inventory" --packages "$REPO/tools/cloud/host/host-packages.txt"
check 'the shipped package list: parsed with its kernel line resolved, every direct input emitted once' \
  eval '[ $s = 0 ] && cmp -s "$T/out" "$T/shipped-inventory" && [ ! -s "$T/err" ]'
check 'no apt, dpkg or system command was called by any run' eval '[ ! -s "$T/calls" ]'
finish
