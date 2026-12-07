"""Experimental shrink of an offline original-lineage SonyUFS image.

No retained inode or allocated extent is relocated. Only a disposable
verified clone may be mutated. Re-encrypt changed metadata sectors at
their original sector numbers; leave the master header and key unchanged.
"""
import copy
import os
import struct
import sys

from .block import RawReader
from .bgft import require
from .extended import derive, read_aligned, capacity_counts, CAPACITY_OFFSET
from .volume_capture import Layout, B, F, FRAG, ceil
from . import volume_template as vt


def u32(buf, off):
    return struct.unpack_from('<I',buf,off)[0]


def q64(buf,off):
    return struct.unpack_from('<q',buf,off)[0]


def put(buf,off,fmt,*values):
    struct.pack_into('<'+fmt,buf,off,*values)


class Decoded:
    """Read-only decoded view of a raw image, including unaligned reads."""
    def __init__(self,raw,key):
        self.raw,self.key,self.size=raw,key,raw.size

    def read_at(self,off,length):
        require(0<=off<=off+length<=self.size,'decoded read outside image')
        start=off//512*512
        end=ceil(off+length,512)*512
        return read_aligned(self.raw,self.key,start,end-start)[off-start:off-start+length]


def crc32c(raw,offset):
    # FreeBSD checkhash, initial all ones and no final complement.
    crc=0xffffffff
    for i,b in enumerate(raw):
        crc ^= 0 if offset<=i<offset+4 else b
        for _ in range(8):
            crc=(crc>>1)^(0x82f63b78 if crc&1 else 0)
    return crc


def checkhash(buf,offset,length,enabled):
    if enabled:
        require(offset+4<=length<=len(buf),'invalid metadata checksum length')
        require(u32(buf,offset)==crc32c(buf[:length],offset),'source metadata checksum mismatch')


def rehash(buf,offset,length,enabled):
    if enabled:
        put(buf,offset,'I',crc32c(buf[:length],offset))


def target_geometry(geometry,size):
    require(0<size<=geometry['size_bytes'] and size%512==0,
            'only same-capacity or smaller target devices are supported')
    fpg=geometry['fpg']
    frags=size//geometry['fsize']
    ncg=ceil(frags,fpg)
    require(ncg>0 and frags-(ncg-1)*fpg>=geometry['dblkno'],
            'target final CG cannot contain its metadata')
    return dict(geometry,size_bytes=size,ncg=ncg),frags


def use_modulo_placement(source_size,target_size,explicit=False):
    """Automatically wrap out-of-range package CGs on a smaller target."""
    return bool(explicit or target_size<source_size)


def placement_for_target(plan,geometry,frags,modulo=False,*,free_maps=None):
    """Preserve free original extents first, then wrap and probe CGs.

    Keep each run's length, intra-CG fragment offset and logical position.
    Never mutate the archive, split runs, or change inode identities.
    free_maps, when supplied, contains (ndblk, free bitmap) for every CG.
    """
    from bisect import bisect_left

    result=copy.deepcopy(plan)
    fpg,ncg,frag=(geometry[k] for k in ('fpg','ncg','frag'))
    require(ncg>0 and fpg>0 and frag>0 and
            (ncg-1)*fpg<frags<=ncg*fpg,'invalid placement target geometry')
    reserved=[[] for _ in range(ncg)]
    extents=[]
    for rel,package in sorted(result['packages'].items()):
        for run in package['runs']:
            extents.append((rel,run,0,run[0],run[1]*frag))
        for table in package['tables']:
            extents.append((rel,table,2,table[2],frag))

    def available(cg,local,length):
        first=cg*fpg+local
        if first<=0 or first+length>frags:
            return False
        if free_maps is not None:
            nd,bitmap=free_maps[cg]
            if local+length>nd or not free_range(bitmap,local,local+length):
                return False
        group=reserved[cg]
        i=bisect_left(group,(local,))
        return ((i==0 or group[i-1][1]<=local) and
                (i==len(group) or local+length<=group[i][0]))

    def reserve(cg,local,length):
        group=reserved[cg]
        group.insert(bisect_left(group,(local,)),(local,local+length))

    pending=[]
    # Reserve original addresses before allowing any wrapped run to take
    # space from a later in-range run, including indirect blocks.
    for rel,row,index,ptr,length in extents:
        cg,local=divmod(ptr,fpg)
        require(ptr>0 and ptr%frag==0 and length>0 and length%frag==0 and
                local+length<=fpg,'invalid package extent geometry: '+rel)
        if cg<ncg and available(cg,local,length):
            reserve(cg,local,length)
            continue
        if not modulo:
            require(cg<ncg and ptr+length<=frags,
                    'required package extent outside destination: '+rel)
            raise ValueError('overlapping package extents or retained allocation: '+rel)
        pending.append((rel,row,index,ptr,length))

    changed=0
    # Largest blocked runs first, stable ordering for equal lengths.
    for rel,row,index,ptr,length in sorted(pending,key=lambda e:-e[4]):
        cg,local=divmod(ptr,fpg)
        for step in range(ncg):
            dest=(cg+step)%ncg
            if available(dest,local,length):
                reserve(dest,local,length)
                row[index]=dest*fpg+local
                changed+=row[index]!=ptr
                break
        else:
            raise ValueError('no collision-free CG can fit package extent: '+rel+
                             ' (source CG '+str(cg)+', local fragment '+str(local)+
                             ', length '+str(length)+')')
    return result,changed


def free_runs(bits):
    result=[0]*8
    for run in bin(bits)[2:].split('0'):
        if 0<len(run)<8:
            result[len(run)]+=1
    return result


def frag_counts(bitmap,ndblk):
    full,tail=divmod(ndblk,8)
    nb=bitmap[:full].count(255)
    nf=0
    hist=[0]*8
    for i,x in enumerate(bitmap):
        if i==full and tail:
            x &= (1<<tail)-1
        elif x==255:
            continue
        nf+=x.bit_count()
        for k,v in enumerate(free_runs(x)):
            hist[k]+=v
    return nb,nf,hist


def change_group(raw,bitmap,ndblk,cap,fpg,checksummed):
    """Rebuild changed CG's fragment and cluster accounting from its bitmap."""
    cg=bytearray(raw)
    checkhash(cg,132,len(cg),checksummed)
    fo=u32(cg,96)
    full,tail=divmod(ndblk,8)
    require(len(bitmap)==ceil(ndblk,8),'incorrect new free bitmap length')
    require(fo+ceil(fpg,8)<=len(cg),'free bitmap outside CG')
    cg[fo:fo+ceil(fpg,8)]=bitmap+bytes(ceil(fpg,8)-len(bitmap))
    nb,nf,hist=frag_counts(bitmap,ndblk)
    put(cg,20,'I',ndblk)
    put(cg,28,'i',nb)
    put(cg,36,'i',nf)
    put(cg,52,'8I',*hist)
    for off in (40,44):
        if u32(cg,off)>=ndblk:
            put(cg,off,'I',0)
    put(cg,112,'I',full)
    if cap:
        so,mo=u32(cg,104),u32(cg,108)
        nextoff=u32(cg,100)
        require(so%4==0 and so+4>=fo+ceil(fpg,8) and
                mo==so+(cap+1)*4 and mo+ceil(full,8)<=nextoff<=len(cg),
                'unsupported cluster bitmap layout')
        clusters=bytearray(ceil(full,8))
        sums=[0]*(cap+1)
        run=0
        for i,x in enumerate(bitmap[:full]):
            if x==255:
                clusters[i//8]|=1<<(i%8)
                run+=1
            elif run:
                sums[min(run,cap)]+=1
                run=0
        if run:
            sums[min(run,cap)]+=1
        # Slot zero may alias fragment bitmap; never write it.
        put(cg,so+4,f'{cap}I',*sums[1:])
        cg[mo:nextoff]=clusters+bytes(nextoff-mo-len(clusters))
    rehash(cg,132,len(cg),checksummed)
    return bytes(cg),struct.unpack_from('<4i',cg,24)


def sony_record(old,bitmap,ndblk):
    """Port the existing rufs eager-record policy; H0 is the geometric
    short-terminal indicator observed in the native 74/144-CG samples."""
    record=bytearray(old)
    full,tail=divmod(ndblk,8)
    first=full%2048 or (2048 if full else 0)
    nb,nf,hist=frag_counts(bitmap[:first],first*8)
    if tail:
        nf+=(bitmap[full]&((1<<tail)-1)).bit_count()
    free=partial=0
    for i in range(0,full,2048):
        region=bitmap[i:min(full,i+2048)]
        bit=1<<(i//2048)
        if all(x==255 for x in region):
            free|=bit
        elif i and any(region):
            partial|=bit
    put(record,4,'I',(u32(old,4)&~0xfff)|nb)
    put(record,8,'I',nf)
    put(record,12,'I',int(bool(tail)))
    put(record,16,'7I',*hist[1:])
    mask=(1<<26)-1
    put(record,44,'I',(u32(old,44)&~mask)|free)
    put(record,48,'I',(u32(old,48)&~mask)|partial)
    return bytes(record)


def free_range(bitmap,start,end):
    if start%8==0 and end%8==0:
        return bitmap[start//8:end//8].count(255)==(end-start)//8
    return all(bitmap[i//8]&(1<<(i%8)) for i in range(start,end))


class RetainedInodesOutsideTarget(ValueError):
    def __init__(self, inodes, ipg):
        self.inodes=tuple(sorted(inodes))
        super().__init__('retained inode outside target CG range: '+str(self.inodes[0]//ipg)
                         +' (inodes '+', '.join(map(str,self.inodes))+')')


def validate_truncation(layout,ncg,size):
    # Dropped groups may contain ONLY their reserved structures; no live
    # inodes, data, indirect tables, xattrs or unidentified allocation.
    for cg in range(ncg,layout.ncg):
        nd,fb,ib,_=layout.maps[cg]
        require(not any(ib),'retained inode outside target CG range: '+str(cg))
        require(free_range(fb,0,layout.g['sblkno']) and
                free_range(fb,layout.g['dblkno'],nd),
                'retained allocation outside target CG range: '+str(cg))
    last=ncg-1
    end=size-last*layout.fpg
    nd,fb,_,_=layout.maps[last]
    require(end<=nd and free_range(fb,end,nd),
            'retained allocation beyond new final CG boundary')


def sb_replacement(old,layout,newg,size,dsize,cssize,totals,marker,primary):
    sb=bytearray(old)
    require(u32(sb,1372)==0x19540119,'invalid alternate superblock')
    require(all(u32(sb,off)==u32(layout.sb,off) for off in
                (8,12,16,20,44,48,52,56,144,148,156,160,184,188)),
            'alternate geometry differs from template')
    enabled=bool(u32(sb,1312)&0x200 and u32(sb,1308)&1)
    require(not(u32(sb,1312)&0x200 and u32(sb,1308)&~7),
            'unsupported metadata checksums')
    sbsize=u32(sb,104)
    checkhash(sb,1304,sbsize,enabled)
    require(q64(sb,1080)==layout.size and q64(sb,1088)==q64(layout.sb,1088),
            'unexpected alternate capacity')
    # Legacy fields are unused on our observed UFS2 layout. Update nonzero
    # values only where they agree with the corresponding old geometry.
    for off,previous,new in ((36,layout.size,size),(40,q64(sb,1088),dsize)):
        value=u32(sb,off)
        require(value in (0,previous),'unsupported legacy geometry field')
        if value:
            put(sb,off,'I',new)
    provider=q64(sb,872)
    if provider:
        candidates={layout.size:size,layout.g['size_bytes']:newg['size_bytes'],
                    layout.g['size_bytes']//512:newg['size_bytes']//512}
        require(provider in candidates,'unrecognized provider-size units')
        put(sb,872,'q',candidates[provider])
    old_clusters=q64(sb,1040)
    if old_clusters:
        require(old_clusters==q64(sb,1016),'unknown free cluster count semantics')
        put(sb,1040,'q',totals[1])
    if any(sb[192:208]):
        put(sb,192,'4i',*totals)
    put(sb,44,'I',newg['ncg'])
    put(sb,156,'I',cssize)
    put(sb,1080,'qq',size,dsize)
    put(sb,1008,'4q',*totals)
    if u32(sb,724)>=newg['ncg']:
        put(sb,724,'I',0)
    if primary:
        put(sb,0x290,'I',marker)
    else:
        require(not any(sb[0x290:0x2a8]),'unexpected Sony extension in alternate superblock')
    rehash(sb,1304,sbsize,enabled)
    return bytes(sb)


def plan_resize(raw,master,target_size,archive=None,placement=None,modulo=True):
    desc=vt.describe(raw,master,empty=False)
    newg,size=target_geometry(desc['geometry'],target_size)
    require(target_size<raw.size,'resize requires smaller target')
    key=derive(raw,master)
    mapped=Decoded(raw,key)
    layout=Layout(mapped,desc).scan(set())
    require(layout.size==raw.size//F,'unsupported source filesystem length')
    ncg=newg['ncg']
    outside=[ino for ino in layout.inodes if ino>=ncg*layout.ipg]
    if outside:
        raise RetainedInodesOutsideTarget(outside,layout.ipg)
    validate_truncation(layout,ncg,size)
    oldcss=layout.cssize
    css=ceil(ncg*16,F)*F
    require(oldcss==ceil(layout.ncg*16,F)*F and layout.csaddr==layout.g['dblkno'],
            'unsupported summary layout')
    def data_size(n,s,cs):
        return s-n*(layout.g['dblkno']-layout.g['sblkno'])-layout.g['sblkno']-cs//F
    require(data_size(layout.ncg,layout.size,oldcss)==q64(layout.sb,1088),
            'source data capacity does not match reserved geometry')
    dsize=data_size(ncg,size,css)
    changed={}
    # Final group may change without dropping a whole group.
    end=size-(ncg-1)*layout.fpg
    oldnd,oldfb,_,_=layout.maps[ncg-1]
    if end!=oldnd:
        bitmap=bytearray(oldfb[:ceil(end,8)])
        if end%8:
            bitmap[-1]&=(1<<(end%8))-1
        changed[ncg-1]=(end,bitmap)
    if css!=oldcss:
        nd,fb,_,_=layout.maps[0]
        nd,bitmap=changed.get(0,(nd,bytearray(fb)))
        for i in range(layout.csaddr+css//F,layout.csaddr+oldcss//F):
            bitmap[i//8]|=1<<(i%8)
        changed[0]=(nd,bitmap)
    flags=u32(layout.sb,1312)
    features=u32(layout.sb,1308)
    require(not(flags&0x200 and features&~7),'unsupported metadata checksum flags')
    cap=u32(layout.sb,1316)
    require(cap<=B//4,'invalid cluster summary cap')
    writes=[]
    counts=[]
    for cg in range(ncg):
        if cg in changed:
            nd,bitmap=changed[cg]
            off=(cg*layout.fpg+layout.g['cblkno'])*F
            data,c=change_group(mapped.read_at(off,layout.cgsize),bitmap,nd,cap,
                                layout.fpg,bool(flags&0x200 and features&2))
            writes.append((off,data))
        else:
            c=layout.maps[cg][3]
        counts.append(c)
    totals=tuple(sum(row[i] for row in counts) for i in range(4))
    summary=bytearray(mapped.read_at(layout.csaddr*F,oldcss))
    summary[:16*layout.ncg]=bytes(16*layout.ncg)
    for i,c in enumerate(counts):
        put(summary,i*16,'4i',*c)
    writes.append((layout.csaddr*F,bytes(summary[:css])))
    # Inode 3 is a full, ordinary allocated block. Keep its inode and
    # pointer unchanged. Preserve the old opaque tail at its original
    # byte offsets and zero the vacated record slots.
    table_inode=layout.inodes[3]
    require(table_inode['size']==B and len(table_inode['runs'])==1 and
            table_inode['runs'][0][1]==FRAG and not table_inode['tables'],
            'unsupported Sony inode 3 storage')
    tableoff=table_inode['runs'][0][0]*F
    table=bytearray(mapped.read_at(tableoff,B))
    marker=u32(layout.sb,0x290)
    require(marker and u32(table,0)==48136 and
            u32(table,4)==layout.ncg*52 and u32(table,8)==marker and
            12+layout.ncg*52<=B,'invalid Sony table')
    marker=marker%0xffffffff+1
    put(table,4,'II',ncg*52,marker)
    table[12+ncg*52:12+layout.ncg*52]=bytes((layout.ncg-ncg)*52)
    for cg,(nd,bitmap) in changed.items():
        off=12+cg*52
        table[off:off+52]=sony_record(table[off:off+52],bitmap,nd)
    writes.append((tableoff,bytes(table)))
    for cg in range(ncg):
        off=(cg*layout.fpg+layout.g['sblkno'])*F
        writes.append((off,sb_replacement(mapped.read_at(off,8192),layout,newg,
                    size,dsize,css,totals,marker,False)))
    sb=sb_replacement(layout.sb,layout,newg,size,dsize,css,totals,marker,True)
    writes.append((0x10000,sb))
    capacity=bytearray(raw.read_at(CAPACITY_OFFSET,512))
    put(capacity,0x28,'QQQ',*capacity_counts(sb,target_size))
    remapped=None
    moves=0
    if archive is not None:
        from .device_restore import check_bounds
        from .placement import load_plan
        free_maps={cg:changed.get(cg,layout.maps[cg][:2]) for cg in range(ncg)}
        remapped,moves=placement_for_target(placement,newg,size,modulo,free_maps=free_maps)
        check_bounds(archive,remapped,newg,size)
        files={e['path']:(None,e,None) for e in archive['entries'] if e['type']=='file'}
        load_plan(remapped,files,{archive['title_id']})
        # Reject collisions before making even the staging clone writable.
        for rel,pkg in remapped['packages'].items():
            extents=[(ptr,count*FRAG) for ptr,count in pkg['runs']]
            extents.extend((ptr,FRAG) for _,_,ptr in pkg['tables'])
            for ptr,length in extents:
                cg,local=divmod(ptr,layout.fpg)
                nd,bitmap=changed.get(cg,layout.maps[cg][:2])
                require(local+length<=nd and free_range(bitmap,local,local+length),
                        'package extent collides with retained allocation: '+rel)
    report=dict(source_bytes=raw.size,target_bytes=target_size,
                source_cg_count=layout.ncg,target_cg_count=ncg,
                final_cg_fragments=end,remapped_extents=moves,
                capacity_bytes=list(capacity_counts(sb,target_size)))
    return report,writes,bytes(capacity),remapped


def encrypted_write(fd,key,off,data):
    from cryptography.hazmat.primitives.ciphers import Cipher,algorithms,modes
    require(off%512==0 and len(data)%512==0,'unaligned encrypted metadata write')
    result=bytearray()
    for i in range(0,len(data),512):
        ctx=Cipher(algorithms.AES(key),modes.XTS(((off+i)//512).to_bytes(16,'little'))).encryptor()
        result.extend(ctx.update(data[i:i+512])+ctx.finalize())
    require(os.pwrite(fd,result,off)==len(result),'short encrypted metadata write')


def validate_write_plan(writes,size):
    """Reject an invalid metadata write plan before modifying the clone."""
    ranges=[(CAPACITY_OFFSET,CAPACITY_OFFSET+512)]
    for off,data in writes:
        require(off>=0x10000 and off%512==0 and len(data)>0 and
                len(data)%512==0 and off+len(data)<=size,
                'invalid resize metadata write bounds or alignment')
        ranges.append((off,off+len(data)))
    ranges.sort()
    require(all(a[1]<=b[0] for a,b in zip(ranges,ranges[1:])),
            'overlapping resize metadata writes')


def verify_resize_writes(raw,mapped,size,writes,capacity):
    """Read back every changed metadata byte, not only primary accounting."""
    require(raw.size==size,'resized image length mismatch')
    require(raw.read_at(CAPACITY_OFFSET,512)==capacity,
            'resized capacity sector readback mismatch')
    for off,data in writes:
        require(mapped.read_at(off,len(data))==data,
                'resized metadata readback mismatch at '+hex(off))


def shrink_image(path,master,size,archive,placement,modulo=True):
    vt.offline(path)
    with RawReader(path) as raw:
        desc=vt.describe(raw,master,empty=False)
        key=derive(raw,master)
        report,writes,capacity,remapped=plan_resize(raw,master,size,archive,placement,modulo)
    validate_write_plan(writes,size)
    print('Resizing verified staging image: '+str(report),file=sys.stderr)
    with open(path,'r+b',buffering=0) as out:
        fd=out.fileno()
        for off,data in writes:
            require(off+len(data)<=size,'resize metadata beyond target')
            encrypted_write(fd,key,off,data)
        require(os.pwrite(fd,capacity,CAPACITY_OFFSET)==512,'short capacity write')
        os.ftruncate(fd,size)
        os.fsync(fd)
    with RawReader(path) as raw:
        final=vt.describe(raw,master,empty=False)
        require(final['header_sha256']==desc['header_sha256'] and
                final['fs_id']==desc['fs_id'] and final['capacity_bytes']==report['capacity_bytes'] and
                final['allocated_inodes']==desc['allocated_inodes'],
                'resized image identity or capacity mismatch')
        mapped=Decoded(raw,key)
        verify_resize_writes(raw,mapped,size,writes,capacity)
        Layout(mapped,final).scan(set())
    return final,remapped,report
