#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/npm-package-pins.py on synthetic npm v3 locks and tiny gzip tarballs. The fixtures are built in
# memory with Python's standard library; the tested CLI is called as a subprocess. No npm command, install, network,
# service, VM or system state is used.
. "$(dirname "$0")/lib.sh"
SCRIPT=$REPO/tools/cloud/host/npm-package-pins.py TMPROOT=$T PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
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
root = Path(os.environ['TMPROOT']) / 'npm-package-pins-work'
APPIUM = '3.9.1'
DRIVER = '12.22.8'
WDA = '16.17.7'
NESTED_WDA = 'node_modules/appium-xcuitest-driver/node_modules/appium-webdriveragent'
HOISTED_WDA = 'node_modules/appium-webdriveragent'
DRIVER_LOCATION = 'node_modules/appium-xcuitest-driver'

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


def tar_member(name, payload=b'', member_type=tarfile.REGTYPE):
    member = tarfile.TarInfo(name)
    member.type = member_type
    member.size = len(payload) if member_type == tarfile.REGTYPE else 0
    member.mtime = 0
    member.mode = 0o644 if member_type == tarfile.REGTYPE else 0o755
    member.uid = 0
    member.gid = 0
    return member, payload


def archive_bytes(payload, top='package', extra_members=(), include_manifest=True, include_top_directory=False):
    members = []
    if include_top_directory:
        members.append(tar_member(top, member_type=tarfile.DIRTYPE))
    if include_manifest:
        members.append(tar_member(top + '/package.json', payload))
    members.extend(extra_members)
    uncompressed = io.BytesIO()
    with tarfile.open(fileobj=uncompressed, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        for member, member_payload in members:
            archive.addfile(member, io.BytesIO(member_payload))
    compressed = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=compressed, mtime=0) as stream:
        stream.write(uncompressed.getvalue())
    return compressed.getvalue()


def write_package(archives, name, version, dependencies=None, manifest_name=None, manifest_version=None,
                  manifest_dependencies=None, raw_manifest=None, peers=None, manifest_peers=None,
                  peer_meta=None, manifest_peer_meta=None, top='package', archive_extra_members=(),
                  include_manifest=True, include_top_directory=False):
    if raw_manifest is None:
        manifest = {
            'name': name if manifest_name is None else manifest_name,
            'version': version if manifest_version is None else manifest_version,
        }
        if manifest_dependencies is None:
            manifest_dependencies = dependencies
        if manifest_peers is None:
            manifest_peers = peers
        if manifest_peer_meta is None:
            manifest_peer_meta = peer_meta
        if manifest_dependencies:
            manifest['dependencies'] = dict(manifest_dependencies)
        if manifest_peers:
            manifest['peerDependencies'] = dict(manifest_peers)
        if manifest_peer_meta:
            manifest['peerDependenciesMeta'] = dict(manifest_peer_meta)
        payload = (json.dumps(manifest, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    else:
        payload = raw_manifest
    data = archive_bytes(
        payload, top=top, extra_members=archive_extra_members, include_manifest=include_manifest,
        include_top_directory=include_top_directory)
    digest = hashlib.sha512(data).hexdigest()
    archive_path = archives / (digest + '.tgz')
    archive_path.write_bytes(data)
    integrity = 'sha512-' + base64.b64encode(hashlib.sha512(data).digest()).decode('ascii')
    entry = {
        'version': version,
        'resolved': 'https://registry.npmjs.org/{0}/-/{1}-{2}.tgz'.format(
            name, name.split('/')[-1], version),
        'integrity': integrity,
    }
    if dependencies:
        entry['dependencies'] = dict(dependencies)
    if peers:
        entry['peerDependencies'] = dict(peers)
    if peer_meta:
        entry['peerDependenciesMeta'] = dict(peer_meta)
    return entry, archive_path


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n', encoding='utf-8')


def write_lock(path, root_dependencies, entries, duplicate_key=False):
    packages = {'': {'dependencies': root_dependencies}}
    packages.update(entries)
    lock = {
        'lockfileVersion': 3,
        'requires': True,
        'packages': packages,
    }
    text = json.dumps(lock, sort_keys=True, separators=(',', ':')) + '\n'
    if duplicate_key:
        text = text.replace('"lockfileVersion":3', '"lockfileVersion":3,"lockfileVersion":3', 1)
    path.write_text(text, encoding='utf-8')


def sha256_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_fixture(case):
    shutil.rmtree(root, ignore_errors=True)
    archives = root / 'archives'
    global_dir = root / 'global'
    home_dir = root / 'home'
    archives.mkdir(parents=True)
    global_dir.mkdir()
    home_dir.mkdir()

    appium_options = {}
    if case == 'alternate-top':
        appium_options['top'] = 'triple-beam'
        appium_options['include_top_directory'] = True
    elif case == 'two-top-levels':
        appium_options['archive_extra_members'] = [tar_member('other/file', b'x')]
    elif case == 'missing-archive-manifest':
        appium_options['top'] = 'triple-beam'
        appium_options['include_manifest'] = False
        appium_options['archive_extra_members'] = [tar_member('triple-beam/README.md', b'x')]
    elif case == 'traversal-member':
        appium_options['archive_extra_members'] = [tar_member('../x', b'x')]
    elif case == 'absolute-member':
        appium_options['archive_extra_members'] = [tar_member('/x', b'x')]
    elif case == 'root-file':
        appium_options['archive_extra_members'] = [tar_member('package', b'x')]
    appium, _ = write_package(archives, 'appium', APPIUM, **appium_options)
    driver_dependencies = {'appium-webdriveragent': WDA}
    driver_manifest_dependencies = dict(driver_dependencies)
    if case == 'archive-deps-mismatch':
        driver_manifest_dependencies['appium-webdriveragent'] = '16.17.6'
    peer_cases = {
        'peer-meta-match', 'lock-only-optional', 'lock-invalid-optional', 'archive-invalid-optional',
    }
    driver_peers = {'required-peer': '1.0.0'} if case in peer_cases else None
    driver_peer_meta = None
    driver_manifest_peer_meta = None
    if case in ('peer-meta-match', 'archive-invalid-optional'):
        driver_peer_meta = {'required-peer': {'optional': True}}
        driver_manifest_peer_meta = {'required-peer': {'optional': True}}
    if case == 'archive-invalid-optional':
        driver_manifest_peer_meta = {'required-peer': {'optional': 'true'}}
    driver, _ = write_package(
        archives, 'appium-xcuitest-driver', DRIVER, dependencies=driver_dependencies,
        manifest_dependencies=driver_manifest_dependencies, peers=driver_peers,
        peer_meta=driver_peer_meta, manifest_peer_meta=driver_manifest_peer_meta)
    if case == 'lock-only-optional':
        driver['peerDependenciesMeta'] = {'required-peer': {'optional': True}}
    elif case == 'lock-invalid-optional':
        driver['peerDependenciesMeta'] = {'required-peer': {'optional': 'true'}}

    nested_version = '16.17.6' if case == 'wrong-nested' else WDA
    wda_options = {}
    if case == 'archive-name-mismatch':
        wda_options['manifest_name'] = 'wrong-webdriveragent'
    elif case == 'archive-version-mismatch':
        wda_options['manifest_version'] = '16.17.6'
    elif case == 'duplicate-archive-key':
        wda_options['raw_manifest'] = (
            b'{"name":"appium-webdriveragent","name":"appium-webdriveragent",'
            b'"version":"16.17.7"}\n')
    wda_nested, wda_nested_archive = write_package(
        archives, 'appium-webdriveragent', nested_version, **wda_options)
    wda_hoisted = wda_nested
    if case == 'wrong-nested':
        wda_hoisted, _ = write_package(archives, 'appium-webdriveragent', WDA)

    home_entries = {DRIVER_LOCATION: driver}
    if case == 'hoisted':
        home_entries[HOISTED_WDA] = wda_hoisted
    else:
        home_entries[NESTED_WDA] = wda_nested
        if case == 'wrong-nested':
            home_entries[HOISTED_WDA] = wda_hoisted

    if case == 'duplicate-manifest-key':
        (global_dir / 'package.json').write_text(
            '{"dependencies":{"appium":"3.9.1"},"dependencies":{"appium":"3.9.1"}}\n', encoding='utf-8')
    else:
        write_json(global_dir / 'package.json', {'dependencies': {'appium': APPIUM}})
    write_json(home_dir / 'package.json', {'dependencies': {'appium-xcuitest-driver': DRIVER}})
    write_lock(
        global_dir / 'package-lock.json', {'appium': APPIUM}, {'node_modules/appium': appium},
        duplicate_key=(case == 'duplicate-lock-key'))
    write_lock(
        home_dir / 'package-lock.json', {'appium-xcuitest-driver': DRIVER}, home_entries)

    if case == 'missing-payload':
        wda_nested_archive.unlink()
    elif case == 'changed-payload':
        with wda_nested_archive.open('ab') as stream:
            stream.write(b'x')

    return {
        'archives': archives,
        'global_dir': global_dir,
        'home_dir': home_dir,
        'global_lock': global_dir / 'package-lock.json',
        'home_lock': home_dir / 'package-lock.json',
    }


def run_cli(fixture, global_sha256=None, home_sha256=None):
    if global_sha256 is None:
        global_sha256 = sha256_file(fixture['global_lock'])
    if home_sha256 is None:
        home_sha256 = sha256_file(fixture['home_lock'])
    command = [
        sys.executable, str(script),
        '--global-dir', str(fixture['global_dir']),
        '--global-sha256', global_sha256,
        '--home-dir', str(fixture['home_dir']),
        '--home-sha256', home_sha256,
        '--archives', str(fixture['archives']),
    ]
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def success_stdout(resolution):
    return (
        'npm-package-pins: ok\n'
        'appium: 3.9.1 (global direct)\n'
        'appium-xcuitest-driver: 12.22.8 (home direct)\n'
        'appium-webdriveragent: 16.17.7 ({0})\n'
        'locked packages: global=1 home=2 unique-archives=3\n'.format(resolution)
    ).encode('utf-8')


def detail(result):
    return 'status {0}, stdout {1!r}, stderr {2!r}'.format(result.returncode, result.stdout, result.stderr)


def successful(result, resolution):
    return (result.returncode == 0 and result.stdout == success_stdout(resolution) and result.stderr == b'')


def failed_cleanly(result, status, word):
    stderr = result.stderr.decode('utf-8', 'replace')
    return (result.returncode == status and result.stdout == b'' and stderr.startswith('npm-package-pins: ') and
            word in stderr and stderr.count('\n') == 1)


fixture = make_fixture('nested')
result = run_cli(fixture)
check(
    'nested appium-webdriveragent: exact deterministic success output',
    successful(result, 'nested'), detail(result))

fixture = make_fixture('hoisted')
result = run_cli(fixture)
check(
    'hoisted appium-webdriveragent: exact deterministic success output',
    successful(result, 'hoisted'), detail(result))

fixture = make_fixture('peer-meta-match')
result = run_cli(fixture)
check(
    'matching optional peer metadata with the peer absent: exact deterministic success output',
    successful(result, 'nested'), detail(result))

fixture = make_fixture('alternate-top')
result = run_cli(fixture)
check(
    'single archive top-level directory triple-beam: exact deterministic success output',
    successful(result, 'nested'), detail(result))

fixture = make_fixture('wrong-nested')
result = run_cli(fixture)
check(
    'wrong nested appium-webdriveragent wins over a correct hoisted copy: verification failure, no stdout',
    failed_cleanly(result, 1, 'not exact 16.17.7'), detail(result))

fixture = make_fixture('trusted-drift')
trusted = sha256_file(fixture['global_lock'])
drifted = ('1' if trusted[0] == '0' else '0') + trusted[1:]
result = run_cli(fixture, global_sha256=drifted)
check(
    'trusted lock digest drift: verification failure before any archive acceptance, no stdout',
    failed_cleanly(result, 1, 'SHA-256 mismatch'), detail(result))

failure_cases = [
    ('two-top-levels', 1, 'different top-level directory',
     'two top-level directories in one tarball: verification failure, no partial stdout'),
    ('missing-archive-manifest', 1, 'triple-beam/package.json',
     'a missing manifest below the tarball top-level directory: verification failure naming its actual path'),
    ('traversal-member', 1, '../x',
     'a traversal tarball member: verification failure naming the actual path, no partial stdout'),
    ('absolute-member', 1, '/x',
     'an absolute tarball member: verification failure naming the actual path, no partial stdout'),
    ('root-file', 1, 'archive root',
     'a root-level file beside the tarball top-level directory: verification failure, no partial stdout'),
    ('missing-payload', 1, 'missing locked archive',
     'a missing locked tarball payload: verification failure, no partial stdout'),
    ('changed-payload', 1, 'SHA-512 mismatch',
     'a changed locked tarball payload: verification failure, no partial stdout'),
    ('archive-name-mismatch', 1, 'package name mismatch',
     'archive manifest package-name identity mismatch: verification failure, no partial stdout'),
    ('archive-version-mismatch', 1, 'version mismatch',
     'archive manifest version identity mismatch: verification failure, no partial stdout'),
    ('archive-deps-mismatch', 1, 'dependencies map mismatch',
     'archive manifest dependency-map mismatch: verification failure, no partial stdout'),
    ('lock-only-optional', 1, 'peerDependenciesMeta mismatch',
     'lock-only optional peer metadata: verification failure, no stdout'),
    ('lock-invalid-optional', 2, 'optional is not a boolean',
     'a non-boolean lock peer optional flag: invalid input, no stdout'),
    ('archive-invalid-optional', 1, 'optional is not a boolean',
     'a non-boolean archive peer optional flag: verification failure, no stdout'),
    ('duplicate-lock-key', 2, 'duplicate JSON key',
     'duplicate JSON keys in a package lock: invalid input, no partial stdout'),
    ('duplicate-manifest-key', 2, 'duplicate JSON key',
     'duplicate JSON keys in package.json: invalid input, no partial stdout'),
    ('duplicate-archive-key', 1, 'duplicate JSON key',
     'duplicate JSON keys in an archive manifest: verification failure, no partial stdout'),
]
for case, status, word, what in failure_cases:
    fixture = make_fixture(case)
    result = run_cli(fixture)
    check(what, failed_cleanly(result, status, word), detail(result))

print('{0} of {1} checks passed'.format(checks - failed, checks))
sys.exit(1 if failed else 0)
PY
