"""Read-only PBM relocation experiment on already-mounted SonyUFS images.

Capture native and restored images independently; compare reports off-line.
No keys or package payload bytes are emitted; only PBM headers and hashes.
"""
import argparse
import hashlib
import itertools
import json
import os
from pathlib import Path
import stat
import struct
import sys

from .block import RawReader
from .extended import geometry
from .titles import ROOTS, managed, read_identity, rel_owner
from . import mount as manager

SCHEMA = 1
SAMPLE = 65536


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def inventory(root, titles):
    """Include partial title trees rather than relying on title discovery."""
    found = {}
    for name in ROOTS:
        base = root / name
        if not base.exists():
            continue
        require(not base.is_symlink() and base.is_dir(), f'not a directory: {base}')
        def fail(exc):
            raise exc
        for parent, dirs, files in os.walk(base, followlinks=False, onerror=fail):
            dirs[:] = sorted(d for d in dirs if not (Path(parent) / d).is_symlink())
            for name in sorted(files):
                p = Path(parent) / name
                rel = p.relative_to(root).as_posix()
                owner = rel_owner(rel)
                if not owner or (titles and owner not in titles):
                    continue
                if not rel.lower().endswith(('.pkg', '.pfs', '.pbm', '.pbm.backup')):
                    continue
                require(stat.S_ISREG(p.lstat().st_mode), f'not a regular file: {rel}')
                found[rel] = (owner, p)
    return found


def inode_layout(reader, sb, fs, path):
    raw_id = read_identity(path)
    require(len(raw_id) == 32, f'bad native identity: {path}')
    id0, id1, ipg, fpg, fsize, iblkno, ino, gen = struct.unpack('<8I', raw_id)
    require((id0, id1) == struct.unpack_from('<2I', sb, 144) and
            (ipg, fpg, fsize, iblkno) == tuple(fs[k] for k in ('ipg','fpg','fsize','iblkno')),
            f'inode identity does not match mapper geometry: {path}')
    require(3 < ino < ipg * fs['ncg'], f'inode outside filesystem: {path}')
    off = ((ino // ipg) * fpg + iblkno) * fsize + (ino % ipg) * 256
    raw = reader.read_at(off, 256)
    mode, = struct.unpack_from('<H', raw)
    size, = struct.unpack_from('<Q', raw, 16)
    disk_gen, = struct.unpack_from('<I', raw, 80)
    require(stat.S_ISREG(mode) and size == path.stat().st_size and disk_gen == gen,
            f'raw inode mismatch: {path}')
    bsize = fs['bsize']
    nindir = bsize // 8
    nblocks = (size + bsize - 1) // bsize
    limit = struct.unpack_from('<q', sb, 1080)[0] * fsize
    require(0 < limit <= reader.size, 'invalid filesystem extent')
    direct = struct.unpack_from('<12q', raw, 112)
    roots = struct.unpack_from('<3q', raw, 208)
    data_hash = hashlib.sha256()
    tree_hash = hashlib.sha256()
    seen = set()
    count = holes = runs = 0
    first = last = None
    prev = None

    def pointer_ok(ptr, n):
        require(ptr > 0 and ptr * fsize + n <= limit,
                f'out-of-range inode pointer {ptr}: {path}')

    def data(ptr, lbn):
        nonlocal count, holes, runs, first, last, prev
        if not ptr:
            holes += 1
            prev = None
            data_hash.update(bytes(8))
            return
        logical = min(bsize, size - lbn * bsize)
        allocated = ((logical + fsize - 1) // fsize) * fsize if lbn < 12 else bsize
        pointer_ok(ptr, allocated)
        pos = ptr * fsize
        data_hash.update(struct.pack('<Q', pos))
        count += 1
        if first is None:
            first = pos
        if prev is None or pos != prev + bsize:
            runs += 1
        last = prev = pos

    def walk(ptr, level, start, length):
        nonlocal holes, prev
        if length <= 0:
            require(not ptr, f'indirect pointer beyond EOF: {path}')
            return
        tree_hash.update(struct.pack('<BQQ', level, start, ptr * fsize if ptr > 0 else 0))
        if not ptr:
            holes += length
            prev = None
            # Keep the digest identical to an explicit run of zero pointers.
            for _ in range(length // 8192):
                data_hash.update(bytes(65536))
            data_hash.update(bytes(8 * (length % 8192)))
            return
        pointer_ok(ptr, bsize)
        require(ptr not in seen, f'cyclic/reused indirect block: {path}')
        seen.add(ptr)
        block = reader.read_at(ptr * fsize, bsize)
        span = nindir ** (level - 1)
        for i, (child,) in enumerate(struct.iter_unpack('<q', block)):
            remain = min(span, length - i * span)
            if remain <= 0:
                require(not child, f'pointer beyond EOF: {path}')
            elif level == 1:
                data(child, start+i)
            else:
                walk(child, level-1, start+i*span, remain)

    for i, ptr in enumerate(direct):
        if i < nblocks:
            data(ptr, i)
        else:
            require(not ptr, f'direct pointer beyond EOF: {path}')
    start = 12
    for level, ptr in enumerate(roots, 1):
        walk(ptr, level, start, min(nindir**level, nblocks-start))
        start += nindir**level
    require(count + holes == nblocks, f'incomplete block map: {path}')
    return dict(inode=ino, generation=gen, inode_cg=ino//ipg, inode_byte_offset=off,
                size=size, data_blocks=count, hole_blocks=holes, runs=runs,
                first_data_byte=first, last_data_byte=last,
                indirect_blocks=len(seen), indirect_roots=list(roots),
                data_layout_sha256=data_hash.hexdigest(),
                indirect_layout_sha256=tree_hash.hexdigest())


def fingerprint(path, size, full):
    h = hashlib.sha256()
    with path.open('rb') as f:
        if full:
            for block in iter(lambda: f.read(4*1024*1024), b''):
                h.update(block)
        else:
            for off in sorted({0, max(0, (size-SAMPLE)//2), max(0, size-SAMPLE)}):
                f.seek(off)
                data = f.read(min(SAMPLE, size-off))
                require(len(data) == min(SAMPLE, size-off), f'short package sample: {path}')
                h.update(struct.pack('<QQ', off, len(data)))
                h.update(data)
    return h.hexdigest()


def pbm_info(path):
    # The current format's bitmaps are far smaller than this bound.
    size = path.stat().st_size
    require(288 <= size <= 64*1024*1024, f'unsupported PBM length: {path}')
    raw = path.read_bytes()
    require(len(raw) == size, f'short PBM read: {path}')
    kind = raw[:4].decode('ascii', errors='replace')
    return dict(size=size, sha256=sha(raw), header_sha256=sha(raw[:256]),
                body_sha256=sha(raw[256:-32]), footer_valid=hashlib.sha256(raw[:-32]).digest()==raw[-32:],
                kind=kind, header_hex=raw[:256].hex())


def capture(args):
    with managed(args.source) as (root, _):
        root = Path(root)
        state = json.loads(manager.record_path(str(root)).read_text())
        current = manager.mounted(str(root))
        require(not state['read_write'] and 'ro' in current['options'],
                'capture requires a read-only managed mount')
        mapper = '/dev/mapper/' + state['name']
        require(manager.run('blockdev', '--getro', mapper).strip() == '1',
                'mapped block device must be read-only')
        with RawReader(mapper) as reader:
            sb = reader.read_at(65536,8192)
            fs = geometry(sb,reader.size)
            require((fs['bsize'],fs['fsize'],fs['frag']) == (65536,8192,8),
                    'unsupported SonyUFS geometry')
            packages, pbms = {}, {}
            for rel, (title,path) in sorted(inventory(root,set(args.title)).items()):
                print(f'{args.label}: {rel}',file=sys.stderr,flush=True)
                if rel.lower().endswith(('.pkg','.pfs')):
                    layout = inode_layout(reader,sb,fs,path)
                    layout.update(title=title,fingerprint=fingerprint(path,layout['size'],args.full_hash))
                    packages[rel] = layout
                else:
                    pbms[rel] = dict(title=title,**pbm_info(path))
            for rel, pbm in pbms.items():
                if rel.endswith('.pbm'):
                    backup = pbms.get(rel+'.backup')
                    pbm['backup_matches'] = None if backup is None else pbm['sha256']==backup['sha256']
            require(reader.read_at(65536,8192)==sb,'superblock changed during capture')
    return dict(schema=SCHEMA,label=args.label,kind=args.kind,geometry=fs,
                fingerprint_mode='full-sha256' if args.full_hash else 'three-samples-sha256',
                packages=packages,pbms=pbms)


def compare(reports):
    pairs = []
    require(len({r['label'] for r in reports}) == len(reports),'duplicate capture labels')
    for a,b in itertools.combinations(reports,2):
        require(a['schema']==b['schema']==SCHEMA,'unsupported report schema')
        common = sorted(a['packages'].keys() & b['packages'].keys())
        for rel in common:
            x,y = a['packages'][rel],b['packages'][rel]
            if (a['fingerprint_mode'] != b['fingerprint_mode'] or
                x['size']!=y['size'] or x['fingerprint']!=y['fingerprint']):
                continue
            title=x['title']
            require(title==y['title'],'inconsistent title owner')
            def title_payloads(report):
                return {p:(v['size'],v['fingerprint']) for p,v in report['packages'].items()
                        if v['title']==title}
            same_title_payloads = title_payloads(a)==title_payloads(b)
            pbms=[]
            for p in sorted(a['pbms'].keys() & b['pbms'].keys()):
                u,v=a['pbms'][p],b['pbms'][p]
                if u['title'] != title or v['title'] != title or p.endswith('.backup'):
                    continue
                hu,hv=bytes.fromhex(u['header_hex']),bytes.fromhex(v['header_hex'])
                # A changing field that tracks a changing filesystem address is
                # only a candidate, never evidence of a writable PBM field.
                candidates=[]
                fields=('inode','generation','inode_byte_offset','first_data_byte','last_data_byte')
                for field in fields:
                    old,new=x[field],y[field]
                    if old is None or new is None or old==new:
                        continue
                    values=[(field,old,new)]
                    if field.endswith('_byte') or field=='inode_byte_offset':
                        fa,fb=a['geometry']['fsize'],b['geometry']['fsize']
                        if old%fa==0 and new%fb==0:
                            values.append((field+'_fragment',old//fa,new//fb))
                    for name,old,new in values:
                        for width in (4,8):
                            if not (0<=old<1<<(width*8) and 0<=new<1<<(width*8)):
                                continue
                            for endian in ('little','big'):
                                start=0
                                old_bytes=old.to_bytes(width,endian)
                                new_bytes=new.to_bytes(width,endian)
                                while True:
                                    at=hu.find(old_bytes,start)
                                    if at<0:
                                        break
                                    if hv[at:at+width]==new_bytes:
                                        candidates.append(dict(field=name,offset=at,width=width,endian=endian))
                                    start=at+1
                pbms.append(dict(path=p,kind=u['kind'],same_sha256=u['sha256']==v['sha256'],
                    header_same=u['header_sha256']==v['header_sha256'],
                    bitmap_body_same=u['body_sha256']==v['body_sha256'],
                    both_footers_valid=u['footer_valid'] and v['footer_valid'],
                    both_backups_match=u['backup_matches'] is True and v['backup_matches'] is True,
                    changed_header_offsets=[i for i,(c,d) in enumerate(zip(hu,hv)) if c!=d],
                    address_field_candidates=candidates))
            pairs.append(dict(a=a['label'],b=b['label'],native_pair=a['kind']==b['kind']=='native',
                path=rel,title=title,full_package_identity=a['fingerprint_mode']=='full-sha256',
                same_title_payload_inventory=same_title_payloads,
                inode_changed=x['inode']!=y['inode'],generation_changed=x['generation']!=y['generation'],
                data_layout_changed=x['data_layout_sha256']!=y['data_layout_sha256'],
                indirect_layout_changed=x['indirect_layout_sha256']!=y['indirect_layout_sha256'],
                geometry_changed=any(a['geometry'][k]!=b['geometry'][k] for k in ('ncg','ipg','fpg','fsize','bsize')),
                first_data_bytes=[x['first_data_byte'],y['first_data_byte']],
                runs=[x['runs'],y['runs']],pbms=pbms))
    return dict(schema=SCHEMA,pairs=pairs)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='op',required=True)
    c=sub.add_parser('capture')
    c.add_argument('--source',required=True)
    c.add_argument('--label',required=True)
    c.add_argument('--kind',choices=['native','restored','unknown'],default='unknown')
    c.add_argument('--title',action='append',default=[])
    c.add_argument('--full-hash',action='store_true',help='read entire package instead of three samples')
    c.add_argument('-o','--output',required=True,type=Path)
    d=sub.add_parser('compare')
    d.add_argument('reports',nargs='+',type=Path)
    d.add_argument('-o','--output',required=True,type=Path)
    args=p.parse_args()
    try:
        require(not args.output.exists(),'output already exists')
        if args.op=='capture':
            # Output must be outside the managed filesystem.
            require(not args.output.resolve().is_relative_to(Path(args.source).resolve()),
                    'output cannot be inside source mount')
            result=capture(args)
            print(f"{len(result['packages'])} packages, {len(result['pbms'])} PBMs",file=sys.stderr)
        else:
            result=compare([json.loads(f.read_text()) for f in args.reports])
            for row in result['pairs']:
                if not (row['data_layout_changed'] or row['inode_changed'] or row['indirect_layout_changed']):
                    continue
                print(f"{row['a']} -> {row['b']} {row['path']}: "
                      f"native={row['native_pair']} same_title_payloads={row['same_title_payload_inventory']} "
                      f"inode_changed={row['inode_changed']} "
                      f"data_changed={row['data_layout_changed']} indirect_changed={row['indirect_layout_changed']} "
                      f"identical_PBMs={sum(p['same_sha256'] for p in row['pbms'])}/{len(row['pbms'])}",
                      file=sys.stderr)
        with args.output.open('x') as f:
            json.dump(result,f,indent=2,sort_keys=True)
            f.write('\n')
    except (OSError,ValueError,KeyError,RuntimeError,struct.error,EOFError) as exc:
        p.exit(1,f'error: {exc}\n')


if __name__=='__main__':
    main()
