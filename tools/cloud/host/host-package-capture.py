#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Write the host's cleanly installed dpkg packages as a three-field inventory for host-package-manifest.py.

The only system query is one read-only `dpkg-query -W` of the Package, Architecture, Version and db:Status-Abbrev
fields. Every row must be UTF-8, LF-terminated and exactly four tab-separated fields, and every status must be a valid
three-character dpkg status abbreviation. Validation happens before filtering, so a malformed row is fatal even when its
state would have been dropped. Only rows whose exact clean installed status is "ii " (with the trailing no-error
space) are emitted; removed/config-only, unknown, held, partially installed and reinst-required rows are dropped. Package,
architecture and version use the same strict forms as host-package-manifest.py. A package in several architectures stays
one row per architecture; the same package and architecture twice is malformed. Everything is checked before anything is
written, so malformed output, a duplicate or a failed query never leaves a partial stdout inventory. Output is sorted by
package, architecture and version, one tab-separated row per line, with no header. It runs no installer or privileged
command and changes no system state.
Exit: 0 written; 1 dpkg-query could not be run or failed; 2 wrong usage or malformed dpkg-query output.
"""
import argparse
import re
import subprocess
import sys

NAME_RE = re.compile(r'[a-z0-9][a-z0-9+.-]+')
ARCH_RE = re.compile(r'[a-z][a-z0-9-]*')
VERSION_RE = re.compile(r'[0-9][A-Za-z0-9.+:~-]*')
STATUS_RE = re.compile(r'[uirhp][ncHUFWti][ R]')
FORMAT = '${Package}\\t${Architecture}\\t${Version}\\t${db:Status-Abbrev}\\n'


class InputError(Exception):
    pass


class QueryError(Exception):
    pass


def query_dpkg():
    try:
        result = subprocess.run(
            ['dpkg-query', '-W', '-f=' + FORMAT], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as error:
        raise QueryError(f'could not run dpkg-query: {error.strerror or error}') from error
    if result.returncode:
        raise QueryError(f'dpkg-query failed (status {result.returncode})')
    return result.stdout


def valid_row(number, name, arch, version):
    if not NAME_RE.fullmatch(name):
        raise InputError(f'dpkg-query output line {number}: invalid package name {name!r}')
    if not ARCH_RE.fullmatch(arch):
        raise InputError(f'dpkg-query output line {number}: invalid architecture {arch!r}')
    if not VERSION_RE.fullmatch(version):
        raise InputError(f'dpkg-query output line {number}: invalid version {version!r}')


def installed_rows(data):
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as error:
        raise InputError('dpkg-query output: not UTF-8 text') from error
    if not text:
        raise InputError('dpkg-query output: no package rows')
    if '\r' in text:
        raise InputError('dpkg-query output: carriage return in a row')
    if not text.endswith('\n'):
        raise InputError('dpkg-query output: last row has no final newline')

    seen = {}
    installed = {}
    for number, line in enumerate(text[:-1].split('\n'), 1):
        if not line:
            raise InputError(f'dpkg-query output line {number}: empty row')
        fields = line.split('\t')
        if len(fields) != 4:
            raise InputError(f'dpkg-query output line {number}: expected four fields')
        name, arch, version, status = fields
        if not STATUS_RE.fullmatch(status):
            raise InputError(f'dpkg-query output line {number}: invalid status {status!r}')
        valid_row(number, name, arch, version)
        key = (name, arch)
        if key in seen:
            raise InputError(
                f'dpkg-query output line {number}: duplicate {name} {arch} (first on line {seen[key]})')
        seen[key] = number
        if status == 'ii ':
            installed[key] = version
    if not installed:
        raise InputError('dpkg-query output: no installed package rows')
    return sorted((name, arch, version) for (name, arch), version in installed.items())


def fail(message, status):
    print(f'host-package-capture: {message}', file=sys.stderr)
    return status


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='write the host\'s cleanly installed dpkg packages as a three-field inventory', allow_abbrev=False)
    parser.parse_args(argv)
    try:
        rows = installed_rows(query_dpkg())
    except QueryError as error:
        return fail(error, 1)
    except InputError as error:
        return fail(error, 2)
    sys.stdout.write(''.join(f'{name}\t{arch}\t{version}\n' for name, arch, version in rows))
    return 0


if __name__ == '__main__':
    sys.exit(main())
