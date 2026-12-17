#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
"""Adapt AMFI in a built kernel collection (in place) to a system disk older than the collection's macOS, as asked.

Each of the two changes is made only when its flag asks for it; with neither the collection is left as it is, which is
right when the disk and the collection come from the same macOS build: AMFI keeps its checks as Apple shipped them.

The hosted kernel links Apple's kexts from one macOS build (the collection) while the system disk can be another: AMFI
from macOS 27.2 expects platform binaries to carry platform version 27 in their code directory, and the binaries of a
macOS 27.0.1 disk carry 26. AMFI then judges e.g. system_installd invalid ("platformVersion 26 is lower than expected
version 27"): the process runs without CS_VALID and services that check its signature refuse it.

--platform N: AMFI keeps the expected version in a 32-bit global, read by a small accessor that the check calls right
before it logs that message. This finds the message, the accessor called just before its use, the global the accessor
loads, and writes N there. It changes nothing when the value is already N.

--allow-version-restriction turns off AMFI's version restriction, which the same mismatch trips: 27.2's AMFI refuses to
run some Apple programs unless they carry a com.apple.private.amfi.version-restriction entitlement of at least a given
version (a table of signing identifiers and versions, e.g. com.apple.SecurityAgent). Programs of an older macOS do not
carry it, and AMFI kills them at exec ("com.apple.SecurityAgent disallowed without correct ... entitlement version");
SecurityAgent runs loginwindow's login mechanisms, so no graphical session starts. The check function starts with a fast
path that allows every process without one flag (`bti c; tbnz w1, #N, slow; mov w0, #1; ret`); the tbnz becomes a nop,
so the check always allows.

--status changes nothing (the collection is only read): it finds the same two places and prints which state they are
in; the rest of AMFI is not checked:
`kc-amfi-platform: status: platform=N version_restriction=enforced|always-allows|not-found word=0xXXXXXXXX|-`.
`enforced` means a tbnz w1 or x1 at the fast path that branches past its `ret` (3 or more instructions ahead, where the
slow path starts); one that lands on `mov w0, #1` allows like the nop (`always-allows`), and one that lands on `ret`
(skipping `mov w0, #1`, so the check returns whatever w0 held), branches to itself or backward is not the check this
tool knows (`not-found`). Its bit and exact target are not
compared with Apple's, so the line carries the word found there (`-` when the check is not found) for a host to compare
with a known-good collection (macOS 27.2: 0x37d00061, tbnz w1, #26, .+12). With
--require-unpatched N it exits 1, naming the part that differs on stderr, unless the global holds N and the check is
enforced. The bytes cannot say which value Apple shipped: N comes from the collection's macOS build (27 for macOS 27.x).

    kc-amfi-platform.py KC [--platform N] [--allow-version-restriction]
    kc-amfi-platform.py KC --status [--require-unpatched N]
"""
import argparse
import re
import struct
import sys

MESSAGE = b'%s: platformVersion %u is lower than expected version %u.'
VR_MESSAGE = b'%s: %s disallowed without correct com.apple.private.amfi.version-restriction entitlement version'
NOP = 0xd503201f


def segments(d):
    out = []
    ncmds = struct.unpack_from('<I', d, 16)[0]
    off = 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from('<II', d, off)
        if cmd == 0x19:  # LC_SEGMENT_64
            name = d[off + 8:off + 24].rstrip(b'\0').decode()
            vmaddr, _vmsize, fileoff, filesize = struct.unpack_from('<QQQQ', d, off + 24)
            out.append((name, vmaddr, fileoff, filesize))
        off += size
    return out


def va_to_file(segs, va):
    for _n, v, fo, fs in segs:
        if v <= va < v + fs:
            return fo + va - v
    return None


def file_to_va(segs, fo):
    for _n, v, f0, fs in segs:
        if f0 <= fo < f0 + fs:
            return v + fo - f0
    return None


def word(d, fo):
    return struct.unpack_from('<I', d, fo)[0]


def adrp_page(w, pc):
    imm = ((w >> 29) & 3) | (((w >> 5) & 0x7ffff) << 2)
    if imm & (1 << 20):
        imm -= 1 << 21
    return (pc & ~0xfff) + (imm << 12)


def string_xrefs(d, segs, target):
    """adrp xN + add xN, xN, #lo pairs in executable segments that form target."""
    for name, v, f0, fs in segs:
        if 'TEXT_EXEC' not in name:
            continue
        for fo in range(f0, f0 + fs - 8, 4):
            w = word(d, fo)
            if (w & 0x9f000000) != 0x90000000:
                continue
            pc = v + fo - f0
            page = adrp_page(w, pc)
            if page != target & ~0xfff:
                continue
            rd = w & 31
            w2 = word(d, fo + 4)
            if (w2 & 0xffc00000) == 0x91000000 and (w2 >> 5) & 31 == rd and page + ((w2 >> 10) & 0xfff) == target:
                yield pc, fo


def accessor_global(d, segs, fva):
    """The global a `bti c; adrp x8, P; ldr w0, [x8, #off]; ret` accessor at fva loads, or None."""
    fo = va_to_file(segs, fva)
    if fo is None:
        return None
    w0, w1, w2, w3 = (word(d, fo + 4 * i) for i in range(4))
    if w0 != 0xd503245f or w3 != 0xd65f03c0:  # bti c ... ret
        return None
    if (w1 & 0x9f00001f) != 0x90000008:  # adrp x8
        return None
    if (w2 & 0xffc003ff) != 0xb9400100:  # ldr w0, [x8, #imm]
        return None
    return adrp_page(w1, fva + 4) + ((w2 >> 10) & 0xfff) * 4


def version_restriction_check(d, segs):
    """File offset of the version-restriction check's fast-path tbnz (or of the nop already there), or None."""
    at = d.find(VR_MESSAGE + b'\0')
    if at < 0:
        return None
    found = set()
    for pc, fo in string_xrefs(d, segs, file_to_va(segs, at)):
        for back in range(1, 8):  # bl check; tbnz w0, #0, allowed; ... adrp x3, message
            w = word(d, fo - 4 * back)
            if (w & 0xfc000000) != 0x94000000:
                continue
            imm = w & 0x3ffffff
            if imm & 0x2000000:
                imm -= 1 << 26
            ffo = va_to_file(segs, pc - 4 * back + imm * 4)
            if ffo is None or word(d, ffo) != 0xd503245f:  # bti c
                continue
            t, m, r = word(d, ffo + 4), word(d, ffo + 8), word(d, ffo + 12)
            if m == 0x52800020 and r == 0xd65f03c0 and ((t & 0x7f00001f) == 0x37000001 or t == NOP):  # tbnz w1 or x1 / nop; mov w0, #1; ret
                found.add(ffo + 4)
    return found.pop() if len(found) == 1 else None


def platform_global(d, segs):
    """Address, file offset and value of AMFI's expected platform version global."""
    at = d.find(MESSAGE + b'\0')
    if at < 0:
        sys.exit('kc-amfi-platform: AMFI platform version message not found')
    globals_found = set()
    for pc, fo in string_xrefs(d, segs, file_to_va(segs, at)):
        for back in range(1, 12):  # the accessor is called a few instructions before the message is loaded
            w = word(d, fo - 4 * back)
            if (w & 0xfc000000) != 0x94000000:  # bl
                continue
            imm = w & 0x3ffffff
            if imm & 0x2000000:
                imm -= 1 << 26
            g = accessor_global(d, segs, pc - 4 * back + imm * 4)
            if g is not None:
                globals_found.add(g)
    if len(globals_found) != 1:
        sys.exit('kc-amfi-platform: expected one AMFI platform version global, found %d' % len(globals_found))
    g = globals_found.pop()
    gfo = va_to_file(segs, g)
    old = struct.unpack_from('<I', d, gfo)[0]
    if not 10 <= old <= 60:
        sys.exit('kc-amfi-platform: implausible expected platform version %d at %#x' % (old, g))
    return g, gfo, old


def platform(d, segs, version):
    """Writes version into AMFI's expected platform version global; True when that changed d."""
    g, gfo, old = platform_global(d, segs)
    if old != version:
        struct.pack_into('<I', d, gfo, version)
    print('kc-amfi-platform: AMFI expected platform version at %#x: %d -> %d' % (g, old, version))
    return old != version


def allow_version_restriction(d, segs):
    """Turns the version-restriction check's fast-path tbnz into a nop; True when that changed d."""
    vr = version_restriction_check(d, segs)
    if vr is None:
        print('kc-amfi-platform: AMFI version-restriction check not found: left as it is')
        return False
    changed = word(d, vr) != NOP
    if changed:
        struct.pack_into('<I', d, vr, NOP)
    print('kc-amfi-platform: AMFI version-restriction check at %#x: always allows' % file_to_va(segs, vr))
    return changed


def status(d, segs):
    """Prints and returns AMFI's expected platform version and the state of the version-restriction check."""
    value = platform_global(d, segs)[2]
    vr = version_restriction_check(d, segs)
    w = None if vr is None else word(d, vr)
    if w is None or w == NOP:
        restriction = 'not-found' if w is None else 'always-allows'
    else:  # the finder saw a tbnz w1 or x1; its signed imm14 counts instructions from the tbnz
        imm14 = (w >> 5) & 0x3fff
        if imm14 & 0x2000:
            imm14 -= 1 << 14
        restriction = ('enforced' if imm14 >= 3 else  # past `mov w0, #1; ret`: the slow path
                       'always-allows' if imm14 == 1 else 'not-found')  # 1: onto mov w0, #1; 2 (ret), 0, back: unknown
    print('kc-amfi-platform: status: platform=%d version_restriction=%s word=%s'
          % (value, restriction, '-' if w is None else '0x%08x' % w))
    return value, restriction


def one_to_99(option, value):
    if not re.fullmatch('[1-9][0-9]?', value):
        print("kc-amfi-platform: %s is an integer from 1 to 99, not '%s'" % (option, value), file=sys.stderr)
        sys.exit(2)
    return int(value)


def main():
    ap = argparse.ArgumentParser(prog='kc-amfi-platform.py', allow_abbrev=False)  # only the exact switches weaken AMFI
    ap.add_argument('kc')
    ap.add_argument('--platform', metavar='N', help="write N (1 to 99) as AMFI's expected platform version")
    ap.add_argument('--allow-version-restriction', action='store_true',
                    help="make AMFI's version-restriction check always allow")
    ap.add_argument('--status', action='store_true',
                    help='print the state of the two places this tool writes, changing nothing; the rest of AMFI is '
                         'not checked')
    ap.add_argument('--require-unpatched', metavar='N',
                    help="with --status: exit 1 unless the global holds N (1 to 99) and the version-restriction check "
                         "is enforced; N comes from the collection's macOS build (27 for macOS 27.x), as the bytes "
                         "cannot say which value Apple shipped")
    a = ap.parse_args()
    if a.status and (a.platform is not None or a.allow_version_restriction):
        print('kc-amfi-platform: --status changes nothing; it does not go with --platform or '
              '--allow-version-restriction', file=sys.stderr)
        sys.exit(2)
    if a.require_unpatched is not None and not a.status:
        print('kc-amfi-platform: --require-unpatched goes only with --status', file=sys.stderr)
        sys.exit(2)
    if a.platform is not None:  # 0 would make AMFI accept any platform version
        a.platform = one_to_99('--platform', a.platform)
    if a.status:
        expected = None if a.require_unpatched is None else one_to_99('--require-unpatched', a.require_unpatched)
        with open(a.kc, 'rb') as f:
            d = f.read()
        value, restriction = status(d, segments(d))
        if expected is None:
            return
        differs = []
        if value != expected:
            differs.append('platform=%d, not %d' % (value, expected))
        if restriction != 'enforced':
            differs.append('version_restriction=%s, not enforced' % restriction)
        if differs:
            print('kc-amfi-platform: differs from the unpatched state for platform %d: %s'
                  % (expected, '; '.join(differs)), file=sys.stderr)
            sys.exit(1)
        return
    if a.platform is None and not a.allow_version_restriction:
        print('kc-amfi-platform: nothing asked: %s left as it is' % a.kc)
        return
    d = bytearray(open(a.kc, 'rb').read())
    segs = segments(d)
    changed = False
    if a.platform is not None:
        changed = platform(d, segs, a.platform)
    if a.allow_version_restriction:
        changed = allow_version_restriction(d, segs) or changed
    if changed:
        open(a.kc, 'wb').write(d)


if __name__ == '__main__':
    main()
