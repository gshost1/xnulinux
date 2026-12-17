#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/fetch-sim-runtime-key.sh against a stand-in curl. For Apple's root certificate it writes a made-up
# "certificate" ($T/root.cer), whose sha256 a test lock file ($T/lock) pins; for the asset server it writes $T/answer, a
# made-up JWT whose payload is fixtures/sim-runtime-assets.json with a made-up key in it, and keeps the request body as
# $T/request. For --capath it notes in $T/capath whether the directory is there and empty at call time. It fails while
# $T/curl-fails exists. The script runs from $T/cwd, which holds a json.py that marks $T/json-imported if Python imports
# it (and then hands over the real json). Nothing is fetched from Apple.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/fetch-sim-runtime-key.sh
FIX=$REPO/tests/scripts/fixtures/sim-runtime-assets.json
KEY=$(printf 'made-up key of thirty-two bytes!' | base64)
SHORT=$(printf 'made-up key of thirty-one bytes' | base64)
K=$T/keys/aea.key
mkdir -p "$T/keys" "$T/tmp" "$T/cwd"
cat > "$T/cwd/json.py" <<EOF2
import os, sys
open("$T/json-imported", "w").write("imported")
sys.path = [p for p in sys.path if p not in ("", os.getcwd())]; del sys.modules["json"]; import json as real
sys.modules["json"] = real	# the import that found this file gets the real json, so only the marker tells
EOF2
stub curl <<'EOF2'
[ ! -e "$T/curl-fails" ] || exit 22
prev=; out=
for a; do
  [ "$prev" != -o ] || out=$a
  if [ "$prev" = --capath ]; then
    if [ -d "$a" ] && [ -z "$(ls -A "$a")" ]; then echo "empty $a"; else echo "missing-or-not-empty $a"; fi \
      >> "$T/capath"
  fi
  case $a in @*) cp "${a#@}" "$T/request";; esac; prev=$a
done
case ${!#} in
  https://www.apple.com/appleca/AppleIncRootCertificate.cer) src=$T/root.cer;;
  https://gdmf.apple.com/v2/assets) src=$T/answer;;
  *) exit 6;;
esac
if [ -n "$out" ]; then cp "$src" "$out"; else cat "$src"; fi
EOF2
printf 'not a real certificate\n' > "$T/root.cer"
sum=$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$T/root.cer")
sed "s/^APPLE_ROOT_SHA256=.*/APPLE_ROOT_SHA256=$sum/" "$REPO/tools/cloud/host/sim-runtime.lock" > "$T/lock"

answer() {	# answer [PYTHON]: $T/answer, the fixture with the key KEY (default $KEY), changed by PYTHON (d the payload, a its asset)
  K_=${KEY_:-$KEY} python3 - "$FIX" "$T/answer" "${1:-pass}" <<'EOF2'
import base64, json, os, sys
d = json.load(open(sys.argv[1])); a = d["Assets"][0]; a["ArchiveDecryptionKey"] = os.environ["K_"]
exec(sys.argv[3])
open(sys.argv[2], "w").write("x." + base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode() + ".y")
EOF2
}
run() {
  : > "$T/calls"; : > "$T/capath"
  (cd "$T/cwd" && SIM_RUNTIME_LOCK=${LOCK:-$T/lock} TMPDIR=$T/tmp exec /bin/bash "$S" "$K") > "$T/out" 2> "$T/err"; s=$?
  cat "$T/calls" >> "$T/all-calls"
}
key_is() { printf '%s\n' "$1" | cmp -s - "$K"; }
no_leak() { not grep -qF -- "$KEY" "$T/out" "$T/err" "$T/calls" && not grep -qF -- "$SHORT" "$T/out" "$T/err" "$T/calls"; }
clean() { [ -z "$(ls -A "$T/tmp")" ] && { [ -z "$(ls -A "$T/keys")" ] || [ "$(ls -A "$T/keys")" = aea.key ]; }; }
asset_call() { grep -E -- "^curl.*${1:-}https://gdmf\.apple\.com/" "$T/calls" >/dev/null; }	# asset_call [PATTERN]
root_call() { grep -E -- "^curl.*${1:-}https://www\.apple\.com/" "$T/calls" >/dev/null; }
want_request() {
  python3 - "$T/request" <<'EOF2'
import json, sys
sys.exit(json.load(open(sys.argv[1])) != {"ClientVersion": 2, "AssetType": "com.apple.MobileAsset.iOSSimulatorRuntime",
  "AssetAudience": "02d8e57e-dd1c-4090-aa50-b4ed2aef0062", "CertIssuanceDay": "2023-12-10", "RequestedBuild": "24A434"})
EOF2
}

answer; run
check 'a good answer: status 0' [ $s = 0 ]
check '... KEY_FILE holds exactly the key and a newline' key_is "$KEY"
check '... KEY_FILE mode 0600' eval '[ "$(ls -l "$K" | cut -c1-10)" = -rw------- ]'
check '... the last line names the build and KEY_FILE' \
  eval '[ "$(tail -n 1 "$T/out")" = "fetch-sim-runtime-key: key for 24A434 written to $K" ]'
check '... the key is in neither stdout, stderr nor the calls' no_leak
check '... the asset server was asked with --cacert, never -k or --insecure' \
  eval 'asset_call " --cacert .*" && not asset_call " (-k|--insecure) .*"'
check '... with --capath, a directory there and empty when curl ran' \
  eval 'asset_call " --capath [^ ]+ .*" && [ "$(cut -d" " -f1 "$T/capath")" = empty ]'
check '... the root certificate was fetched without --cacert or --capath' \
  eval 'root_call && not root_call " --cacert .*" && not root_call " --capath .*"'
check '... every curl call has -q as its first argument' \
  eval '[ "$(grep -c "^curl " "$T/calls")" = 2 ] && [ "$(grep -c "^curl -q " "$T/calls")" = 2 ]'
check '... no json.py from the directory it ran in was imported' not test -e "$T/json-imported"
check '... the request body is the pinned one' want_request
check '... no temporary directory or file left' clean

refused() {	# refused PATTERN: status not 0, stderr matches PATTERN, no KEY_FILE, the key nowhere, nothing left
  run; [ $s != 0 ] && grep -qE -- "$1" "$T/err" && [ ! -e "$K" ] && no_leak && clean
}
rm -f "$K"
LOCK=$REPO/tools/cloud/host/sim-runtime.lock
check 'the root certificate does not match its pin: refused' refused "sha256 $sum"
check '... the asset server never asked' not asset_call
unset LOCK
answer 'd["Assets"].append(dict(a))'; check 'two assets: refused' refused 'Assets'
answer 'd["Assets"] = []'; check 'no asset: refused' refused 'Assets'
answer 'a["Build"] = "24B8117"'; check 'another Build: refused, both named' refused 'Build.*24B8117.*24A434'
answer 'a["_DownloadSize"] = 8053063681'; check 'another _DownloadSize: refused, both named' \
  refused '_DownloadSize.*8053063681.*8053063680'
answer 'a["_Measurement-SHA256"] = base64.b64encode(bytes(32)).decode()'
check 'another _Measurement-SHA256: refused, both named' refused "_Measurement-SHA256.*$(printf '0%.0s' {1..64}).*4dc16043"
answer 'a["__RelativePath"] = "other.aar"'; check 'another URL: refused, both named' refused 'URL.*/other\.aar.*/9130538E'
KEY_=$SHORT answer; check 'a key of 31 bytes: refused' refused 'ArchiveDecryptionKey'
printf 'not a JWT' > "$T/answer"; check 'an answer that is not a JWT: refused' refused 'JWT'
one_line() {	# stderr is one line of the script's own
  [ "$(wc -l < "$T/err")" = 1 ] && grep -q '^fetch-sim-runtime-key: ' "$T/err" && not grep -q Traceback "$T/err"
}
answer 'd["Assets"] = ["an asset"]'
check 'an asset that is a string: refused with one line of its own' eval 'refused "not a JSON object" && one_line'
answer 'd["Assets"] = [7]'
check 'an asset that is a number: refused with one line of its own' eval 'refused "not a JSON object" && one_line'
answer; : > "$T/curl-fails"; check 'curl failing: refused' refused '.'; rm "$T/curl-fails"

printf 'earlier\n' > "$K"
answer 'a["Build"] = "24B8117"'; run
check 'a refusal with KEY_FILE from an earlier run: status not 0, KEY_FILE untouched' eval '[ $s != 0 ] && key_is earlier'
check '... nothing left' clean
answer; run
check 'a good answer with KEY_FILE from an earlier run: status 0, KEY_FILE replaced, mode 0600' \
  eval '[ $s = 0 ] && key_is "$KEY" && [ "$(ls -l "$K" | cut -c1-10)" = -rw------- ]'
check '... nothing left' clean
check 'no curl call in the whole test had the key or -k in it' \
  eval 'not grep -qF -- "$KEY" "$T/all-calls" && not grep -qE -- " (-k|--insecure)( |$)" "$T/all-calls"'

no_temp() { [ -z "$(ls -A "$T/tmp")" ] && [ -z "$(ls -A "$T/keys" | grep '^\.')" ]; }
answer; K_=$K
K=$T/no-such-dir/aea.key; run
check 'KEY_FILE in a directory that does not exist: status 2, one line, curl never called' \
  eval '[ $s = 2 ] && one_line && not called "^curl "'
check '... no temporary file left' no_temp
K=$T/keys/a-dir; mkdir "$K"; run
check 'KEY_FILE an existing directory: status 2, one line, curl never called' \
  eval '[ $s = 2 ] && one_line && not called "^curl "'
check '... no temporary file left, the directory still empty' eval 'no_temp && [ -z "$(ls -A "$K")" ]'
rm -rf "$K"; K=$K_
finish
