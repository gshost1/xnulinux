#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check two exact offline npm package-lock candidates against content-addressed tarballs.

Each candidate directory contains package.json and package-lock.json. The lock must be lockfileVersion 3, its exact
bytes must match the independently trusted SHA-256 passed for that candidate, and its packages map must contain the
empty root location whose dependencies match package.json exactly. Duplicate keys are rejected in every JSON object.
The global candidate must have exact direct appium 3.9.1; the home candidate must have exact direct
appium-xcuitest-driver 12.22.8. The driver must declare appium-webdriveragent, whose resolved entry is taken first
from node_modules/appium-xcuitest-driver/node_modules/appium-webdriveragent and then, only when absent there, from
node_modules/appium-webdriveragent; the selected entry must be version 16.17.7.

Every non-root lock entry, direct or transitive, must be a non-link package at a valid nested node_modules location,
must resolve to an HTTPS registry.npmjs.org .tgz URL, and must carry one canonical sha512 SRI. The shared archive
directory is read only through the corresponding <lowercase-hex-sha512>.tgz file. That file's SHA-512 must match the
SRI bytes. Its tar stream is inspected with tarfile without extraction: every member must be relative, have no
traversal, empty or current-directory component, and share one first path component; a root member is accepted only as
the explicit directory entry for that component. Exactly one regular <top>/package.json is read, duplicate keys are
rejected there too, and the manifest's name, version, dependencies, optionalDependencies, peerDependencies and
peerDependenciesMeta must equal the lock entry exactly. Invalid peer optional flags fail closed.
Nothing is written to stdout until every candidate entry has passed; success is a deterministic summary.

This is a preflight of the supplied candidate content only. It is not an npm dependency solver, does not evaluate
semver, does not prove that npm would install the same tree, runs no lifecycle script or installation, and proves
nothing about a guest. It uses only Python's standard library and makes no npm or network call.

Exit: 0 checked; 1 a trusted digest, required pin, archive digest or archive payload does not match; 2 wrong usage,
invalid input or a missing input file.
"""
import argparse
import base64
import binascii
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tarfile
import urllib.parse

SHA256_RE = re.compile(r'[0-9a-f]{64}')
REGISTRY_NETLOC = 'registry.npmjs.org'
DEPENDENCY_MAP_FIELDS = ('dependencies', 'optionalDependencies', 'peerDependencies')
APPIUM_VERSION = '3.9.1'
DRIVER_VERSION = '12.22.8'
WEBDRIVERAGENT_VERSION = '16.17.7'


class InputError(Exception):
    pass


class VerificationError(Exception):
    pass


class DuplicateKeyError(Exception):
    def __init__(self, key):
        super().__init__(key)
        self.key = key


class InvalidConstantError(Exception):
    def __init__(self, value):
        super().__init__(value)
        self.value = value


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DuplicateKeyError(key)
        result[key] = value
    return result


def reject_constant(value):
    raise InvalidConstantError(value)


def strict_json(data, label, error_type):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise error_type(f'{label}: not UTF-8 text') from error
    try:
        result = json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except DuplicateKeyError as error:
        raise error_type(f'{label}: duplicate JSON key {error.key!r}') from error
    except InvalidConstantError as error:
        raise error_type(f'{label}: non-JSON constant {error.value!r}') from error
    except json.JSONDecodeError as error:
        raise error_type(f'{label}: invalid JSON at line {error.lineno} column {error.colno}') from error
    if not isinstance(result, dict):
        raise error_type(f'{label}: top-level JSON value is not an object')
    return result


def read_bytes(path, label, error_type=InputError):
    try:
        return path.read_bytes()
    except OSError as error:
        raise error_type(f'{label} {path}: {error.strerror or error}') from error


def dependency_map(obj, field, label, error_type=InputError):
    if field not in obj:
        return {}
    value = obj[field]
    if not isinstance(value, dict):
        raise error_type(f'{label}: {field} is not a dependency map')
    for name, spec in value.items():
        if not isinstance(name, str) or not name:
            raise error_type(f'{label}: {field} has an invalid dependency name')
        if not isinstance(spec, str):
            raise error_type(f'{label}: {field}.{name} is not a version/requirement string')
    return dict(value)


def peer_dependencies_meta(obj, label, error_type=InputError):
    if 'peerDependenciesMeta' not in obj:
        return {}
    value = obj['peerDependenciesMeta']
    if not isinstance(value, dict):
        raise error_type(f'{label}: peerDependenciesMeta is not an object')
    for name, metadata in value.items():
        if not isinstance(name, str) or not name:
            raise error_type(f'{label}: peerDependenciesMeta has an invalid dependency name')
        if not isinstance(metadata, dict):
            raise error_type(f'{label}: peerDependenciesMeta.{name} is not an object')
        optional = metadata.get('optional', False)
        if not isinstance(optional, bool):
            raise error_type(f'{label}: peerDependenciesMeta.{name}.optional is not a boolean')
    return dict(value)


def invalid_location(label, location, detail):
    raise InputError(f'{label}: invalid package location {location!r}: {detail}')


def validate_location_text(segment, label, location):
    if segment in ('', '.', '..'):
        invalid_location(label, location, 'empty or traversal path segment')
    for character in segment:
        if character == '\\' or character.isspace() or ord(character) < 32 or ord(character) == 127:
            invalid_location(label, location, f'invalid character in path segment {segment!r}')


def package_name_from_location(location, label):
    parts = location.split('/')
    if len(parts) < 2 or parts[0] != 'node_modules':
        invalid_location(label, location, 'does not start at node_modules')
    position = 1
    package_name = None
    while position < len(parts):
        first = parts[position]
        if first.startswith('@'):
            if len(first) == 1:
                invalid_location(label, location, 'empty npm scope')
            validate_location_text(first[1:], label, location)
            if position + 1 >= len(parts):
                invalid_location(label, location, 'scoped package has no package-name segment')
            second = parts[position + 1]
            if second.startswith('@') or second == 'node_modules':
                invalid_location(label, location, 'malformed scoped package name')
            validate_location_text(second, label, location)
            package_name = first + '/' + second
            position += 2
        else:
            if first == 'node_modules':
                invalid_location(label, location, 'node_modules where a package name was expected')
            validate_location_text(first, label, location)
            package_name = first
            position += 1
        if position == len(parts):
            break
        if parts[position] != 'node_modules':
            invalid_location(label, location, 'nested package is not separated by node_modules')
        position += 1
        if position == len(parts):
            invalid_location(label, location, 'trailing node_modules path segment')
    return package_name


def registry_tarball_location(url, label, location):
    if not isinstance(url, str):
        raise InputError(f'{label}: {location} resolved is not a string')
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as error:
        raise InputError(f'{label}: {location} resolved is not a valid URL') from error
    if (parts.scheme != 'https' or parts.netloc != REGISTRY_NETLOC or not parts.path.startswith('/') or
            not parts.path.endswith('.tgz') or parts.query or parts.fragment):
        raise InputError(
            f'{label}: {location} resolved is not an HTTPS registry.npmjs.org .tgz tarball URL')


def sha512_hex_from_sri(integrity, label, location):
    if not isinstance(integrity, str):
        raise InputError(f'{label}: {location} integrity is not a string')
    prefix = 'sha512-'
    if not integrity.startswith(prefix):
        raise InputError(f'{label}: {location} integrity is not a sha512 SRI')
    encoded = integrity[len(prefix):]
    try:
        raw = base64.b64decode(encoded.encode('ascii'), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as error:
        raise InputError(f'{label}: {location} integrity is not canonical base64 sha512') from error
    if len(raw) != 64 or base64.b64encode(raw).decode('ascii') != encoded:
        raise InputError(f'{label}: {location} integrity is not canonical base64 sha512')
    return raw.hex()


def validate_lock_entry(location, value, label):
    entry_label = f'{label}: {location}'
    if not isinstance(value, dict):
        raise InputError(f'{entry_label} lock entry is not an object')
    if value.get('link'):
        raise InputError(f'{entry_label} is a link entry')
    name = package_name_from_location(location, label)
    version = value.get('version')
    if not isinstance(version, str) or not version:
        raise InputError(f'{entry_label} has no version string')
    registry_tarball_location(value.get('resolved'), label, location)
    digest = sha512_hex_from_sri(value.get('integrity'), label, location)
    dependency_maps = {
        field: dependency_map(value, field, entry_label + ' lock entry')
        for field in DEPENDENCY_MAP_FIELDS
    }
    return {
        'location': location,
        'name': name,
        'version': version,
        'integrity': value['integrity'],
        'digest': digest,
        'dependency_maps': dependency_maps,
        'peer_dependencies_meta': peer_dependencies_meta(value, entry_label + ' lock entry'),
    }


def load_candidate(label, directory, trusted_sha256):
    if not directory.is_dir():
        raise InputError(f'{label} candidate {directory}: not a directory')
    manifest_path = directory / 'package.json'
    lock_path = directory / 'package-lock.json'
    lock_data = read_bytes(lock_path, f'{label} package-lock.json')
    actual_sha256 = hashlib.sha256(lock_data).hexdigest()
    if actual_sha256 != trusted_sha256:
        raise VerificationError(
            f'{label} package-lock.json {lock_path}: SHA-256 mismatch: trusted {trusted_sha256}, '
            f'actual {actual_sha256}')
    lock = strict_json(lock_data, f'{label} package-lock.json {lock_path}', InputError)
    manifest = strict_json(
        read_bytes(manifest_path, f'{label} package.json'), f'{label} package.json {manifest_path}', InputError)

    if lock.get('lockfileVersion') != 3:
        raise InputError(f'{label} package-lock.json {lock_path}: lockfileVersion is not 3')
    packages = lock.get('packages')
    if not isinstance(packages, dict):
        raise InputError(f'{label} package-lock.json {lock_path}: packages is not an object')
    if '' not in packages:
        raise InputError(f'{label} package-lock.json {lock_path}: packages has no empty root location')
    root = packages['']
    if not isinstance(root, dict):
        raise InputError(f'{label} package-lock.json {lock_path}: root lock entry is not an object')

    manifest_dependencies = dependency_map(
        manifest, 'dependencies', f'{label} package.json {manifest_path}')
    root_dependencies = dependency_map(
        root, 'dependencies', f'{label} package-lock.json {lock_path} root entry')
    if root_dependencies != manifest_dependencies:
        raise VerificationError(f'{label}: lock root dependencies do not match package.json dependencies')

    entries = {}
    for location in sorted(packages):
        if location == '':
            continue
        entries[location] = validate_lock_entry(location, packages[location], label)
    return {
        'entries': entries,
        'root_dependencies': root_dependencies,
    }


def require_direct(candidate, label, package, version):
    spec = candidate['root_dependencies'].get(package)
    if spec != version:
        raise VerificationError(
            f'{label}: direct {package} requirement is {spec!r}, not exact {version}')
    location = 'node_modules/' + package
    entry = candidate['entries'].get(location)
    if entry is None:
        raise VerificationError(f'{label}: direct {package} has no lock entry at {location}')
    if entry['version'] != version:
        raise VerificationError(
            f'{label}: direct {package} is locked at {entry["version"]}, not exact {version}')
    return entry


def require_webdriveragent(candidate, label):
    driver_location = 'node_modules/appium-xcuitest-driver'
    driver = candidate['entries'].get(driver_location)
    if driver is None:
        raise VerificationError(f'{label}: appium-xcuitest-driver has no lock entry at {driver_location}')
    if 'appium-webdriveragent' not in driver['dependency_maps']['dependencies']:
        raise VerificationError(
            f'{label}: appium-xcuitest-driver does not declare appium-webdriveragent')
    nested_location = 'node_modules/appium-xcuitest-driver/node_modules/appium-webdriveragent'
    hoisted_location = 'node_modules/appium-webdriveragent'
    if nested_location in candidate['entries']:
        selected = candidate['entries'][nested_location]
        resolution = 'nested'
    elif hoisted_location in candidate['entries']:
        selected = candidate['entries'][hoisted_location]
        resolution = 'hoisted'
    else:
        raise VerificationError(f'{label}: appium-webdriveragent is declared but has no nested or hoisted lock entry')
    if selected['version'] != WEBDRIVERAGENT_VERSION:
        raise VerificationError(
            f'{label}: {selected["location"]} is version {selected["version"]}, '
            f'not exact {WEBDRIVERAGENT_VERSION}')
    return selected, resolution


def tar_member_path_parts(member, archive_path):
    name = member.name
    if name.startswith('/'):
        raise VerificationError(f'archive {archive_path}: member {name!r} is an absolute path')
    path = name[:-1] if member.isdir() and name.endswith('/') else name
    parts = path.split('/')
    if '..' in parts:
        raise VerificationError(f'archive {archive_path}: member {name!r} contains a traversal path component')
    if any(part in ('', '.') for part in parts):
        raise VerificationError(
            f'archive {archive_path}: member {name!r} contains an empty or current-directory path component')
    return parts


def tar_manifest(archive_data, archive_path):
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_data), mode='r:gz') as archive:
            members = archive.getmembers()
            member_paths = []
            top = None
            for member in members:
                parts = tar_member_path_parts(member, archive_path)
                if len(parts) == 1 and not member.isdir():
                    raise VerificationError(
                        f'archive {archive_path}: member {member.name!r} is at the archive root, '
                        'not under a single top-level directory')
                if top is None:
                    top = parts[0]
                elif parts[0] != top:
                    raise VerificationError(
                        f'archive {archive_path}: member {member.name!r} has a different top-level directory '
                        f'than {top!r}')
                member_paths.append((member, '/'.join(parts)))
            if top is None:
                raise VerificationError(f'archive {archive_path}: no entries')
            manifest_path = top + '/package.json'
            manifests = [member for member, path in member_paths if path == manifest_path]
            if len(manifests) != 1:
                raise VerificationError(
                    f'archive {archive_path}: expected exactly one {manifest_path} entry, found {len(manifests)}')
            member = manifests[0]
            if not member.isreg():
                raise VerificationError(f'archive {archive_path}: {manifest_path} is not a regular file')
            stream = archive.extractfile(member)
            if stream is None:
                raise VerificationError(f'archive {archive_path}: {manifest_path} cannot be read')
            payload = stream.read()
    except VerificationError:
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError) as error:
        raise VerificationError(f'archive {archive_path}: cannot be inspected as a gzip tar archive') from error
    return strict_json(payload, f'archive {archive_path} {manifest_path}', VerificationError), manifest_path


def verify_entry_archive(entry, archives_directory):
    archive_path = archives_directory / (entry['digest'] + '.tgz')
    if not archive_path.is_file():
        raise VerificationError(
            f'archive {archive_path}: missing locked archive for {entry["name"]} at {entry["location"]}')
    archive_data = read_bytes(archive_path, 'archive', VerificationError)
    actual_digest = hashlib.sha512(archive_data).hexdigest()
    if actual_digest != entry['digest']:
        raise VerificationError(
            f'archive {archive_path}: SHA-512 mismatch for {entry["name"]}: locked {entry["digest"]}, '
            f'actual {actual_digest}')
    manifest, manifest_path = tar_manifest(archive_data, archive_path)

    manifest_name = manifest.get('name')
    manifest_version = manifest.get('version')
    if not isinstance(manifest_name, str) or not manifest_name:
        raise VerificationError(f'archive {archive_path}: {manifest_path} has no name string')
    if not isinstance(manifest_version, str) or not manifest_version:
        raise VerificationError(f'archive {archive_path}: {manifest_path} has no version string')
    if manifest_name != entry['name']:
        raise VerificationError(
            f'archive {archive_path}: package name mismatch at {entry["location"]}: lock location is '
            f'{entry["name"]}, archive is {manifest_name}')
    if manifest_version != entry['version']:
        raise VerificationError(
            f'archive {archive_path}: version mismatch for {entry["name"]}: lock is {entry["version"]}, '
            f'archive is {manifest_version}')
    for field in DEPENDENCY_MAP_FIELDS:
        archive_map = dependency_map(
            manifest, field, f'archive {archive_path} {manifest_path}', VerificationError)
        if archive_map != entry['dependency_maps'][field]:
            raise VerificationError(
                f'archive {archive_path}: {field} map mismatch for {entry["name"]} at {entry["location"]}')
    archive_peer_meta = peer_dependencies_meta(
        manifest, f'archive {archive_path} {manifest_path}', VerificationError)
    if archive_peer_meta != entry['peer_dependencies_meta']:
        raise VerificationError(
            f'archive {archive_path}: peerDependenciesMeta mismatch for {entry["name"]} at {entry["location"]}')


def verify_candidate_archives(candidate, archives_directory):
    for location in sorted(candidate['entries']):
        verify_entry_archive(candidate['entries'][location], archives_directory)


def success_summary(global_candidate, home_candidate, webdriveragent_resolution):
    unique_digests = {
        entry['digest']
        for candidate in (global_candidate, home_candidate)
        for entry in candidate['entries'].values()
    }
    lines = [
        'npm-package-pins: ok',
        f'appium: {APPIUM_VERSION} (global direct)',
        f'appium-xcuitest-driver: {DRIVER_VERSION} (home direct)',
        f'appium-webdriveragent: {WEBDRIVERAGENT_VERSION} ({webdriveragent_resolution})',
        'locked packages: '
        f'global={len(global_candidate["entries"])} home={len(home_candidate["entries"])} '
        f'unique-archives={len(unique_digests)}',
    ]
    return '\n'.join(lines) + '\n'


def fail(message, status):
    print(f'npm-package-pins: {message}', file=sys.stderr)
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='check exact offline npm package-lock candidates against content-addressed tarballs',
        allow_abbrev=False)
    parser.add_argument('--global-dir', required=True, type=Path, metavar='DIR',
                        help='candidate directory whose direct dependency is appium')
    parser.add_argument('--global-sha256', required=True, metavar='HEX',
                        help='trusted lowercase SHA-256 of the global package-lock.json bytes')
    parser.add_argument('--home-dir', required=True, type=Path, metavar='DIR',
                        help='candidate directory whose direct dependency is appium-xcuitest-driver')
    parser.add_argument('--home-sha256', required=True, metavar='HEX',
                        help='trusted lowercase SHA-256 of the home package-lock.json bytes')
    parser.add_argument('--archives', required=True, type=Path, metavar='DIR',
                        help='shared directory of <lowercase-hex-sha512>.tgz files')
    args = parser.parse_args(argv)

    try:
        if not SHA256_RE.fullmatch(args.global_sha256):
            raise InputError('--global-sha256 is not a lowercase 64-digit hexadecimal digest')
        if not SHA256_RE.fullmatch(args.home_sha256):
            raise InputError('--home-sha256 is not a lowercase 64-digit hexadecimal digest')
        if not args.archives.is_dir():
            raise InputError(f'archives {args.archives}: not a directory')

        global_candidate = load_candidate('global', args.global_dir, args.global_sha256)
        home_candidate = load_candidate('home', args.home_dir, args.home_sha256)
        require_direct(global_candidate, 'global', 'appium', APPIUM_VERSION)
        require_direct(home_candidate, 'home', 'appium-xcuitest-driver', DRIVER_VERSION)
        webdriveragent, webdriveragent_resolution = require_webdriveragent(home_candidate, 'home')
        verify_candidate_archives(global_candidate, args.archives)
        verify_candidate_archives(home_candidate, args.archives)
    except InputError as error:
        return fail(error, 2)
    except VerificationError as error:
        return fail(error, 1)

    sys.stdout.write(success_summary(global_candidate, home_candidate, webdriveragent_resolution))
    return 0


if __name__ == '__main__':
    sys.exit(main())
