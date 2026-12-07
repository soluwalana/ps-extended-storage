"""Experimental dense PS4 native package allocation replay wire protocol."""
import base64
import json
import struct
from pathlib import Path

XATTR = 'user.psstorage.exact-placement-v1'
MAX_BLOCKS = 1_048_576


def require(ok, message):
    if not ok:
        raise ValueError(message)


def integer(value):
    require(type(value) is int and 0 <= value < 2**64, 'invalid placement integer')
    return value


def pack_entry(plan, entry, bs, fs):
    identity = base64.b64decode(plan['identity'], validate=True)
    require(len(identity) == 32 and identity == base64.b64decode(entry['native_identity'], validate=True),
            'placement identity differs from archive: ' + entry['path'])
    _, _, ipg, fpg, native_fs, _, number, generation = struct.unpack('<8I', identity)
    require(ipg > 0 and fpg > 0 and number > 3 and generation > 0 and fs == native_fs,
            'invalid placement geometry')
    size = integer(plan['size'])
    require(size == entry['size'] and size % bs == 0 and 12 <= size//bs <= MAX_BLOCKS,
            'unsupported placement size: ' + entry['path'])
    total, frag, n = size//bs, bs//fs, bs//8
    require(total <= 12+n+n*n, 'triple-indirect placement unsupported')
    runs, tables = plan['runs'], plan['tables']
    require(isinstance(runs, list) and isinstance(tables, list) and 0 < len(runs) <= 4096 and len(tables) <= 4096,
            'invalid placement inventory')
    wire = bytearray(identity + struct.pack('<QII', size, len(runs), len(tables)))
    count = 0
    ranges = []
    for run in runs:
        require(isinstance(run, list) and len(run) == 2, 'invalid data run')
        first, length = map(integer, run)
        require(first > 0 and first % frag == 0 and 0 < length <= total-count and
                length <= (fpg-first%fpg)//frag and first+length*frag < 2**64, 'invalid data run bounds')
        count += length
        ranges.append((first, first+length*frag))
        wire.extend(struct.pack('<QQ', first, length))
    require(count == total, 'incomplete logical package coverage')
    expected = {(1,12)} if total > 12 else set()
    if total > 12+n:
        expected.add((2,12+n))
        expected.update((1,i) for i in range(12+n,total,n))
    for table in tables:
        require(isinstance(table, list) and len(table) == 3, 'invalid indirect table')
        level, start, ptr = map(integer, table)
        require((level,start) in expected and ptr > 0 and ptr % frag == 0 and ptr+frag < 2**64,
                'invalid indirect table topology')
        expected.remove((level,start))
        ranges.append((ptr,ptr+frag))
        wire.extend(struct.pack('<QQQ', level,start,ptr))
    require(not expected, 'incomplete indirect topology')
    ranges.sort()
    require(all(a[1] <= b[0] for a,b in zip(ranges,ranges[1:])), 'overlapping placement extents')
    require(len(wire) <= 65536, 'placement exceeds xattr transport limit')
    return bytes(wire)


def rebind_wire(wire, destination, expected_identity):
    """Rebind only the volume ID in a previously validated native plan."""
    require(len(wire) >= 48 and len(destination) == 32 and len(expected_identity) == 32,
            'invalid placement identity')
    require(wire[8:24] == destination[8:24], 'placement geometry differs from destination')
    rebound = destination[:8] + wire[8:]
    require(rebound[:32] == expected_identity, 'placement identity differs from rebound package')
    return rebound


def load_plan(path, files, selected_ids):
    plan = path if isinstance(path, dict) else json.loads(Path(path).read_text())
    require(plan['schema'] == 1 and plan['title'] in selected_ids and plan['title'].startswith('CUSA'),
            'placement plan must select a restored PS4 title')
    bs, fs = integer(plan['block_size']), integer(plan['fragment_size'])
    require(512 <= fs <= bs <= 65536 and bs % fs == 0 and bs//fs in (1,2,4,8),
            'unsupported placement geometry')
    planned = plan['packages']
    expected = {rel for rel, (_,e,_) in files.items()
                if e.get('role') != 'transfer-evidence' and plan['title'] in rel.split('/') and rel.endswith('.pkg') and 'hardlink_to' not in e}
    require(bool(expected) and set(planned) == expected, 'placement plan must cover every canonical package of the selected title')
    result = {}
    for rel, layout in planned.items():
        _, e, _ = files[rel]
        require('native_identity' in e and 'native_inode' in e, 'package lacks native metadata')
        flags, = struct.unpack_from('<I', base64.b64decode(e['native_inode'], validate=True))
        require(flags & 0x60000000 == 0x60000000, 'not a native PS4 package')
        result[rel] = pack_entry(layout, e, bs, fs)
    # Prevent physical overlap across packages as well as within each package.
    ranges = []
    frag = bs//fs
    for layout in planned.values():
        ranges.extend((a,a+n*frag) for a,n in layout['runs'])
        ranges.extend((p,p+frag) for _,_,p in layout['tables'])
    ranges.sort()
    require(all(a[1] <= b[0] for a,b in zip(ranges,ranges[1:])), 'packages overlap physically')
    return result
