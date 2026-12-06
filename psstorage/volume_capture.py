"""Read-only native layout acquisition for automatic PS4 archive templates.

Retain raw structural bytes and every allocated non-payload extent. Omit
only exclusively owned package data whose inode will be deleted on a
disposable clone. Never write to the source or publish the skeleton.
The geometry and offsets are restricted to the observed SonyUFS profile.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile

from .block import RawReader
from .bgft import require, sync_dir
from .extended import read_master
from .transfer import atomic
from . import volume_template as vt

B = 65536
F = 8192
N = B // 8
FRAG = B // F
CHUNK = 4 * 1024 * 1024


def ceil(n, d):
    return (n + d - 1) // d


def bit_indices(raw, n):
    for i, byte in enumerate(raw):
        while byte:
            bit = byte & -byte
            index = 8*i + bit.bit_length()-1
            if index < n:
                yield index
            byte ^= bit


def append_run(rows, first, length):
    if rows and rows[-1][0]+rows[-1][1] == first:
        rows[-1][1] += length
    else:
        rows.append([first, length])


def mark_range(bits, start, end):
    """Claim a half-open fragment range; reject duplicate ownership."""
    while start < end and start % 8:
        mask = 1 << (start % 8)
        require(not bits[start//8] & mask, 'overlapping fragment ownership')
        bits[start//8] |= mask
        start += 1
    full = (end-start)//8
    if full:
        begin = start//8
        require(not any(bits[begin:begin+full]), 'overlapping block ownership')
        bits[begin:begin+full] = b'\xff'*full
        start += full*8
    while start < end:
        mask = 1 << (start % 8)
        require(not bits[start//8] & mask, 'overlapping fragment ownership')
        bits[start//8] |= mask
        start += 1


def set_runs(bits, n):
    """Yield contiguous allocated ranges from a free-fragment bitmap."""
    start = None
    for i, byte in enumerate(bits):
        off = i*8
        end = min(off+8, n)
        if byte == 0 and end == off+8:
            if start is None:
                start = off
            continue
        if byte == 255 and end == off+8:
            if start is not None:
                yield start, off-start
                start = None
            continue
        for bit in range(off, end):
            if not byte & (1 << (bit-off)):
                if start is None:
                    start = bit
            elif start is not None:
                yield start, bit-start
                start = None
    if start is not None:
        yield start, n-start


class Layout:
    def __init__(self, mapped, desc):
        self.reader = mapped
        self.g = desc['geometry']
        self.sb = mapped.read_at(0x10000, 8192)
        self.size = struct.unpack_from('<q', self.sb, 1080)[0]
        self.csaddr = struct.unpack_from('<q', self.sb, 1096)[0]
        self.cssize, self.cgsize = struct.unpack_from('<II', self.sb, 156)
        self.ncg, self.fpg, self.ipg = (self.g[k] for k in ('ncg','fpg','ipg'))
        require((self.g['bsize'],self.g['fsize'],self.g['frag'],
                 self.g['sblkno'],self.g['cblkno'],self.g['iblkno'],
                 self.g['dblkno'],self.fpg,self.ipg) ==
                (B,F,FRAG,16,24,32,864,425984,26624),
                'unsupported native template geometry')
        require((self.ncg-1)*self.fpg < self.size <= self.ncg*self.fpg
                and self.size*F <= mapped.size and 168 <= self.cgsize <= B
                and 16*self.ncg <= self.cssize
                and 0 <= self.csaddr < self.size
                and self.csaddr + ceil(self.cssize,F) <= self.size,
                'invalid native template bounds')
        self.maps = []
        self.inodes = {}
        self.omit = {}
        self.owners = []

    def extent(self, ptr, length, *, omit=False):
        require(ptr >= 0 and length > 0 and ptr+length <= self.size,
                'extent outside native filesystem')
        while length:
            cg, local = divmod(ptr,self.fpg)
            n = min(length,self.fpg-local)
            require(cg < len(self.owners) and local+n <= self.maps[cg][0],
                    'extent outside cylinder group')
            mark_range(self.owners[cg],local,local+n)
            if omit:
                append_run(self.omit.setdefault(cg,[]),local,n)
            ptr += n
            length -= n

    def read_groups(self):
        aggregate = [0]*4
        summary = self.reader.read_at(self.csaddr*F,self.cssize)
        for cg in range(self.ncg):
            base = cg*self.fpg
            raw = self.reader.read_at((base+self.g['cblkno'])*F,self.cgsize)
            magic, index, ndblk = (struct.unpack_from('<I',raw,x)[0] for x in (4,12,20))
            require(magic == 0x090255 and index == cg and
                    ndblk == min(self.fpg,self.size-base), 'invalid cylinder group')
            io, fo = struct.unpack_from('<II',raw,92)
            ni, nf = ceil(self.ipg,8), ceil(ndblk,8)
            require(168 <= io and io+ni <= fo and fo+nf <= len(raw),
                    'invalid cylinder group bitmaps')
            ib, fb = raw[io:io+ni], raw[fo:fo+nf]
            counts = struct.unpack_from('<4i',raw,24)
            require(counts == struct.unpack_from('<4i',summary,cg*16),
                    'cylinder summary differs from CG')
            require(counts[2] == self.ipg-sum(x.bit_count() for x in ib),
                    'inode bitmap count mismatch')
            full,tail = divmod(ndblk,FRAG)
            nbfree = fb[:full].count(255)
            nffree = sum(x.bit_count() for x in fb[:full]) - nbfree*FRAG
            if tail:
                nffree += (fb[full]&((1<<tail)-1)).bit_count()
            require((nbfree,nffree)==(counts[1],counts[3]),'free fragment bitmap count mismatch')
            for i,v in enumerate(counts):
                aggregate[i] += v
            self.maps.append((ndblk,fb,ib,counts))
            self.owners.append(bytearray(nf))
        require(tuple(aggregate) == struct.unpack_from('<4q',self.sb,1008),
                'cylinder totals differ from superblock')
        self.extent(0,self.g['dblkno'])
        for cg in range(1,self.ncg):
            self.extent(cg*self.fpg+self.g['sblkno'],
                        self.g['dblkno']-self.g['sblkno'])
        self.extent(self.csaddr,ceil(self.cssize,F))

    def scan(self, omit_inodes):
        self.read_groups()
        for cg,(ndblk,fb,ib,counts) in enumerate(self.maps):
            block = None
            ndir = 0
            for idx in bit_indices(ib,self.ipg):
                number = cg*self.ipg+idx
                if number < 2:
                    continue
                which = idx//(B//256)
                if which != block:
                    raw = self.reader.read_at((cg*self.fpg+self.g['iblkno'])*F+which*B,B)
                    block = which
                off = (idx%(B//256))*256
                inode = raw[off:off+256]
                mode,nlink = struct.unpack_from('<HH',inode)
                typ = mode & 0o170000
                require(typ in (0o100000,0o040000,0o120000) and nlink > 0,
                        'unsupported allocated inode '+str(number))
                ndir += typ == 0o040000
                size,blocks = struct.unpack_from('<QQ',inode,16)
                gen,_,flags,extsize = struct.unpack_from('<4I',inode,80)
                total = ceil(size,B)
                storage = 0
                logical_count = 0
                runs, tables, seen = [], [], set()
                omit = number in omit_inodes
                require(not omit or (typ == 0o100000 and nlink == 1 and number > 3),
                        'cannot omit shared or nonregular payload')
                # Accumulate data runs in logical traversal order. For partial
                # direct blocks, use fragments; indirect blocks are full size.
                def data(ptr,lbn):
                    nonlocal storage,logical_count
                    if not ptr:
                        return
                    require(lbn < total, 'data pointer beyond EOF')
                    length = ceil(min(B,size-lbn*B),F) if lbn < 12 else FRAG
                    require(ptr > 0 and ptr//self.fpg == (ptr+length-1)//self.fpg
                            and (length != FRAG or ptr%FRAG == 0),
                            'invalid data extent')
                    append_run(runs,ptr,length)
                    storage += length*F
                    logical_count += 1
                def indirect(ptr,level,start):
                    nonlocal storage
                    if not ptr:
                        return
                    require(ptr > 0 and ptr%FRAG == 0 and ptr not in seen
                            and start < total, 'invalid indirect block')
                    seen.add(ptr)
                    self.extent(ptr,FRAG)
                    storage += B
                    tables.append([level,start,ptr])
                    stride = N**(level-1)
                    for j,(child,) in enumerate(struct.iter_unpack('<q',self.reader.read_at(ptr*F,B))):
                        if child:
                            if level == 1:
                                data(child,start+j)
                            else:
                                indirect(child,level-1,start+j*stride)
                if not (typ == 0o120000 and blocks == 0 and size < 120):
                    for i,ptr in enumerate(struct.unpack_from('<12q',inode,112)):
                        data(ptr,i)
                    start = 12
                    for level,ptr in enumerate(struct.unpack_from('<3q',inode,208),1):
                        indirect(ptr,level,start)
                        start += N**level
                require(extsize <= 2*B,'unsupported xattr extent')
                for j,ptr in enumerate(struct.unpack_from('<2q',inode,96)):
                    remain = max(0,extsize-j*B)
                    if remain:
                        length = ceil(min(remain,B),F)
                        require(ptr > 0,'missing xattr extent')
                        self.extent(ptr,length)
                        storage += length*F
                require(storage//512 == blocks, 'inode block accounting mismatch: '+str(number))
                for ptr,length in runs:
                    self.extent(ptr,length,omit=omit)
                self.inodes[number] = dict(size=size,gen=gen,flags=flags,extsize=extsize,
                                           nlink=nlink,mode=mode,logical_count=logical_count,
                                           runs=runs,tables=tables,raw_sha256=hashlib.sha256(inode).hexdigest())
            require(ndir == counts[0], 'directory inode count mismatch')
            if cg%32 == 0 or cg+1 == self.ncg:
                print(f'Volume metadata scan CG {cg+1}/{self.ncg}',file=sys.stderr)
        require(omit_inodes <= self.inodes.keys(), 'omission inode not allocated')
        # Prove ownership equality for every fragment, not only package blocks.
        for cg,(ndblk,fb,_,_) in enumerate(self.maps):
            mask = (1<<(ndblk%8))-1 if ndblk%8 else 255
            owners = self.owners[cg]
            require(all(a == (b^255) for a,b in zip(owners[:-1],fb[:-1])) and
                    (owners[-1]&mask) == ((fb[-1]^255)&mask),
                    'unowned or claimed-free fragments in CG '+str(cg))
        require(self.reader.read_at(0x10000,8192)==self.sb, 'source changed during layout scan')
        return self

    def placement(self,title,entries):
        from .titles import decode_native_identity
        from .placement import load_plan
        packages = {}
        files = {}
        for entry in entries:
            if entry['type'] != 'file':
                continue
            rel = entry['path']
            files[rel] = (None,entry,None)
            if entry['role'] == 'transfer-evidence' or not rel.endswith('.pkg') or 'hardlink_to' in entry:
                continue
            raw = decode_native_identity(entry['native_identity'])
            number,gen = struct.unpack_from('<II',raw,24)
            row = self.inodes[number]
            require(row['gen']==gen and row['size']==entry['size'] and
                    row['size']%B==0 and row['logical_count']==row['size']//B and
                    row['extsize']==0 and row['flags']&0x60000000==0x60000000,
                    'unsupported or changed native package '+rel)
            runs = []
            for ptr,length in row['runs']:
                require(ptr%FRAG==0 and length%FRAG==0,'unaligned package run')
                while length:
                    take = min(length,self.fpg-ptr%self.fpg)
                    runs.append([ptr,take//FRAG])
                    ptr += take
                    length -= take
            packages[rel] = dict(identity=entry['native_identity'],size=row['size'],
                                 runs=runs,tables=row['tables'])
        plan = dict(schema=1,title=title,block_size=B,fragment_size=F,packages=packages)
        load_plan(plan,files,{title})
        return plan

    def skeleton(self, raw, output):
        """Copy retained allocated extents at original ciphertext offsets."""
        output.truncate(raw.size)
        copied = 0
        for cg,(ndblk,fb,_,_) in enumerate(self.maps):
            omitted = sorted(self.omit.get(cg,[]))
            # Each omitted range was proved to be allocated exclusively above.
            idx = 0
            for start,count in set_runs(fb,ndblk):
                end = start+count
                while idx<len(omitted) and omitted[idx][0]+omitted[idx][1]<=start:
                    idx += 1
                pos = start
                while idx<len(omitted) and omitted[idx][0]<end:
                    first,n = omitted[idx]
                    require(pos<=first and first+n<=end,'invalid omission boundary')
                    copied += self.copy_range(raw,output,cg*self.fpg+pos,first-pos)
                    pos = first+n
                    idx += 1
                copied += self.copy_range(raw,output,cg*self.fpg+pos,end-pos)
            require(idx == len(omitted),'uncopied omission')
        # Preserve the trailing region outside fs_size, rather than assume zero.
        for pos in range(self.size*F,raw.size,CHUNK):
            data = raw.read_at(pos,min(CHUNK,raw.size-pos))
            if data != bytes(len(data)):
                output.seek(pos)
                output.write(data)
        output.flush()
        os.fsync(output.fileno())
        return copied

    @staticmethod
    def copy_range(raw,output,first,count):
        start,end = first*F,(first+count)*F
        for pos in range(start,end,CHUNK):
            data = raw.read_at(pos,min(CHUNK,end-pos))
            if data != bytes(len(data)):
                output.seek(pos)
                if output.write(data)!=len(data):
                    raise OSError('short raw template write')
        return end-start


def removal_plan(root, inventory):
    """Select only title-owned roots/tasks. No root-level wildcard deletion."""
    from .titles import entries
    from .bgft import Volume
    v = Volume(root)
    roots = set()
    omitted = set()
    removed = set()
    for row in inventory['titles']:
        title_roots = [(r,'title') for r in row['roots']] + [(r,'transfer-evidence') for r in row['transfer_tasks']]
        roots.update(r for r,_ in title_roots)
        for e in entries(v,title_roots,native_required=True,preserve_inode_identity=True):
            if e['role']=='parent':
                continue
            ino = struct.unpack_from('<I',base64.b64decode(e['native_identity']),24)[0]
            removed.add(ino)
            if e['role']=='title' and e['type']=='file' and e['path'].lower().endswith(('.pkg','.pfs')) and v.path(e['path']).stat().st_nlink==1:
                omitted.add(ino)
    require(all(not any(other.startswith(r+'/') for r in roots if r!=other)
                for other in roots),'nested removal roots')
    return sorted(roots),omitted,removed


def capture_stripped(root, backing, layout, desc, destination, roots, removed, master, fuse_bin):
    """Create temporary skeleton, remove title objects using the Sony writer,
    then publish only after clean unmount and a second ownership audit.
    """
    from . import mount as manager
    from .titles import discover, read_identity, INODE_FREE
    root = Path(root)
    destination = Path(destination)
    require(not os.path.lexists(destination),'template destination exists')
    original_inventory = discover(root)
    require(not original_inventory['unresolved_tasks'], 'unresolved BGFT tasks; cannot capture template')
    retained_orphans = original_inventory['orphan_tasks']
    stage = Path(tempfile.mkdtemp(prefix='.capture-',dir=destination.parent))
    image = stage/'volume.img'
    try:
        with RawReader(backing) as raw, image.open('xb') as out:
            layout.skeleton(raw,out)
            require(vt.describe(raw,master,empty=False)==desc and
                    layout.reader.read_at(0x10000,8192)==layout.sb,
                    'source changed during template copy')
        # Source identity must survive raw skeleton capture.
        with RawReader(image) as r:
            require(vt.describe(r,master,empty=False)==desc,'skeleton identity mismatch')
        # Never recursively clean a mountpoint if shutdown fails.
        mp = tempfile.mkdtemp(prefix='psstorage-template-mount-')
        try:
            manager.mount(str(image),mp,fuse_bin,read_write=True,profile='ps5',allocator='sony')
            try:
                require(read_identity(Path(mp))==read_identity(root),'clone root identity differs')
                for rel in roots:
                    shutil.rmtree(Path(mp)/rel)
                remaining = discover(mp)
                require(not remaining['titles'],'title objects remain after extraction')
                require(not remaining['unresolved_tasks'] and
                        remaining['orphan_tasks'] == retained_orphans,
                        'unexpected BGFT tasks remain after extraction')
                for ino in removed:
                    # Hardlinks extending beyond selected title roots are not
                    # supported for a stripped template.
                    require(os.getxattr(mp,INODE_FREE+str(ino),follow_symlinks=False)==b'\x01',
                            'removed title inode remains allocated: '+str(ino))
            finally:
                manager.unmount(mp)
        finally:
            if not manager.mounted(mp) and not manager.record_path(mp).exists():
                Path(mp).rmdir()
            else:
                print('Managed extraction mount retained at '+mp,file=sys.stderr)
        # Re-open clean clone read-only, verify all allocation ownership and
        # ensure there is no data still referencing an omitted package extent.
        state = manager.open_mapping(str(image))
        try:
            with RawReader(image) as raw, RawReader(state['mapper']) as mapped:
                final = vt.describe(raw,master,empty=False)
                require(all(final[k]==desc[k] for k in ('geometry','fs_id','header_sha256')),
                        'stripped template identity changed')
                verified = Layout(mapped,final).scan(set())
                require(not (removed & verified.inodes.keys()),'removed inodes remain')
                for cg,ranges in layout.omit.items():
                    free = verified.maps[cg][1]
                    for first,length in ranges:
                        require(all(free[i//8] & (1<<(i%8)) for i in range(first,first+length)),
                                'omitted data still allocated')
        finally:
            manager.close_mapping(str(image))
        # The deletion may have left freed bytes in place; package extents were
        # never copied. Preserve all other raw bytes of the resulting image.
        with RawReader(image) as raw:
            content = vt.sparse_content(raw)
        image.chmod(0o400)
        manifest = dict(schema=vt.SCHEMA,kind='native-stripped-volume',volume=final,
                        content=content,extraction={'removed_roots':roots,
                        'removed_inodes':len(removed),'source_header_sha256':desc['header_sha256'],
                        'retained_orphan_tasks':retained_orphans})
        atomic(stage/'manifest.json',manifest)
        vt.verify(stage,master)
        require(not os.path.lexists(destination),'template appeared during extraction')
        stage.rename(destination)
        sync_dir(destination.parent)
        return manifest
    except BaseException:
        # Do not delete an image whose failed writer might still be attached.
        print('Template extraction failed; unpublished work retained at '+str(stage),file=sys.stderr)
        raise


def resolve_fuse_bin(explicit, inherited):
    """Resolve before expensive extraction; old mounts may name a rebuilt binary."""
    if explicit:
        found = shutil.which(explicit)
        require(found is not None, 'backup --fuse-bin is not executable: '+explicit)
        return os.path.abspath(found)
    if inherited:
        # /proc/PID/exe can end in " (deleted)" after a binary rebuild.
        if inherited.endswith(' (deleted)'):
            inherited = inherited[:-len(' (deleted)')]
        found = shutil.which(inherited)
        if found:
            return os.path.abspath(found)
    from .privilege import fallback_driver
    found = fallback_driver()
    require(found is not None,
            'template extraction requires fuse-ufs; specify backup --fuse-bin /path/to/fuse-ufs-bin')
    return os.path.abspath(found)


def association(root, output, inventory, plans, context, *, dry_run=False):
    """Called under source mount and backup-library locks, before payload copy."""
    if not any(row['title_id'].startswith('CUSA') for row,_ in plans):
        return {}
    require(not context.read_write,'automatic PS4 template capture requires a read-only source mount')
    master = read_master()
    with RawReader(context.backing) as raw, RawReader(context.mapper) as mapped:
        desc = vt.describe(raw,master,empty=False)
        # Compare the actual mounted identity to raw source geometry.
        from .titles import read_identity
        fs = desc['geometry']
        prefix = struct.pack('<6I',*desc['fs_id'],fs['ipg'],fs['fpg'],fs['fsize'],fs['iblkno'])
        require(read_identity(Path(root))[:24]==prefix,'source mapper identity mismatch')
        key = desc['header_sha256']
        templates = Path(output)/'volume-templates'
        destination = templates/key
        exists = os.path.lexists(destination)
        if exists:
            require(templates.is_dir() and not templates.is_symlink(),'unsafe template library')
            manifest = vt.verify(destination,master)
            require(all(manifest['volume'][k]==desc[k] for k in ('geometry','fs_id','header_sha256')),
                    'existing template does not match source lineage')
        fuse_bin = None
        if not exists and not dry_run:
            require(not inventory['unresolved_tasks'], 'unresolved BGFT tasks; cannot capture template')
            fuse_bin = resolve_fuse_bin(getattr(context,'template_fuse_bin',None),context.fuse_bin)
        roots,omit,removed = removal_plan(root,inventory) if not exists and not dry_run else ([],set(),set())
        layout = Layout(mapped,desc).scan(omit)
        result = {}
        for row,es in plans:
            title = row['title_id']
            if title.startswith('CUSA'):
                plan = layout.placement(title,es)
                result[title] = {'volume_template':{'id':key},'placement':plan}
        if dry_run:
            return result
        if not exists:
            templates.mkdir(mode=0o700,parents=True,exist_ok=True)
            require(templates.is_dir() and not templates.is_symlink(),'unsafe template library')
            manifest = capture_stripped(root,context.backing,layout,desc,destination,
                                        roots,removed,master,fuse_bin)
        for binding in result.values():
            binding['volume_template']['content_sha256'] = manifest['content']['sha256']
        return result
