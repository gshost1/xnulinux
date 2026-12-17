#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check exact offline .deb pins and print exact package requests.

--direct is the canonical three-field output of host-package-manifest.py: UTF-8, LF-terminated rows of package,
architecture and exact version, sorted by unique package name. --lock is a strict four-field TSV of package,
architecture (arm64 or all), exact version and lowercase SHA-256 of that package's .deb, also UTF-8, LF-terminated,
sorted by unique package name; it carries the direct pins and any transitive pins. --sha256 is the independently
trusted lowercase SHA-256 of the exact lock bytes. --archives is a directory whose *.deb entries must be exactly the
locked files, each named <digest>.deb.

Every locked archive, including transitive pins beyond the direct inputs, is hashed and queried once with
`dpkg-deb -f ARCHIVE Package Architecture Version`; its content digest and identity must match its pin exactly, and
every direct package identity must be pinned exactly. Nothing is written to stdout until every input and archive has
passed. On success the output is the lock's deterministic exact requests, one per line: name:arm64=version for an
arm64 package and name=version for an architecture-all package.

With --check-closure, after the same hash and identity checks, each locked archive's own `dpkg-deb -f ARCHIVE` control
record is read. Depends and Pre-Depends must then be satisfied entirely within the lock, starting at the direct pins.
The arm64 dependency forms are parsed with python3-apt's apt_pkg, multi-arch qualifiers are kept, Debian versions are
compared with apt_pkg.check_dep, alternatives and every satisfying concrete package or Provides entry are traversed,
unversioned Provides do not satisfy versioned dependencies, and a :any dependency accepts only a package declaring
Multi-Arch: allowed. Every pin must be reachable through those satisfying choices. This still is not a dependency
solver and proves neither installability nor the absence of file, maintainer-script or Conflicts/Breaks problems; it
reads only the supplied pins and archives, never the host dpkg or apt package state, and modifies no installation.
python3-apt is imported only in this mode; if it is unavailable to /usr/bin/python3 the check fails closed. Without
--check-closure no dependency closure is proved.

Exit: 0 written; 1 a trusted digest, direct pin, archive set, archive digest or identity does not match, an archive
is missing, dpkg-deb fails, or closure checking rejects the pin set; 2 wrong usage, invalid input, a missing input
file, or unavailable python3-apt in closure mode.
"""
import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import sys

NAME_RE = re.compile(r'[a-z0-9][a-z0-9+.-]+')
ARCH_RE = re.compile(r'[a-z][a-z0-9-]*')
VERSION_RE = re.compile(r'[0-9][A-Za-z0-9.+:~-]*')
SHA256_RE = re.compile(r'[0-9a-f]{64}')
PIN_ARCHES = ('arm64', 'all')
TARGET_ARCH = 'arm64'
MULTI_ARCHES = ('no', 'same', 'foreign', 'allowed')
RELATION_OPERATORS = ('<', '<=', '=', '>=', '>')
RELATION_FIELDS = ('Pre-Depends', 'Depends')


class InputError(Exception):
    pass


class VerificationError(Exception):
    pass


def read_bytes(path, label):
    try:
        return path.read_bytes()
    except OSError as error:
        raise InputError(f'{label} {path}: {error.strerror or error}') from error


def text_rows(data, path, label):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise InputError(f'{label} {path}: not UTF-8 text') from error
    if not text:
        raise InputError(f'{label} {path}: no package rows')
    if '\r' in text:
        raise InputError(f'{label} {path}: carriage return in a row')
    if not text.endswith('\n'):
        raise InputError(f'{label} {path}: last row has no final newline')
    return text[:-1].split('\n')


def row_fields(rows, path, label, count):
    for number, line in enumerate(rows, 1):
        if not line:
            raise InputError(f'{label} {path}:{number}: empty row')
        fields = line.split('\t')
        if len(fields) != count:
            raise InputError(f'{label} {path}:{number}: expected {count} fields')
        yield number, fields


def valid_name_version(path, label, number, name, version):
    if not NAME_RE.fullmatch(name):
        raise InputError(f'{label} {path}:{number}: invalid package name {name!r}')
    if not VERSION_RE.fullmatch(version):
        raise InputError(f'{label} {path}:{number}: invalid version {version!r}')


def sorted_unique_rows(path, label, rows):
    result = []
    seen = {}
    previous = None
    for number, fields in rows:
        name = fields[0]
        if name in seen:
            raise InputError(f'{label} {path}:{number}: duplicate package {name} (first on line {seen[name]})')
        if previous is not None and name < previous:
            raise InputError(f'{label} {path}:{number}: rows are not sorted by package name')
        seen[name] = number
        previous = name
        result.append((number, *fields))
    return result


def read_direct(path):
    rows = []
    for number, fields in row_fields(text_rows(read_bytes(path, 'direct'), path, 'direct'), path, 'direct', 3):
        name, arch, version = fields
        valid_name_version(path, 'direct', number, name, version)
        if not ARCH_RE.fullmatch(arch):
            raise InputError(f'direct {path}:{number}: invalid architecture {arch!r}')
        rows.append((number, fields))
    return [(name, arch, version) for number, name, arch, version in sorted_unique_rows(path, 'direct', rows)]


def read_lock(data, path):
    rows = []
    for number, fields in row_fields(text_rows(data, path, 'lock'), path, 'lock', 4):
        name, arch, version, digest = fields
        valid_name_version(path, 'lock', number, name, version)
        if arch not in PIN_ARCHES:
            raise InputError(f'lock {path}:{number}: architecture {arch!r} is not arm64 or all')
        if not SHA256_RE.fullmatch(digest):
            raise InputError(f'lock {path}:{number}: invalid archive SHA-256 {digest!r}')
        rows.append((number, fields))
    return [(name, arch, version, digest) for number, name, arch, version, digest in sorted_unique_rows(
        path, 'lock', rows)]


def direct_problems(direct, lock_rows):
    by_name = {name: (arch, version) for name, arch, version, digest in lock_rows}
    problems = []
    for name, arch, version in direct:
        pinned = by_name.get(name)
        if pinned is None:
            problems.append(f'{name} {arch} {version} has no pin')
        elif pinned != (arch, version):
            pinned_arch, pinned_version = pinned
            problems.append(
                f'{name} is pinned as {pinned_arch} {pinned_version}, not direct {arch} {version}')
    return problems


def archive_entries(path):
    if not path.is_dir():
        raise InputError(f'archives {path}: not a directory')
    try:
        entries = sorted(path.iterdir(), key=lambda entry: entry.name)
    except OSError as error:
        raise InputError(f'archives {path}: {error.strerror or error}') from error
    archives = {}
    for entry in entries:
        if not entry.name.endswith('.deb'):
            continue
        digest = entry.name[:-4]
        if not SHA256_RE.fullmatch(digest):
            raise InputError(f'archives {path}: archive name {entry.name!r} is not <lowercase-sha256>.deb')
        archives[digest] = entry
    return archives


def archive_set_problems(lock_rows, archives):
    expected = {digest for name, arch, version, digest in lock_rows}
    present = set(archives)
    problems = []
    missing = sorted(expected - present)
    extra = sorted(present - expected)
    if missing:
        problems.append('missing archive' + ('s' if len(missing) > 1 else '') + ': ' +
                        ', '.join(f'{digest}.deb' for digest in missing))
    if extra:
        problems.append('extra archive' + ('s' if len(extra) > 1 else '') + ': ' +
                        ', '.join(f'{digest}.deb' for digest in extra))
    return problems


def file_sha256(path):
    digest = hashlib.sha256()
    try:
        with path.open('rb') as archive:
            while True:
                block = archive.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
    except OSError as error:
        raise VerificationError(f'archive {path}: cannot be read: {error.strerror or error}') from error
    return digest.hexdigest()


def query_identity(path):
    try:
        result = subprocess.run(
            ['dpkg-deb', '-f', str(path), 'Package', 'Architecture', 'Version'], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as error:
        raise VerificationError(f'archive {path}: could not run dpkg-deb: {error.strerror or error}') from error
    if result.returncode:
        raise VerificationError(f'archive {path}: dpkg-deb failed (status {result.returncode})')
    try:
        text = result.stdout.decode('utf-8')
    except UnicodeDecodeError as error:
        raise VerificationError(f'archive {path}: dpkg-deb output is not UTF-8 text') from error
    if '\r' in text or not text.endswith('\n'):
        raise VerificationError(f'archive {path}: dpkg-deb output is not Package, Architecture and Version fields')
    lines = text[:-1].split('\n')
    prefixes = ('Package: ', 'Architecture: ', 'Version: ')
    if len(lines) != 3:
        raise VerificationError(f'archive {path}: dpkg-deb output is not Package, Architecture and Version fields')
    fields = []
    for line, prefix in zip(lines, prefixes):
        if not line.startswith(prefix) or len(line) == len(prefix):
            raise VerificationError(
                f'archive {path}: dpkg-deb output is not Package, Architecture and Version fields')
        fields.append(line[len(prefix):])
    return tuple(fields)


def verify_archives(lock_rows, archives):
    for name, arch, version, digest in lock_rows:
        path = archives[digest]
        actual = file_sha256(path)
        if actual != digest:
            raise VerificationError(
                f'archive {path}: SHA-256 mismatch for {name}: pinned {digest}, actual {actual}')
        found_name, found_arch, found_version = query_identity(path)
        if (found_name, found_arch, found_version) != (name, arch, version):
            raise VerificationError(
                f'archive {path}: identity mismatch for {name}: pin is {name} {arch} {version}, '
                f'archive is {found_name} {found_arch} {found_version}')


def one_line(error):
    return ' '.join(str(error).split())


def load_apt_pkg():
    try:
        import apt_pkg
    except Exception as error:
        raise InputError(
            '--check-closure requires python3-apt (apt_pkg) importable by /usr/bin/python3') from error
    try:
        apt_pkg.init_system()
    except Exception as error:
        raise InputError(f'--check-closure could not initialize python3-apt: {one_line(error)}') from error
    return apt_pkg


def query_control(path):
    try:
        result = subprocess.run(
            ['dpkg-deb', '-f', str(path)], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as error:
        raise VerificationError(f'archive {path}: could not run dpkg-deb: {error.strerror or error}') from error
    if result.returncode:
        raise VerificationError(f'archive {path}: dpkg-deb control query failed (status {result.returncode})')
    try:
        text = result.stdout.decode('utf-8')
    except UnicodeDecodeError as error:
        raise VerificationError(f'archive {path}: dpkg-deb control output is not UTF-8 text') from error
    if '\r' in text or not text.endswith('\n'):
        raise VerificationError(f'archive {path}: dpkg-deb output is not a control record')
    return text


def relationship_error(path, package, field, detail):
    raise VerificationError(f'archive {path}: {package} {field} is malformed: {detail}')


def split_dependency_name(raw_name, path, package, field):
    if ':' in raw_name:
        base, qualifier = raw_name.rsplit(':', 1)
        if qualifier not in ('any', 'native') and not ARCH_RE.fullmatch(qualifier):
            relationship_error(path, package, field, f'invalid architecture qualifier in {raw_name!r}')
    else:
        base, qualifier = raw_name, None
    if not NAME_RE.fullmatch(base):
        relationship_error(path, package, field, f'invalid package name in {raw_name!r}')
    return base, qualifier


def parse_relationships(apt_pkg, value, path, package, field):
    try:
        parsed_groups = apt_pkg.parse_depends(value, False, TARGET_ARCH)
    except (TypeError, ValueError) as error:
        relationship_error(path, package, field, f'not parseable for {TARGET_ARCH}: {one_line(error)}')
    groups = []
    for parsed_group in parsed_groups:
        if not parsed_group:
            relationship_error(path, package, field, 'empty dependency alternative group')
        group = []
        for raw_name, version, operator in parsed_group:
            base, qualifier = split_dependency_name(raw_name, path, package, field)
            if bool(version) != bool(operator):
                relationship_error(path, package, field, f'incomplete version relation in {raw_name!r}')
            if operator:
                if operator not in RELATION_OPERATORS:
                    relationship_error(path, package, field, f'invalid version relation in {raw_name!r}')
                if not VERSION_RE.fullmatch(version):
                    relationship_error(path, package, field, f'invalid dependency version in {raw_name!r}')
            group.append((raw_name, base, qualifier, version, operator))
        groups.append(group)
    return groups


def parse_provides(apt_pkg, value, path, package):
    if value is None or value == '':
        return []
    groups = parse_relationships(apt_pkg, value, path, package, 'Provides')
    result = []
    for group in groups:
        if len(group) != 1:
            relationship_error(path, package, 'Provides', 'alternatives are not valid')
        raw_name, base, qualifier, version, operator = group[0]
        if qualifier is not None:
            relationship_error(path, package, 'Provides', f'architecture-qualified name {raw_name!r}')
        if operator and operator != '=':
            relationship_error(path, package, 'Provides', f'non-equality version relation in {raw_name!r}')
        result.append((base, version if operator else None))
    return result


def closure_records(apt_pkg, lock_rows, archives):
    records = {}
    providers = {}
    for name, arch, version, digest in lock_rows:
        path = archives[digest]
        control = query_control(path)
        try:
            section = apt_pkg.TagSection(control)
        except (TypeError, ValueError) as error:
            raise VerificationError(f'archive {path}: control record cannot be parsed: {one_line(error)}') from error
        identity = (section.get('Package'), section.get('Architecture'), section.get('Version'))
        if identity != (name, arch, version):
            found_name, found_arch, found_version = identity
            raise VerificationError(
                f'archive {path}: control identity mismatch for {name}: pin is {name} {arch} {version}, '
                f'control is {found_name} {found_arch} {found_version}')
        multi_arch = section.get('Multi-Arch') or 'no'
        if multi_arch not in MULTI_ARCHES:
            raise VerificationError(f'archive {path}: {name} has invalid Multi-Arch field {multi_arch!r}')
        relationships = []
        for field in RELATION_FIELDS:
            value = section.get(field)
            groups = [] if value is None or value == '' else parse_relationships(
                apt_pkg, value, path, name, field)
            relationships.append((field, groups))
        record = {
            'name': name,
            'arch': arch,
            'version': version,
            'path': path,
            'multi_arch': multi_arch,
            'relationships': relationships,
            'provides': parse_provides(apt_pkg, section.get('Provides'), path, name),
        }
        records[name] = record
    for record in records.values():
        for virtual, provided_version in record['provides']:
            providers.setdefault(virtual, []).append((record, provided_version))
    for virtual in providers:
        providers[virtual].sort(key=lambda item: item[0]['name'])
    return records, providers


def version_matches(apt_pkg, candidate, operator, required):
    if not operator:
        return True
    try:
        return apt_pkg.check_dep(candidate, operator, required)
    except (TypeError, ValueError) as error:
        raise VerificationError(
            f'closure: cannot compare Debian version {candidate!r} with {operator} {required!r}: '
            f'{one_line(error)}') from error


def architecture_matches(record, qualifier):
    if qualifier is None:
        return True
    if qualifier == 'any':
        return record['multi_arch'] == 'allowed'
    candidate_arch = TARGET_ARCH if record['arch'] == 'all' else record['arch']
    wanted_arch = TARGET_ARCH if qualifier == 'native' else qualifier
    return candidate_arch == wanted_arch


def atom_satisfiers(apt_pkg, atom, records, providers):
    raw_name, base, qualifier, version, operator = atom
    found = {}
    concrete = records.get(base)
    if (concrete is not None and architecture_matches(concrete, qualifier) and
            version_matches(apt_pkg, concrete['version'], operator, version)):
        found[base] = concrete
    for provider, provided_version in providers.get(base, []):
        if not architecture_matches(provider, qualifier):
            continue
        if operator and provided_version is None:
            continue
        if operator and not version_matches(apt_pkg, provided_version, operator, version):
            continue
        found[provider['name']] = provider
    return [found[name] for name in sorted(found)]


def atom_text(atom):
    raw_name, base, qualifier, version, operator = atom
    if not operator:
        return raw_name
    return f'{raw_name} ({operator} {version})'


def check_dependency_closure(apt_pkg, direct, lock_rows, archives):
    records, providers = closure_records(apt_pkg, lock_rows, archives)
    pending = []
    for name, arch, version in direct:
        if name not in pending:
            pending.append(name)
    visited = set()
    position = 0
    while position < len(pending):
        name = pending[position]
        position += 1
        if name in visited:
            continue
        visited.add(name)
        record = records[name]
        for field, groups in record['relationships']:
            for group in groups:
                satisfying = {}
                for atom in group:
                    for candidate in atom_satisfiers(apt_pkg, atom, records, providers):
                        satisfying[candidate['name']] = candidate
                if not satisfying:
                    choices = ' | '.join(atom_text(atom) for atom in group)
                    raise VerificationError(
                        f'closure: {name} {field} dependency {choices!r} has no satisfying pin')
                for candidate_name in sorted(satisfying):
                    if candidate_name not in visited and candidate_name not in pending:
                        pending.append(candidate_name)
    unreachable = sorted(set(records) - visited)
    if unreachable:
        raise VerificationError(
            'closure: unreachable extra pin' + ('s' if len(unreachable) > 1 else '') + ': ' +
            ', '.join(unreachable))


def exact_requests(lock_rows):
    return ''.join(
        f'{name}:arm64={version}\n' if arch == 'arm64' else f'{name}={version}\n'
        for name, arch, version, digest in lock_rows)


def fail(message, status):
    print(f'host-package-pins: {message}', file=sys.stderr)
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='check exact offline .deb pins and print exact package requests', allow_abbrev=False)
    parser.add_argument('--direct', required=True, type=Path, metavar='FILE', help='canonical direct-package TSV')
    parser.add_argument('--lock', required=True, type=Path, metavar='FILE', help='strict package pin TSV')
    parser.add_argument('--sha256', required=True, metavar='DIGEST', help='trusted SHA-256 of the lock bytes')
    parser.add_argument('--archives', required=True, type=Path, metavar='DIRECTORY', help='directory of <digest>.deb files')
    parser.add_argument('--check-closure', action='store_true',
                        help='also require Depends/Pre-Depends closure rooted at the direct pins')
    args = parser.parse_args(argv)

    try:
        if not SHA256_RE.fullmatch(args.sha256):
            raise InputError(f'--sha256 {args.sha256!r} is not a lowercase 64-digit hexadecimal digest')
        direct = read_direct(args.direct)
        lock_data = read_bytes(args.lock, 'lock')
        actual_lock_digest = hashlib.sha256(lock_data).hexdigest()
        if actual_lock_digest != args.sha256:
            raise VerificationError(
                f'lock {args.lock}: SHA-256 mismatch: trusted {args.sha256}, actual {actual_lock_digest}')
        lock_rows = read_lock(lock_data, args.lock)
        archives = archive_entries(args.archives)

        problems = direct_problems(direct, lock_rows)
        if problems:
            raise VerificationError('direct inputs are not pinned exactly: ' + '; '.join(problems))
        problems = archive_set_problems(lock_rows, archives)
        if problems:
            raise VerificationError('archive directory does not match the lock: ' + '; '.join(problems))
        verify_archives(lock_rows, archives)
        if args.check_closure:
            check_dependency_closure(load_apt_pkg(), direct, lock_rows, archives)
    except InputError as error:
        return fail(error, 2)
    except VerificationError as error:
        return fail(error, 1)

    sys.stdout.write(exact_requests(lock_rows))
    return 0


if __name__ == '__main__':
    sys.exit(main())
