#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Verify one exact offline package-input directory and print exact Debian requests.

Usage: /usr/bin/python3 verify-package-inputs.py DIRECTORY TRUSTED_SHA256

DIRECTORY contains direct.tsv, deb.lock, debs/, global/package.json, global/package-lock.json,
home/package.json, home/package-lock.json, tarballs/ and pins.sha256. TRUSTED_SHA256 is the independently trusted
lowercase SHA-256 of the exact pins.sha256 bytes. pins.sha256 itself is canonical UTF-8 text: six LF-terminated lines,
each a lowercase SHA-256, two spaces and a relative name, in exactly this order: deb.lock, direct.tsv,
global/package-lock.json, global/package.json, home/package-lock.json, home/package.json. Every one of those six
files is hashed before any package verifier is trusted.

The exact .deb closure is checked by the sibling host-package-pins.py --check-closure using direct.tsv, deb.lock and
debs/. The exact npm payloads are checked by npm-package-pins.py using global/, home/ and tarballs/. Child output is
buffered; nothing is written here until every check has succeeded, and success stdout is exactly the Debian verifier's
exact requests. This CLI itself makes no network, npm, installer or lifecycle-script call.

In addition, both npm v3 locks are checked for package-graph presence with only the Python standard library. Required
non-peer dependencies are resolved from the depending package first through its nearest nested node_modules directory
and then through each ancestor node_modules directory. Peer dependencies are resolved from the depending package's
containing node_modules directory and then through each ancestor node_modules directory, never through a node_modules
directory below the depending package itself. Scoped package names are handled as their two path segments. In non-root
package entries, optional dependencies and optional peers may be absent, but are traversed when present. Cycles are
visited once. A missing required transitive dependency and any non-root lock entry unreachable from the root are
verification failures. Root devDependencies, optionalDependencies, peerDependencies, workspaces or overrides in either
package.json or the lock root are unsupported and fail closed, even when empty. This is a graph-presence check only:
it evaluates no npm semver, is not a dependency solver, runs no installer, and proves nothing about a guest.

Exit: 0 verified; 1 a trusted digest, pinned input, package payload, child verification or npm graph reachability
check fails; 2 wrong usage, invalid input, a missing input file or unsupported input shape.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

SHA256_RE = re.compile(r'[0-9a-f]{64}')
PIN_NAMES = (
    'deb.lock',
    'direct.tsv',
    'global/package-lock.json',
    'global/package.json',
    'home/package-lock.json',
    'home/package.json',
)
ROOT_UNSUPPORTED_FIELDS = (
    'devDependencies', 'optionalDependencies', 'peerDependencies', 'workspaces', 'overrides',
)


class InputError(Exception):
    pass


class VerificationError(Exception):
    pass


class ChildFailure(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class DuplicateKeyError(Exception):
    def __init__(self, key):
        super().__init__(key)
        self.key = key


class InvalidConstantError(Exception):
    def __init__(self, value):
        super().__init__(value)
        self.value = value


def read_bytes(path, label):
    try:
        return path.read_bytes()
    except OSError as error:
        raise InputError(f'{label} {path}: {error.strerror or error}') from error


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def parse_pins(data, path):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise InputError(f'pins.sha256 {path}: not UTF-8 text') from error
    if '\r' in text:
        raise InputError(f'pins.sha256 {path}: carriage return in a line')
    if not text.endswith('\n'):
        raise InputError(f'pins.sha256 {path}: last line has no final newline')
    lines = text[:-1].split('\n')
    if len(lines) != len(PIN_NAMES):
        raise InputError(f'pins.sha256 {path}: expected exactly {len(PIN_NAMES)} canonical lines')
    digests = {}
    for number, (line, name) in enumerate(zip(lines, PIN_NAMES), 1):
        wanted_length = 64 + 2 + len(name)
        if len(line) != wanted_length or line[64:] != '  ' + name or not SHA256_RE.fullmatch(line[:64]):
            raise InputError(
                f'pins.sha256 {path}:{number}: not the canonical line for {name} in the fixed order')
        digests[name] = line[:64]
    return digests


def read_input_files(root):
    files = {}
    for name in PIN_NAMES:
        files[name] = read_bytes(root / name, name)
    return files


def verify_file_digests(root, files, digests):
    for name in PIN_NAMES:
        actual = sha256(files[name])
        if actual != digests[name]:
            raise VerificationError(
                f'{name} {root / name}: SHA-256 mismatch: pinned {digests[name]}, actual {actual}')


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(key)
        result[key] = value
    return result


def reject_constant(value):
    raise InvalidConstantError(value)


def strict_json(data, label):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise InputError(f'{label}: not UTF-8 text') from error
    try:
        result = json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except DuplicateKeyError as error:
        raise InputError(f'{label}: duplicate JSON key {error.key!r}') from error
    except InvalidConstantError as error:
        raise InputError(f'{label}: non-JSON constant {error.value!r}') from error
    except RecursionError as error:
        raise InputError(f'{label}: JSON nesting is too deep') from error
    except json.JSONDecodeError as error:
        raise InputError(f'{label}: invalid JSON at line {error.lineno} column {error.colno}') from error
    if not isinstance(result, dict):
        raise InputError(f'{label}: top-level JSON value is not an object')
    return result


def valid_segment(segment):
    if segment in ('', '.', '..'):
        return False
    for character in segment:
        if character == '\\' or character.isspace() or ord(character) < 32 or ord(character) == 127:
            return False
    return True


def valid_package_name(name):
    if not isinstance(name, str) or not name:
        return False
    if name.startswith('@'):
        scope, separator, package = name.partition('/')
        return bool(separator) and valid_segment(scope[1:]) and valid_segment(package) and '/' not in package
    return '/' not in name and valid_segment(name)


def invalid_location(label, location, detail):
    raise InputError(f'{label}: invalid package location {location!r}: {detail}')


def validate_location(location, label):
    parts = location.split('/')
    if len(parts) < 2 or parts[0] != 'node_modules':
        invalid_location(label, location, 'does not start at node_modules')
    position = 1
    while position < len(parts):
        first = parts[position]
        if first.startswith('@'):
            if len(first) == 1 or not valid_segment(first[1:]):
                invalid_location(label, location, 'invalid npm scope')
            if position + 1 >= len(parts):
                invalid_location(label, location, 'scoped package has no package-name segment')
            second = parts[position + 1]
            if second.startswith('@') or second == 'node_modules' or not valid_segment(second):
                invalid_location(label, location, 'malformed scoped package name')
            position += 2
        else:
            if first == 'node_modules' or not valid_segment(first):
                invalid_location(label, location, 'invalid package-name path segment')
            position += 1
        if position == len(parts):
            return
        if parts[position] != 'node_modules':
            invalid_location(label, location, 'nested package is not separated by node_modules')
        position += 1
        if position == len(parts):
            invalid_location(label, location, 'trailing node_modules path segment')


def dependency_map(obj, field, label):
    if field not in obj:
        return {}
    value = obj[field]
    if not isinstance(value, dict):
        raise InputError(f'{label}: {field} is not a dependency map')
    for name, spec in value.items():
        if not valid_package_name(name):
            raise InputError(f'{label}: {field} has invalid dependency name {name!r}')
        if not isinstance(spec, str):
            raise InputError(f'{label}: {field}.{name} is not a requirement string')
    return dict(value)


def peer_dependencies_meta(entry, label):
    if 'peerDependenciesMeta' not in entry:
        return {}
    value = entry['peerDependenciesMeta']
    if not isinstance(value, dict):
        raise InputError(f'{label}: peerDependenciesMeta is not an object')
    result = {}
    for name, metadata in value.items():
        if not valid_package_name(name):
            raise InputError(f'{label}: peerDependenciesMeta has invalid dependency name {name!r}')
        if not isinstance(metadata, dict):
            raise InputError(f'{label}: peerDependenciesMeta.{name} is not an object')
        optional = metadata.get('optional', False)
        if not isinstance(optional, bool):
            raise InputError(f'{label}: peerDependenciesMeta.{name}.optional is not a boolean')
        result[name] = optional
    return result


def unsupported_root_fields(obj, label):
    unsupported = [field for field in ROOT_UNSUPPORTED_FIELDS if field in obj]
    if unsupported:
        raise InputError(
            f'{label}: unsupported root dependency group' + ('s' if len(unsupported) > 1 else '') +
            ' or field' + ('s' if len(unsupported) > 1 else '') + ': ' + ', '.join(unsupported))


def dependency_requirements(entry, label):
    dependencies = dependency_map(entry, 'dependencies', label)
    optional_dependencies = dependency_map(entry, 'optionalDependencies', label)
    peer_dependencies = dependency_map(entry, 'peerDependencies', label)
    peer_meta = peer_dependencies_meta(entry, label)
    required = set(dependencies)
    optional = set(optional_dependencies)
    for name in peer_dependencies:
        if peer_meta.get(name, False):
            optional.add(name)
        else:
            required.add(name)
    optional -= required
    return required, optional, set(peer_dependencies)


def resolution_candidates(dependent_location, package_name, peer=False):
    if dependent_location == '':
        return ['node_modules/' + package_name]
    candidates = []
    if not peer:
        candidates.append(dependent_location + '/node_modules/' + package_name)
    parts = dependent_location.split('/')
    node_positions = [position for position, part in enumerate(parts) if part == 'node_modules']
    for position in reversed(node_positions):
        candidate = '/'.join(parts[:position + 1]) + '/' + package_name
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def resolve_dependency(entries, dependent_location, package_name, peer=False):
    for location in resolution_candidates(dependent_location, package_name, peer):
        if location in entries:
            return location
    return None


def display_location(location):
    return '<root>' if location == '' else location


def check_npm_graph(lock_data, manifest_data, label, manifest_label):
    lock = strict_json(lock_data, label)
    manifest = strict_json(manifest_data, manifest_label)
    if lock.get('lockfileVersion') != 3:
        raise InputError(f'{label}: lockfileVersion is not 3')
    packages = lock.get('packages')
    if not isinstance(packages, dict):
        raise InputError(f'{label}: packages is not an object')
    if '' not in packages:
        raise InputError(f'{label}: packages has no empty root location')
    root = packages['']
    if not isinstance(root, dict):
        raise InputError(f'{label}: root lock entry is not an object')
    unsupported_root_fields(root, label)
    unsupported_root_fields(manifest, manifest_label)

    entries = {}
    for location in sorted(packages):
        if location == '':
            continue
        validate_location(location, label)
        entry = packages[location]
        if not isinstance(entry, dict):
            raise InputError(f'{label}: {location} lock entry is not an object')
        if entry.get('link'):
            raise InputError(f'{label}: {location} is a link entry')
        entries[location] = entry

    pending = ['']
    enqueued = {''}
    visited = set()
    while pending:
        location = pending.pop(0)
        if location in visited:
            continue
        visited.add(location)
        entry = root if location == '' else entries[location]
        required, optional, peers = dependency_requirements(entry, f'{label}: {display_location(location)}')
        for package_name in sorted(required):
            resolved = resolve_dependency(entries, location, package_name, package_name in peers)
            if resolved is None:
                raise VerificationError(
                    f'{label}: required dependency {package_name!r} of {display_location(location)} '
                    'has no lock entry')
            if resolved not in visited and resolved not in enqueued:
                pending.append(resolved)
                enqueued.add(resolved)
        for package_name in sorted(optional):
            resolved = resolve_dependency(entries, location, package_name, package_name in peers)
            if resolved is not None and resolved not in visited and resolved not in enqueued:
                pending.append(resolved)
                enqueued.add(resolved)

    unreachable = sorted(set(entries) - visited)
    if unreachable:
        raise VerificationError(
            f'{label}: unreachable package-lock entr' + ('ies' if len(unreachable) > 1 else 'y') +
            ': ' + ', '.join(unreachable))


def first_stderr_line(data):
    text = data.decode('utf-8', 'replace')
    lines = [' '.join(line.split()) for line in text.splitlines() if line.strip()]
    return lines[0] if lines else 'no error output'


def run_child(script_name, arguments):
    script = Path(__file__).resolve().with_name(script_name)
    if not script.is_file():
        raise InputError(f'{script_name} {script}: missing sibling verifier')
    try:
        result = subprocess.run(
            ['/usr/bin/python3', str(script)] + list(arguments), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as error:
        raise InputError(f'{script_name}: could not run /usr/bin/python3: {error.strerror or error}') from error
    if result.returncode:
        status = result.returncode if result.returncode in (1, 2) else 1
        raise ChildFailure(
            f'{script_name} failed (status {result.returncode}): {first_stderr_line(result.stderr)}', status)
    if result.stderr:
        raise VerificationError(f'{script_name} succeeded with unexpected stderr: {first_stderr_line(result.stderr)}')
    if not result.stdout.strip():
        raise VerificationError(f'{script_name} succeeded without its success output')
    return result.stdout


def fail(message, status):
    print(f'verify-package-inputs: {message}', file=sys.stderr)
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='verify one exact offline package-input directory and print exact Debian requests',
        allow_abbrev=False)
    parser.add_argument('directory', type=Path, metavar='DIRECTORY')
    parser.add_argument('trusted_sha256', metavar='TRUSTED_SHA256')
    args = parser.parse_args(argv)

    try:
        if not SHA256_RE.fullmatch(args.trusted_sha256):
            raise InputError('TRUSTED_SHA256 is not a lowercase 64-digit hexadecimal digest')
        root = args.directory
        if not root.is_dir():
            raise InputError(f'DIRECTORY {root}: not a directory')
        pins_path = root / 'pins.sha256'
        pins_data = read_bytes(pins_path, 'pins.sha256')
        actual_pins_digest = sha256(pins_data)
        if actual_pins_digest != args.trusted_sha256:
            raise VerificationError(
                f'pins.sha256 {pins_path}: SHA-256 mismatch: trusted {args.trusted_sha256}, '
                f'actual {actual_pins_digest}')
        digests = parse_pins(pins_data, pins_path)
        files = read_input_files(root)
        verify_file_digests(root, files, digests)

        check_npm_graph(
            files['global/package-lock.json'], files['global/package.json'],
            'global package-lock.json', 'global package.json')
        check_npm_graph(
            files['home/package-lock.json'], files['home/package.json'],
            'home package-lock.json', 'home package.json')

        host_stdout = run_child('host-package-pins.py', (
            '--direct', str(root / 'direct.tsv'),
            '--lock', str(root / 'deb.lock'),
            '--sha256', digests['deb.lock'],
            '--archives', str(root / 'debs'),
            '--check-closure',
        ))
        run_child('npm-package-pins.py', (
            '--global-dir', str(root / 'global'),
            '--global-sha256', digests['global/package-lock.json'],
            '--home-dir', str(root / 'home'),
            '--home-sha256', digests['home/package-lock.json'],
            '--archives', str(root / 'tarballs'),
        ))
    except ChildFailure as error:
        return fail(error, error.status)
    except InputError as error:
        return fail(error, 2)
    except VerificationError as error:
        return fail(error, 1)

    sys.stdout.buffer.write(host_stdout)
    return 0


if __name__ == '__main__':
    sys.exit(main())
