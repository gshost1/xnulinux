#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/verify-package-inputs.py on one tiny synthetic input directory. The .deb files are real
# metadata-only archives built locally with dpkg-deb; the npm files are real v3 lock metadata and tiny gzip tarballs
# built in memory with Python's standard library. No package is installed and no npm command, network, VM or system
# state is used. python3-apt is the host parser already required by the sibling closure verifier.
. "$(dirname "$0")/lib.sh"
[ "$(uname -s)" = Linux ] || { echo 'skipped: package input verification uses Linux dpkg-deb and python3-apt'; exit 0; }
command -v dpkg-deb > /dev/null || { echo 'skipped: package input verification needs dpkg-deb'; exit 0; }
if ! /usr/bin/python3 -c 'import apt_pkg' 2>/dev/null; then
  echo 'skipped: package input verification needs python3-apt'
  exit 0
fi
SCRIPT=$REPO/tools/cloud/host/verify-package-inputs.py TMPROOT=$T PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - <<'PY'
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

script = Path(os.environ['SCRIPT'])
strict_script = script.with_name('verify-package-inputs-strict.py')
work = Path(os.environ['TMPROOT']) / 'verify-package-inputs-work'
PIN_NAMES = (
    'deb.lock',
    'direct.tsv',
    'global/package-lock.json',
    'global/package.json',
    'home/package-lock.json',
    'home/package.json',
)
APPIUM = '3.9.1'
DRIVER = '12.22.8'
WDA = '16.17.7'
checks = 0
failed = 0


def check(what, ok, detail=''):
    global checks, failed
    checks += 1
    if ok:
        print('ok    ' + what)
    else:
        failed += 1
        print('FAIL  ' + what)
        if detail:
            print('      ' + detail.replace('\n', '\n      '))


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    return sha256_bytes(path.read_bytes())


def archive_bytes(payload):
    uncompressed = io.BytesIO()
    with tarfile.open(fileobj=uncompressed, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        member = tarfile.TarInfo('package/package.json')
        member.size = len(payload)
        member.mtime = 0
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(payload))
    compressed = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=compressed, mtime=0) as stream:
        stream.write(uncompressed.getvalue())
    return compressed.getvalue()


def write_package(archives, name, version, dependencies=None, optional=None, peers=None, peer_meta=None):
    manifest = {'name': name, 'version': version}
    maps = {
        'dependencies': dependencies,
        'optionalDependencies': optional,
        'peerDependencies': peers,
    }
    for field, value in maps.items():
        if value:
            manifest[field] = dict(value)
    if peer_meta:
        manifest['peerDependenciesMeta'] = dict(peer_meta)
    payload = (json.dumps(manifest, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    data = archive_bytes(payload)
    digest = hashlib.sha512(data).hexdigest()
    (archives / (digest + '.tgz')).write_bytes(data)
    entry = {
        'version': version,
        'resolved': 'https://registry.npmjs.org/{0}/-/{1}-{2}.tgz'.format(
            name, name.split('/')[-1], version),
        'integrity': 'sha512-' + base64.b64encode(hashlib.sha512(data).digest()).decode('ascii'),
    }
    for field, value in maps.items():
        if value:
            entry[field] = dict(value)
    if peer_meta:
        entry['peerDependenciesMeta'] = dict(peer_meta)
    return entry


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')


def write_lock(path, root_dependencies, entries):
    packages = {'': {'dependencies': root_dependencies}}
    packages.update(entries)
    write_json(path, {'lockfileVersion': 3, 'requires': True, 'packages': packages})


def write_deb(archives, name, arch, version, extra=''):
    build = work / 'deb-build'
    out = work / 'build.deb'
    shutil.rmtree(build, ignore_errors=True)
    (build / 'DEBIAN').mkdir(parents=True)
    control = (
        'Package: {0}\nVersion: {1}\nArchitecture: {2}\nMaintainer: Example <lin@example.com>\n'
        .format(name, version, arch))
    if extra:
        control += extra + '\n'
    control += 'Description: synthetic package-input fixture\n'
    (build / 'DEBIAN/control').write_text(control, encoding='utf-8')
    result = subprocess.run(
        ['dpkg-deb', '--root-owner-group', '--build', str(build), str(out)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        sys.stderr.write(result.stdout.decode('utf-8', 'replace'))
        sys.stderr.write(result.stderr.decode('utf-8', 'replace'))
        raise SystemExit('dpkg-deb fixture build failed')
    digest = sha256_file(out)
    out.replace(archives / (digest + '.deb'))
    return '{0}\t{1}\t{2}\t{3}\n'.format(name, arch, version, digest)


def write_npm_fixture(input_dir):
    archives = input_dir / 'tarballs'
    global_dir = input_dir / 'global'
    home_dir = input_dir / 'home'
    for directory in (archives, global_dir, home_dir):
        directory.mkdir(parents=True)

    shared = write_package(archives, 'shared', '1.0.0')
    chain = write_package(archives, '@scope/chain', '1.0.0', dependencies={'shared': '1.0.0'})
    cycle_a = write_package(archives, 'cycle-a', '1.0.0', dependencies={'cycle-b': '1.0.0'})
    cycle_b = write_package(archives, 'cycle-b', '1.0.0', dependencies={'cycle-a': '1.0.0'})
    peer = write_package(archives, '@scope/peer-mandatory', '1.0.0')
    present_optional = write_package(archives, 'present-optional', '1.0.0')
    appium = write_package(
        archives, 'appium', APPIUM,
        dependencies={'@scope/chain': '1.0.0', 'cycle-a': '1.0.0'},
        optional={'absent-optional': '1.0.0', 'present-optional': '1.0.0'},
        peers={'@scope/peer-mandatory': '1.0.0', 'peer-optional-absent': '1.0.0'},
        peer_meta={'peer-optional-absent': {'optional': True}})
    global_entries = {
        'node_modules/appium': appium,
        'node_modules/appium/node_modules/@scope/chain': chain,
        'node_modules/appium/node_modules/@scope/chain/node_modules/shared': shared,
        'node_modules/appium/node_modules/cycle-a': cycle_a,
        'node_modules/appium/node_modules/cycle-b': cycle_b,
        'node_modules/appium/node_modules/present-optional': present_optional,
        'node_modules/@scope/peer-mandatory': peer,
    }

    nested_helper = write_package(archives, 'nested-helper', '1.0.0')
    nested_shared = write_package(
        archives, 'shared', '1.1.0', dependencies={'nested-helper': '1.0.0'})
    driver = write_package(
        archives, 'appium-xcuitest-driver', DRIVER,
        dependencies={'appium-webdriveragent': WDA, 'shared': '^1.0.0'},
        optional={'absent-home-optional': '1.0.0'})
    wda = write_package(
        archives, 'appium-webdriveragent', WDA,
        dependencies={'shared': '1.0.0'}, peers={'home-peer': '1.0.0'})
    home_peer = write_package(archives, 'home-peer', '1.0.0')
    home_entries = {
        'node_modules/appium-xcuitest-driver': driver,
        'node_modules/appium-xcuitest-driver/node_modules/shared': nested_shared,
        'node_modules/appium-xcuitest-driver/node_modules/shared/node_modules/nested-helper': nested_helper,
        'node_modules/appium-webdriveragent': wda,
        'node_modules/home-peer': home_peer,
        'node_modules/shared': shared,
    }

    write_json(global_dir / 'package.json', {'dependencies': {'appium': APPIUM}})
    write_json(home_dir / 'package.json', {'dependencies': {'appium-xcuitest-driver': DRIVER}})
    write_lock(global_dir / 'package-lock.json', {'appium': APPIUM}, global_entries)
    write_lock(home_dir / 'package-lock.json', {'appium-xcuitest-driver': DRIVER}, home_entries)


def write_pins(input_dir):
    lines = []
    for name in PIN_NAMES:
        lines.append('{0}  {1}\n'.format(sha256_file(input_dir / name), name))
    (input_dir / 'pins.sha256').write_text(''.join(lines), encoding='utf-8')


def make_fixture():
    shutil.rmtree(work, ignore_errors=True)
    input_dir = work / 'input'
    debs = input_dir / 'debs'
    debs.mkdir(parents=True)
    rows = [
        write_deb(debs, 'beta', 'all', '2.0'),
        write_deb(debs, 'alpha', 'arm64', '1.0', 'Depends: beta (>= 2.0)'),
    ]
    (input_dir / 'direct.tsv').write_text('alpha\tarm64\t1.0\n', encoding='utf-8')
    (input_dir / 'deb.lock').write_text(''.join(sorted(rows)), encoding='utf-8')
    write_npm_fixture(input_dir)
    write_pins(input_dir)
    return input_dir


def run_cli(input_dir, trusted=None):
    if trusted is None:
        trusted = sha256_file(input_dir / 'pins.sha256')
    return subprocess.run(
        ['/usr/bin/python3', str(script), str(input_dir), trusted],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def run_strict(input_dir, trusted=None, env=None):
    if trusted is None:
        trusted = sha256_file(input_dir / 'pins.sha256')
    return subprocess.run(
        ['/usr/bin/python3', str(strict_script), str(input_dir), trusted],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)


def detail(result):
    return 'status {0}, stdout {1!r}, stderr {2!r}'.format(result.returncode, result.stdout, result.stderr)


def success(result):
    return (result.returncode == 0 and result.stdout == b'alpha:arm64=1.0\nbeta=2.0\n' and
            result.stderr == b'')


def clean_failure(result, status, word):
    stderr = result.stderr.decode('utf-8', 'replace')
    return (result.returncode == status and result.stdout == b'' and
            stderr.startswith('verify-package-inputs: ') and word in stderr and stderr.count('\n') == 1)


def strict_failure(result, status, word):
    stderr = result.stderr.decode('utf-8', 'replace')
    return (result.returncode == status and result.stdout == b'' and
            stderr.startswith('verify-package-inputs-strict: ') and word in stderr and stderr.count('\n') == 1)


def rehash(input_dir):
    write_pins(input_dir)
    return sha256_file(input_dir / 'pins.sha256')


strict_tools_available = bool(shutil.which('node') and shutil.which('npm'))


input_dir = make_fixture()
result = run_cli(input_dir)
check(
    'valid input: nested/scoped resolution, ancestor fallback, cycles, a correct hoisted mandatory peer, '
    'a matching optional absent peer and absent optionals pass; stdout is only the exact Debian requests',
    success(result), detail(result))
again = run_cli(input_dir)
check('a second run over the same input: byte-identical deterministic output',
      success(again) and again.stdout == result.stdout, detail(again))

if strict_tools_available:
    strict_result = run_strict(input_dir)
    check(
        'strict valid input: nested/scoped resolution, ancestor fallback, cycles and a correct hoisted mandatory peer '
        'pass the offline Arborist gate; stdout remains only the exact Debian requests',
        success(strict_result), detail(strict_result))
else:
    print('skip  strict valid input: node or npm is unavailable on PATH')

for name in PIN_NAMES:
    input_dir = make_fixture()
    with (input_dir / name).open('ab') as stream:
        stream.write(b'X')
    result = run_cli(input_dir)
    check('drift in {0}: verification failure, no partial stdout'.format(name),
          clean_failure(result, 1, name + ' '), detail(result))

input_dir = make_fixture()
trusted = sha256_file(input_dir / 'pins.sha256')
drifted = ('1' if trusted[0] == '0' else '0') + trusted[1:]
result = run_cli(input_dir, drifted)
check('a trusted pins.sha256 digest mismatch: verification failure before output',
      clean_failure(result, 1, 'pins.sha256'), detail(result))

input_dir = make_fixture()
lines = (input_dir / 'pins.sha256').read_text(encoding='utf-8').splitlines()
lines[0], lines[1] = lines[1], lines[0]
(input_dir / 'pins.sha256').write_text('\n'.join(lines) + '\n', encoding='utf-8')
result = run_cli(input_dir)
check('pins.sha256 lines outside the fixed canonical order: invalid input, no stdout',
      clean_failure(result, 2, 'fixed order'), detail(result))

input_dir = make_fixture()
lock_path = input_dir / 'global/package-lock.json'
lock = json.loads(lock_path.read_text(encoding='utf-8'))
del lock['packages']['node_modules/appium/node_modules/@scope/chain/node_modules/shared']
write_json(lock_path, lock)
rehash(input_dir)
result = run_cli(input_dir)
check('fully rehashed lock missing a required npm transitive dependency: graph failure, no partial stdout',
      clean_failure(result, 1, "required dependency 'shared'"), detail(result))

input_dir = make_fixture()
lock_path = input_dir / 'global/package-lock.json'
lock = json.loads(lock_path.read_text(encoding='utf-8'))
peer_entry = lock['packages'].pop('node_modules/@scope/peer-mandatory')
lock['packages']['node_modules/appium/node_modules/@scope/peer-mandatory'] = peer_entry
write_json(lock_path, lock)
rehash(input_dir)
result = run_cli(input_dir)
check('fully rehashed lock with a mandatory scoped peer only below its consumer: graph failure, no stdout',
      clean_failure(result, 1, "required dependency '@scope/peer-mandatory'"), detail(result))

input_dir = make_fixture()
lock_path = input_dir / 'global/package-lock.json'
lock = json.loads(lock_path.read_text(encoding='utf-8'))
del lock['packages']['node_modules/@scope/peer-mandatory']
write_json(lock_path, lock)
rehash(input_dir)
result = run_cli(input_dir)
check('fully rehashed lock with an absent mandatory peer: graph failure, no partial stdout',
      clean_failure(result, 1, "required dependency '@scope/peer-mandatory'"), detail(result))

input_dir = make_fixture()
lock_path = input_dir / 'global/package-lock.json'
lock = json.loads(lock_path.read_text(encoding='utf-8'))
lock['packages']['node_modules/appium']['peerDependenciesMeta']['@scope/peer-mandatory'] = {'optional': True}
del lock['packages']['node_modules/@scope/peer-mandatory']
write_json(lock_path, lock)
rehash(input_dir)
result = run_cli(input_dir)
check('fully rehashed lock-only optional peer metadata: archive mismatch failure, no partial stdout',
      clean_failure(result, 1, 'peerDependenciesMeta mismatch'), detail(result))

input_dir = make_fixture()
lock_path = input_dir / 'home/package-lock.json'
lock = json.loads(lock_path.read_text(encoding='utf-8'))
lock['packages']['node_modules/unreachable'] = dict(lock['packages']['node_modules/shared'])
write_json(lock_path, lock)
rehash(input_dir)
result = run_cli(input_dir)
check('fully rehashed lock with an unreachable npm entry: graph failure, no partial stdout',
      clean_failure(result, 1, 'unreachable package-lock entry'), detail(result))

input_dir = make_fixture()
beta_row = next(line for line in (input_dir / 'deb.lock').read_text(encoding='utf-8').splitlines()
                if line.startswith('beta\t'))
(input_dir / 'debs' / (beta_row.split('\t')[3] + '.deb')).unlink()
result = run_cli(input_dir)
check('a child verifier failure after all six pins match: buffered failure, no partial stdout',
      clean_failure(result, 1, 'host-package-pins.py failed'), detail(result))

input_dir = make_fixture()
manifest_path = input_dir / 'global/package.json'
manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
manifest['optionalDependencies'] = {}
write_json(manifest_path, manifest)
rehash(input_dir)
result = run_cli(input_dir)
check('an unsupported root dependency group in package.json, even empty: closed failure, no stdout',
      clean_failure(result, 2, 'unsupported root dependency group'), detail(result))


if strict_tools_available:
    input_dir = make_fixture()
    lock_path = input_dir / 'global/package-lock.json'
    lock = json.loads(lock_path.read_text(encoding='utf-8'))
    archives = input_dir / 'tarballs'
    helper = write_package(archives, 'helper', '1.0.0')
    mismatched_appium = write_package(
        archives, 'appium', APPIUM,
        dependencies={'@scope/chain': '1.0.0', 'cycle-a': '1.0.0', 'helper': '^2.0.0'},
        optional={'absent-optional': '1.0.0', 'present-optional': '1.0.0'},
        peers={'@scope/peer-mandatory': '1.0.0', 'peer-optional-absent': '1.0.0'},
        peer_meta={'peer-optional-absent': {'optional': True}})
    lock['packages']['node_modules/appium'] = mismatched_appium
    lock['packages']['node_modules/helper'] = helper
    write_json(lock_path, lock)
    rehash(input_dir)
    result = run_strict(input_dir)
    check('strict fully rehashed helper 1.0.0 required as ^2.0.0: invalid edge failure, zero stdout',
          strict_failure(result, 1, 'invalid dependency'), detail(result))

    input_dir = make_fixture()
    lock_path = input_dir / 'global/package-lock.json'
    lock = json.loads(lock_path.read_text(encoding='utf-8'))
    archives = input_dir / 'tarballs'
    needs_peer = {'required-peer': '1.0.0'}
    dual_appium = write_package(
        archives, 'appium', APPIUM,
        dependencies={'child': '1.0.0', 'sibling': '1.0.0'}, peers=needs_peer)
    child = write_package(archives, 'child', '1.0.0', dependencies=needs_peer)
    sibling = write_package(archives, 'sibling', '1.0.0', dependencies=needs_peer)
    required_peer = write_package(archives, 'required-peer', '1.0.0')
    lock['packages'] = {
        '': {'dependencies': {'appium': APPIUM}},
        'node_modules/appium': dual_appium,
        'node_modules/appium/node_modules/child': child,
        'node_modules/appium/node_modules/required-peer': required_peer,
        'node_modules/sibling': sibling,
        'node_modules/required-peer': required_peer,
    }
    write_json(lock_path, lock)
    rehash(input_dir)
    result = run_strict(input_dir)
    check('strict fully rehashed duplicate peer below the consumer and hoisted: invalid peer edge, zero stdout',
          strict_failure(result, 1, 'invalid dependency'), detail(result))

    input_dir = make_fixture()
    (input_dir / 'global/npm-shrinkwrap.json').write_text('{}\n', encoding='utf-8')
    result = run_strict(input_dir)
    check('strict shadow npm-shrinkwrap.json: closed failure, zero stdout',
          strict_failure(result, 2, 'shadow lock'), detail(result))


    def env_without_tool(tool):
        limited = work / ('without-' + tool)
        shutil.rmtree(limited, ignore_errors=True)
        limited.mkdir()
        for name in ('node', 'npm'):
            found = shutil.which(name)
            if name != tool and found:
                (limited / name).symlink_to(found)
        env = dict(os.environ)
        env['PATH'] = str(limited)
        return env


    for omitted in ('node', 'npm'):
        input_dir = make_fixture()
        result = run_strict(input_dir, env=env_without_tool(omitted))
        check('strict missing {0}: unavailable tooling is refused with zero stdout'.format(omitted),
              strict_failure(result, 2, omitted), detail(result))

else:
    input_dir = make_fixture()
    empty_path = work / 'empty-path'
    empty_path.mkdir()
    env = dict(os.environ)
    env['PATH'] = str(empty_path)
    result = run_strict(input_dir, env=env)
    check('strict without node or npm: unavailable tooling is refused with zero stdout',
          strict_failure(result, 2, 'unavailable'), detail(result))
    print('skip  strict Arborist graph cases: node or npm is unavailable on PATH')

print('{0} of {1} checks passed'.format(checks - failed, checks))
sys.exit(1 if failed else 0)
PY
