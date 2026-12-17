#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# fetch-sim-runtime-key.sh KEY_FILE: asks Apple's public asset server for the iOS simulator runtime's decryption key and
# writes it (base64, as Apple gives it, and a newline) to KEY_FILE, mode 0600. The pins are in sim-runtime.lock next to
# this script ($SIM_RUNTIME_LOCK overrides it). Apple's root certificate is fetched from apple.com, checked against its
# pin and given to curl together with an empty CA directory (--cacert alone would still add the system's), so it is the
# only trust for the asset server. The answer must name exactly the pinned runtime (build, size, SHA-256, address), else
# nothing is written. The key is never printed or passed as an argument. It does not fetch the runtime.
# Exit: 0 (the last line names the build and KEY_FILE); 1 a refusal or a failed download (one line on stderr says
# which; an earlier KEY_FILE is left as it was); 2 wrong usage, KEY_FILE's directory missing or KEY_FILE a directory
# (one line on stderr, nothing fetched).
set -euo pipefail
[ $# = 1 ] || { echo "usage: fetch-sim-runtime-key.sh KEY_FILE" >&2; exit 2; }
die() { echo "fetch-sim-runtime-key: $*" >&2; exit 1; }
key_file=$1
key_dir=$(dirname "$key_file")
[ -d "$key_dir" ] || { echo "fetch-sim-runtime-key: $key_dir is not a directory" >&2; exit 2; }
[ ! -d "$key_file" ] || { echo "fetch-sim-runtime-key: $key_file is a directory" >&2; exit 2; }
. "${SIM_RUNTIME_LOCK:-$(dirname "$0")/sim-runtime.lock}"
umask 077
work=$(mktemp -d); tmp=
trap 'rm -rf "$work"; [ -z "$tmp" ] || rm -f "$tmp"' EXIT
fetch() { curl -q --fail --silent --show-error --proto =https --connect-timeout 30 --max-time 300 --retry 3 "$@"; }

fetch -o "$work/root.cer" "$APPLE_ROOT_URL" || die "could not download $APPLE_ROOT_URL"
sum=$(python3 -I -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$work/root.cer")
[ "$sum" = "$APPLE_ROOT_SHA256" ] || die "$APPLE_ROOT_URL has sha256 $sum, the pin is $APPLE_ROOT_SHA256"
python3 -I -c 'import ssl, sys; open(sys.argv[2], "w").write(ssl.DER_cert_to_PEM_cert(open(sys.argv[1], "rb").read()))' \
  "$work/root.cer" "$work/root.pem"

export SIM_RUNTIME_BUILD SIM_RUNTIME_ASSET_TYPE SIM_RUNTIME_AUDIENCE SIM_RUNTIME_URL SIM_RUNTIME_SIZE SIM_RUNTIME_SHA256
python3 -I -c 'import json, os, sys; json.dump({"ClientVersion": 2, "AssetType": os.environ["SIM_RUNTIME_ASSET_TYPE"],
  "AssetAudience": os.environ["SIM_RUNTIME_AUDIENCE"], "CertIssuanceDay": "2023-12-10",
  "RequestedBuild": os.environ["SIM_RUNTIME_BUILD"]}, open(sys.argv[1], "w"))' "$work/request.json"
mkdir "$work/no-cas"
fetch --cacert "$work/root.pem" --capath "$work/no-cas" -H 'Content-Type: application/json' \
  --data-binary @"$work/request.json" -o "$work/answer" "$APPLE_ASSET_SERVER" || die "could not ask $APPLE_ASSET_SERVER"

tmp=$(mktemp "$key_dir/.$(basename "$key_file").XXXXXX")
python3 -I - "$work/answer" "$tmp" <<'PY' || exit 1
import base64, binascii, json, os, sys
def refuse(what):
    print("fetch-sim-runtime-key: " + what, file=sys.stderr); sys.exit(1)
def b64(s):
    return base64.b64decode(s, validate=True)
try:
    parts = open(sys.argv[1]).read().strip().split(".")
    assert len(parts) == 3
    d = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    assert isinstance(d, dict)
except (AssertionError, ValueError, UnicodeDecodeError):
    refuse("the asset server's answer is not a JWT with a JSON payload")
assets = d.get("Assets")
if not isinstance(assets, list) or len(assets) != 1:
    refuse("the answer's Assets has %s entries, not exactly 1" % (len(assets) if isinstance(assets, list) else "no list of"))
a = assets[0]
if not isinstance(a, dict):
    refuse("the answer's asset is not a JSON object")
pin = os.environ
def same(field, got, want):
    if got != want:
        refuse("%s is %s, the pin is %s" % (field, got, want))
same("Build", str(a.get("Build")), pin["SIM_RUNTIME_BUILD"])
same("_DownloadSize", str(a.get("_DownloadSize")), pin["SIM_RUNTIME_SIZE"])
m = a.get("_Measurement-SHA256")
try:
    m = b64(m).hex()
except (TypeError, ValueError, binascii.Error):
    pass
same("_Measurement-SHA256", str(m), pin["SIM_RUNTIME_SHA256"])
same("URL (__BaseURL + __RelativePath)", str(a.get("__BaseURL")) + str(a.get("__RelativePath")), pin["SIM_RUNTIME_URL"])
k = a.get("ArchiveDecryptionKey")
try:
    n = len(b64(k))
except (TypeError, ValueError, binascii.Error):
    refuse("ArchiveDecryptionKey is not base64")
if n != 32:
    refuse("ArchiveDecryptionKey is base64 of %d bytes, not 32" % n)
with open(sys.argv[2], "w") as f:
    f.write(k + "\n")
PY
chmod 0600 "$tmp"
mv -fT "$tmp" "$key_file"; tmp=
echo "fetch-sim-runtime-key: key for $SIM_RUNTIME_BUILD written to $key_file"
