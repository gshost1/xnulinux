#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""List a raw static trust cache module (what extract-trustcache.py writes), add cdhashes to a copy of it, and compute
the cdhashes of signed files.

    trustcache-edit.py list [--count] FILE
    trustcache-edit.py has FILE CDHASH...
    trustcache-edit.py add [--manifest JSON] IN OUT HASHES
    trustcache-edit.py cdhash [--all] FILE...

The module (little-endian): u32 version (1 or 2), 16 bytes uuid, u32 count, then count entries sorted by cdhash: the
20-byte cdhash, u8 hash_type, u8 flags (22 bytes), and for version 2 also u8 constraint_category, u8 reserved (24 bytes).
AMFI treats a cdhash in a loaded trust cache as platform code, so one module = Apple's entries + our own short, listed
set lets the hosted macOS run them with AMFI enforcing and no kernel change.

add: HASHES (or - for stdin) has one entry per line, a 40-hex cdhash, an optional `hashType=<n>` (n 1 to 4, the
CodeDirectory hash type cdhash chose; absent means 2, CS_HASHTYPE_SHA256) and a label (the file it came from);
# comments and empty lines are allowed; a label holding a control or line-break character, or starting with
`hashType=` in any other form, is refused. The new entries get that hash_type, flags 0, constraint_category 0; their
`added` line shows a hash_type other than 2. OUT keeps IN's version and gets a new random uuid, so a changed list never
carries Apple's module id. --manifest also writes the added entries (cdhash, hash_type, label) as JSON for an image
manifest; it may not be IN or OUT. OUT and the manifest get mode 0644. IN and OUT are Apple data: they stay local,
never in the repository.

cdhash: prints `<cdhash> <FILE>` (what add reads; `<cdhash> hashType=<n> <FILE>` when the directory is not hashType 2
or FILE starts with `hashType=`, so a file name never reads as the type word)
for a thin 64-bit Mach-O, each slice of a fat one (`FILE (arm64e)`, or `FILE (<cputype>/<cpusubtype>)` for an
architecture without a name here) and a dyld shared cache (or one of its subcache files). The cdhash is the hash of
the whole CodeDirectory blob with its own hashType, truncated to 20 bytes; of several directories it takes the one XNU
validates (SHA-384, SHA-256, SHA-256 truncated, SHA-1), --all prints each with ` hashType=<n>`. Only the header, the
load commands and the signature are read. A file or slice without a usable signature gets `<label>: <reason>` on stderr
and exit 1; the rest still print.
A path holding a control or line-break character is not hashed (exit 1), so a file name cannot add a line to add's
input. A closed stdout (`list FILE | head`) ends any subcommand quietly with exit 1; add prints only after OUT and
the manifest are in place, so they are complete even then.
"""
import argparse, hashlib, json, os, re, struct, sys, tempfile, uuid

HEADER = 24
ENTRY = {1: 22, 2: 24}
HEX40 = re.compile(r'[0-9A-Fa-f]{40}')
HASH_TYPE = 'hashType='
# Control characters, all str.splitlines() splits on, and the surrogates a non-UTF-8 byte in a file name arrives as
# (printing one would end cdhash in a traceback and skip the files after it).
BAD_CHAR = re.compile('[\x00-\x1f\x7f\x85\u2028\u2029\ud800-\udfff]')


def refuse(msg):
    print(f'trustcache-edit: {msg}', file=sys.stderr)
    sys.exit(2)


def cdhash(word, where):
    if not HEX40.fullmatch(word):
        refuse(f'{where}: {word!r} is not a 40-hex-digit cdhash')
    return bytes.fromhex(word)


def load(path):
    """(version, uuid, entries): entries are the raw entry bytes, in the file's order."""
    try:
        with open(path, 'rb') as f:
            d = f.read()
    except OSError as e:
        refuse(f'{path}: {e.strerror}')
    if len(d) < HEADER:
        refuse(f'{path}: not a trust cache ({len(d)} bytes, shorter than the {HEADER}-byte header)')
    version, = struct.unpack_from('<I', d, 0)
    count, = struct.unpack_from('<I', d, 20)
    if version not in ENTRY:
        refuse(f'{path}: not a trust cache (version {version})')
    size = ENTRY[version]
    if len(d) != HEADER + count * size:
        refuse(f'{path}: not a trust cache ({len(d)} bytes, {count} v{version} entries need {HEADER + count * size})')
    entries = [d[HEADER + i * size:HEADER + (i + 1) * size] for i in range(count)]
    for a, b in zip(entries, entries[1:]):
        if a[:20] >= b[:20]:
            refuse(f'{path}: not a trust cache (entries not sorted or duplicated at {b[:20].hex()})')
    return version, d[4:20], entries


def cmd_list(a):
    version, uid, entries = load(a.file)
    print(f'trust cache v{version} uuid {uid.hex()} {len(entries)} entries')
    if a.count:
        return 0
    for e in entries:
        line = f'{e[:20].hex()} type={e[20]} flags={e[21]}'
        print(line + (f' cat={e[22]}' if version == 2 else ''))
    return 0


def cmd_has(a):
    hashes = [cdhash(h, 'argument') for h in a.cdhash]
    _, _, entries = load(a.file)
    have = {e[:20] for e in entries}
    for h in hashes:
        print(f'{h.hex()} {"yes" if h in have else "no"}')
    return 0 if all(h in have for h in hashes) else 1


def read_hashes(path):
    """[(cdhash, hash_type, label)], each cdhash once (its first line's type and label)."""
    name = 'stdin' if path == '-' else path
    try:
        if path == '-':
            raw = sys.stdin.buffer.read()
        else:
            with open(path, 'rb') as f:
                raw = f.read()
        text = raw.decode('utf-8')
    except OSError as e:
        refuse(f'{name}: {e.strerror}')
    except UnicodeDecodeError as e:
        refuse(f'{name}: not UTF-8 text (byte {e.start})')
    out, seen = [], set()
    for n, line in enumerate(text.split('\n'), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        word, *label = line.split(None, 1)
        h = cdhash(word, f'{name}:{n}')
        hash_type = 2
        if label and label[0].startswith(HASH_TYPE):
            word, *label = label[0].split(None, 1)
            if word[len(HASH_TYPE):] not in ('1', '2', '3', '4'):
                refuse(f'{name}:{n}: {word!r} is not hashType=1, 2, 3 or 4')
            hash_type = int(word[len(HASH_TYPE):])
        if label and BAD_CHAR.search(label[0]):
            refuse(f'{name}:{n}: the label holds a control or line-break character')
        if h not in seen:
            seen.add(h)
            out.append((h, hash_type, label[0] if label else ''))
    if not out:
        refuse(f'{name}: no cdhashes to add')
    return out


def same_file(a, b):
    """Either may not exist yet; a symlink or a hard link to the other counts."""
    return (os.path.realpath(a) == os.path.realpath(b)
            or (os.path.exists(a) and os.path.exists(b) and os.path.samefile(a, b)))


def write_beside(path, data):
    """A temporary file beside path holding data (mode 0644, synced), for an atomic rename once all is written."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix='.' + os.path.basename(path) + '.')
    with os.fdopen(fd, 'wb') as f:
        os.fchmod(f.fileno(), 0o644)
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    return tmp


def cmd_add(a):
    if same_file(a.inp, a.out):
        refuse(f'OUT {a.out} is IN')
    if a.manifest and same_file(a.manifest, a.inp):
        refuse(f'manifest {a.manifest} is IN')
    if a.manifest and same_file(a.manifest, a.out):
        refuse(f'manifest {a.manifest} is OUT')
    for p in [a.out] + ([a.manifest] if a.manifest else []):
        if not os.path.isdir(os.path.dirname(os.path.abspath(p))):
            refuse(f'{p}: its folder does not exist')
    version, _, entries = load(a.inp)
    new = read_hashes(a.hashes)
    have = {e[:20] for e in entries}
    added, lines = [], []
    for h, t, label in new:
        if h in have:
            lines.append(f'present {h.hex()} {label}'.rstrip())
            continue
        added.append((h, t, label))
        lines.append(f'added {h.hex()}{f" {HASH_TYPE}{t}" if t != 2 else ""} {label}'.rstrip())
    tail = b'\x00' + (b'\x00\x00' if version == 2 else b'')
    merged = sorted(entries + [h + bytes([t]) + tail for h, t, _ in added], key=lambda e: e[:20])
    data = struct.pack('<I16sI', version, uuid.uuid4().bytes, len(merged)) + b''.join(merged)
    temps = []
    try:
        temps.append((write_beside(a.out, data), a.out))
        if a.manifest:
            doc = json.dumps([{'cdhash': h.hex(), 'hash_type': t, 'label': label} for h, t, label in added],
                             indent=2) + '\n'
            temps.append((write_beside(a.manifest, doc.encode()), a.manifest))
        for tmp, dst in temps:
            os.replace(tmp, dst)
    finally:
        for tmp, _ in temps:
            if os.path.exists(tmp):
                os.unlink(tmp)
    for line in lines:
        print(line)
    print(f'{a.inp}: {len(entries)} entries -> {a.out}: {len(merged)} entries ({len(added)} added)')
    return 0


MH_MAGIC_64, FAT_MAGIC, FAT_MAGIC_64 = 0xfeedfacf, 0xcafebabe, 0xcafebabf
LC_CODE_SIGNATURE = 0x1d
CSMAGIC_EMBEDDED_SIGNATURE, CSMAGIC_CODEDIRECTORY = 0xfade0cc0, 0xfade0c02
CD_SLOTS = {0, 0x1000, 0x1001, 0x1002, 0x1003, 0x1004}
CD_HEADER = 38                                    # through hashType, the u8 at offset 37
CD_HASHES = {1: 'sha1', 2: 'sha256', 3: 'sha256', 4: 'sha384'}
CD_PRIORITY = (4, 2, 3, 1)                        # XNU's hashPriorities: the directory a current macOS validates
CPU_SUBTYPE_MASK = 0x00ffffff
ARCH_NAMES = {(0x1000007, 3): 'x86_64', (0x1000007, 8): 'x86_64h', (0x100000c, 0): 'arm64', (0x100000c, 2): 'arm64e',
              (0x200000c, 1): 'arm64_32'}


class Unusable(Exception):
    """A file or fat slice without a usable signature; the message is the reason."""


def read_at(f, end, off, n, what):
    """n bytes at off, refused if they run past end (the end of the file or of the slice)."""
    if off + n > end:
        raise Unusable(f'{what} ({n:#x} bytes at {off:#x}) runs past the end ({end:#x})')
    f.seek(off)
    d = f.read(n)
    if len(d) != n:
        raise Unusable(f'{what}: read {len(d)} of {n:#x} bytes at {off:#x}')
    return d


def macho_signature(f, base, end):
    """The signature bytes of the thin 64-bit Mach-O at base..end."""
    magic, _, _, _, ncmds, sizeofcmds = struct.unpack('<6I', read_at(f, end, base, 24, 'Mach-O header'))
    if magic != MH_MAGIC_64:
        raise Unusable(f'magic {magic:#x} is not a 64-bit Mach-O, a fat file or a dyld shared cache')
    cmds = read_at(f, end, base + 32, sizeofcmds, 'load commands')
    off = 0
    for i in range(ncmds):
        if off + 8 > sizeofcmds:
            raise Unusable(f'load command {i} runs past sizeofcmds ({sizeofcmds})')
        cmd, cmdsize = struct.unpack_from('<II', cmds, off)
        if cmdsize < 8 or off + cmdsize > sizeofcmds or (cmd == LC_CODE_SIGNATURE and cmdsize < 16):
            raise Unusable(f'load command {i} ({cmd:#x}) has a bad cmdsize {cmdsize}')
        if cmd == LC_CODE_SIGNATURE:
            dataoff, datasize = struct.unpack_from('<II', cmds, off + 8)
            return read_at(f, end, base + dataoff, datasize, 'code signature')
        off += cmdsize
    raise Unusable('no LC_CODE_SIGNATURE')


def fat_slice(f, size, off, n):
    if off + n > size:
        raise Unusable(f'slice ({n:#x} bytes at {off:#x}) runs past the end of the file ({size:#x})')
    return macho_signature(f, off, off + n)


def dyld_signature(f, size):
    off, n = struct.unpack('<QQ', read_at(f, size, 0x28, 16, 'dyld cache header'))
    return read_at(f, size, off, n, 'code signature')


def signed_parts(f, size, path):
    """[(label, read)]: each signed part of the file and a function returning its signature bytes."""
    head = read_at(f, size, 0, 8, 'file header')
    if head.startswith(b'dyld_v1'):
        return [(path, lambda: dyld_signature(f, size))]
    magic, nfat = struct.unpack('>II', head)
    if magic not in (FAT_MAGIC, FAT_MAGIC_64):
        return [(path, lambda: macho_signature(f, 0, size))]
    arch = '>IIIII' if magic == FAT_MAGIC else '>IIQQII'
    table = read_at(f, size, 8, nfat * struct.calcsize(arch), 'fat arch table')
    parts = []
    for cputype, subtype, off, n, *_ in struct.iter_unpack(arch, table):
        subtype &= CPU_SUBTYPE_MASK
        name = ARCH_NAMES.get((cputype, subtype), f'{cputype:#x}/{subtype:#x}')
        parts.append((f'{path} ({name})', lambda off=off, n=n: fat_slice(f, size, off, n)))
    return parts


def code_directory(sig, off, where):
    """(hashType, blob) of the CodeDirectory at off in sig."""
    if off + 8 > len(sig):
        raise Unusable(f'{where}: blob at {off:#x} is past the end of the signature ({len(sig):#x})')
    magic, length = struct.unpack_from('>II', sig, off)
    if magic != CSMAGIC_CODEDIRECTORY:
        raise Unusable(f'{where}: magic {magic:#x} is not a CodeDirectory')
    if length < CD_HEADER or off + length > len(sig):
        raise Unusable(f'{where}: CodeDirectory length {length:#x} at {off:#x} does not fit '
                       f'between its {CD_HEADER}-byte header and the end of the signature ({len(sig):#x})')
    hash_type = sig[off + 37]
    if hash_type not in CD_HASHES:
        raise Unusable(f'{where}: CodeDirectory hashType {hash_type} is unknown')
    return hash_type, sig[off:off + length]


def code_directories(sig):
    """[(hashType, blob)] of an embedded signature SuperBlob or a bare CodeDirectory."""
    if len(sig) < 8:
        raise Unusable(f'code signature of {len(sig)} bytes is shorter than a blob header')
    magic, length = struct.unpack_from('>II', sig, 0)
    if magic == CSMAGIC_CODEDIRECTORY:
        return [code_directory(sig, 0, 'CodeDirectory')]
    if magic != CSMAGIC_EMBEDDED_SIGNATURE:
        raise Unusable(f'code signature magic {magic:#x} is neither a SuperBlob nor a CodeDirectory')
    if len(sig) < 12:
        raise Unusable(f'code signature of {len(sig)} bytes is shorter than a SuperBlob header')
    count, = struct.unpack_from('>I', sig, 8)
    if length > len(sig) or length < 12 + count * 8:
        raise Unusable(f'SuperBlob length {length:#x} with {count} index entries does not fit '
                       f'its header, index and the code signature ({len(sig):#x})')
    sig = sig[:length]
    cds = [code_directory(sig, off, f'slot {slot:#x}')
           for slot, off in struct.iter_unpack('>II', sig[12:12 + count * 8]) if slot in CD_SLOTS]
    if not cds:
        raise Unusable('the code signature has no CodeDirectory')
    return cds


def cmd_cdhash(a):
    bad = False

    def unusable(label, e):
        nonlocal bad
        bad = True
        print(f'{label}: {e.strerror or e if isinstance(e, OSError) else e}', file=sys.stderr)

    for path in a.file:
        if BAD_CHAR.search(path):
            unusable(repr(path), 'the path holds a control or line-break character; not hashed')
            continue
        try:
            with open(path, 'rb') as f:
                for label, read in signed_parts(f, os.fstat(f.fileno()).st_size, path):
                    try:
                        cds = code_directories(read())
                    except Unusable as e:
                        unusable(label, e)
                        continue
                    if not a.all:
                        cds = [min(cds, key=lambda cd: CD_PRIORITY.index(cd[0]))]
                    for hash_type, blob in cds:
                        h = hashlib.new(CD_HASHES[hash_type], blob).digest()[:20]
                        if a.all:
                            print(f'{h.hex()} {label} {HASH_TYPE}{hash_type}')
                        else:
                            typed = hash_type != 2 or label.lstrip().startswith(HASH_TYPE)   # (add strips it too)
                            print(f'{h.hex()}{f" {HASH_TYPE}{hash_type}" if typed else ""} {label}')
        except BrokenPipeError:
            raise
        except (OSError, Unusable) as e:
            unusable(path, e)
    return 1 if bad else 0


def main():
    p = argparse.ArgumentParser(description='List a raw static trust cache, add cdhashes to a copy of it, and compute '
                                            'the cdhashes of signed files.',
                                allow_abbrev=False)
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('list', help='print the header and every entry', allow_abbrev=False)
    s.add_argument('--count', action='store_true', help='print only the header line')
    s.add_argument('file')
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser('has', help='say which cdhashes are in the trust cache (exit 1 if one is not)', allow_abbrev=False)
    s.add_argument('file')
    s.add_argument('cdhash', nargs='+')
    s.set_defaults(fn=cmd_has)
    s = sub.add_parser('add', help='write OUT = IN + the cdhashes listed in HASHES (- for stdin)', allow_abbrev=False)
    s.add_argument('--manifest', metavar='JSON', help='also write the added entries here as JSON')
    s.add_argument('inp', metavar='IN')
    s.add_argument('out', metavar='OUT')
    s.add_argument('hashes', metavar='HASHES')
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser('cdhash', help='print the cdhash of each Mach-O (each fat slice) or dyld shared cache',
                       allow_abbrev=False)
    s.add_argument('--all', action='store_true', help='every CodeDirectory, not only the one XNU validates')
    s.add_argument('file', nargs='+')
    s.set_defaults(fn=cmd_cdhash)
    a = p.parse_args()
    return a.fn(a)


if __name__ == '__main__':
    try:
        rc = main()
        sys.stdout.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
    sys.exit(rc)
