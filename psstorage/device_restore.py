"""Guarded restore to an offline whole block device.

Matching lineage: mount and restore in place.
Wrong lineage or invalid format: refuse unless explicitly forced. Prepare a
fully restored, verified host image before opening the target for writing.
Smaller-device replacement uses a verified staging-image shrink.
"""
import argparse
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys
import tempfile

from . import mount as manager, volume_template as vt
from .block import RawReader
from .bgft import require
from .extended import read_master, derive, read_aligned

CHUNK = 16*1024*1024
SPARSE_CHUNK = 1024*1024
GETSIZE = 0x80081272


def is_block_output(path):
    try:
        return stat.S_ISBLK(os.stat(path).st_mode)
    except FileNotFoundError:
        return False


def diskseq(dev):
    path = Path('/sys/dev/block')/f'{os.major(dev)}:{os.minor(dev)}'/'diskseq'
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return None


def target_snapshot(path):
    """Read-only target binding. Never infer a device from its capacity."""
    path = Path(path).resolve(strict=True)
    with RawReader(path) as r:
        s = os.fstat(r.fd)
        require(stat.S_ISBLK(s.st_mode),'target must be a block device')
        require(r.size >= 0x20000 and r.size%512==0,'invalid target size')
        return (str(path),s.st_rdev,r.size,diskseq(s.st_rdev),
                hashlib.sha256(r.read_at(0,0x10000)).hexdigest())


def check_offline(path):
    manager.check_block_write(str(path))
    rows = json.loads(manager.run('lsblk','--json','--paths','--output',
                                  'NAME,TYPE','--',str(path)))['blockdevices']
    require(len(rows)==1 and rows[0].get('type')=='disk' and not rows[0].get('children'),
            'target must be an offline whole disk without dependent devices')
    require(not any(os.path.samefile(str(path),x['source'])
                    for x in manager.status() if os.path.exists(x['source'])),
            'target is managed; unmount or close it first')


def compatible(actual, expected):
    if actual is None:
        return False
    return (actual['header_sha256']==expected['header_sha256'] and
            actual['fs_id']==expected['fs_id'] and
            all(actual['geometry'][k]==expected['geometry'][k] for k in
                ('type','byte_order','bsize','fsize','frag','ipg','fpg','iblkno',
                 'sblkno','cblkno','dblkno')))


def decide(actual, expected, size, force):
    if expected is None:
        require(actual is not None,'PS5 restore requires a valid formatted destination')
        return 'in-place'
    if compatible(actual,expected):
        return 'in-place'
    require(force,'target format or volume identity differs; use --force to replace its contents')
    require(size<=expected['geometry']['size_bytes'],
            'larger-capacity template replacement is not supported')
    return 'replace'


def check_inode_bounds(archive, geometry):
    from .titles import decode_native_identity
    for entry in archive['entries']:
        raw=decode_native_identity(entry['native_identity'])
        ino,=struct.unpack_from('<I',raw,24)
        require(ino<geometry['ncg']*geometry['ipg'],
                'required inode outside destination: '+entry['path'])


def check_bounds(archive, placement, geometry, size_frags):
    check_inode_bounds(archive,geometry)
    frag=geometry['frag']
    for rel,layout in placement['packages'].items():
        require(all(first+count*frag<=size_frags for first,count in layout['runs']) and
                all(ptr+frag<=size_frags for _,_,ptr in layout['tables']),
                'required package extent outside destination: '+rel)


def write_exact(fd,data,offset):
    while data:
        n=os.pwrite(fd,data,offset)
        if n<=0:
            raise OSError('short block device write')
        offset+=n
        data=data[n:]


def flush_device(fd):
    os.fsync(fd)
    if hasattr(os,'posix_fadvise'):
        try:
            os.posix_fadvise(fd,0,0,os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def read_device_exact(fd,length,offset,phase):
    location=f'{phase} at byte offset {offset:,} (0x{offset:x}), requested {length:,} bytes'
    try:
        data=os.pread(fd,length,offset)
    except OSError as exc:
        raise OSError(exc.errno,f'{location}: {exc.strerror}') from exc
    require(len(data)==length,f'{location}, received {len(data):,} bytes: short device readback')
    return data


def device_digest(fd,size,phase='Verify device'):
    actual=hashlib.sha256()
    for off in range(0,size,CHUNK):
        length=min(CHUNK,size-off)
        data=read_device_exact(fd,length,off,phase)
        actual.update(data)
        if off%(1024**3)==0:
            print(f'{phase} {off/1024**3:.1f}/{size/1024**3:.1f} GiB',file=sys.stderr,flush=True)
    return actual.digest()


def sparse_chunk_offsets(src,chunk):
    """Yield aligned chunks intersecting data extents, or scan if unsupported."""
    offset=0
    unsupported=(errno.EINVAL,errno.ENOTSUP,errno.ENOSYS)
    if hasattr(os,'SEEK_DATA') and hasattr(os,'SEEK_HOLE'):
        while offset<src.size:
            try:
                data=os.lseek(src.fd,offset,os.SEEK_DATA)
            except OSError as exc:
                if exc.errno==errno.ENXIO:
                    return
                if exc.errno in unsupported:
                    break
                raise
            require(offset<=data<src.size,'invalid SEEK_DATA offset')
            try:
                hole=os.lseek(src.fd,data,os.SEEK_HOLE)
            except OSError as exc:
                if exc.errno in unsupported:
                    break
                raise
            require(data<hole<=src.size,'invalid SEEK_HOLE offset')
            first=(data//chunk)*chunk
            end=min(src.size,((hole+chunk-1)//chunk)*chunk)
            yield from range(first,end,chunk)
            offset=end
    yield from range(offset,src.size,chunk)


def hash_zero_gap(digest,zero,length):
    while length:
        count=min(length,len(zero))
        digest.update(zero[:count])
        length-=count


def deploy_contents(src, fd, *, sparse_after_trim=False, verify_data_only=False):
    """Copy logical image bytes and verify the destination.

    Sparse mode assumes the caller has already discarded the target.
    It never issues discard itself or assumes skipped bytes passed verification.
    If discarded regions do not read as zero, write only the affected skipped
    chunks and verify the entire device again (unless data-only verification
    was explicitly selected).
    """
    require(not verify_data_only or sparse_after_trim,'--verify-data-only requires --sparse-after-trim')
    size=src.size
    chunk=SPARSE_CHUNK if sparse_after_trim else CHUNK
    zero=bytes(chunk) if sparse_after_trim else None
    skipped_chunks=(bytearray(b'\x01')*((size+chunk-1)//chunk)
                    if sparse_after_trim and not verify_data_only else None)
    expected=hashlib.sha256()
    written_chunks=[] if verify_data_only else None
    if verify_data_only:
        print('WARNING: data-only verification does not read or repair skipped zero regions.',
              file=sys.stderr,flush=True)
        expected.update(b'psstorage-deploy-data-v1\0'+struct.pack('<QQ',size,chunk))
    written=0
    source_read=0
    hashed=0
    next_progress=0
    offsets=sparse_chunk_offsets(src,chunk) if sparse_after_trim else range(0,size,chunk)
    for off in offsets:
        data=src.read_at(off,min(chunk,size-off))
        source_read+=len(data)
        if not verify_data_only:
            if off>hashed:
                hash_zero_gap(expected,zero,off-hashed)
            expected.update(data)
            hashed=off+len(data)
        if not sparse_after_trim or data!=zero[:len(data)]:
            write_exact(fd,data,off)
            written+=len(data)
            if skipped_chunks is not None:
                skipped_chunks[off//chunk]=0
            if verify_data_only:
                digest=hashlib.sha256(data).digest()
                written_chunks.append((off,len(data),digest))
                expected.update(struct.pack('<QQ',off,len(data))+digest)
        if off>=next_progress:
            print(f'Deploy {off/1024**3:.1f}/{size/1024**3:.1f} GiB',file=sys.stderr,flush=True)
            next_progress=(off//1024**3+1)*1024**3
    if not verify_data_only and hashed<size:
        hash_zero_gap(expected,zero,size-hashed)
    skipped=size-written
    if sparse_after_trim:
        print(f'Sparse deploy: wrote {written:,} bytes; skipped {skipped:,} zero bytes; read {source_read:,} source bytes',
              file=sys.stderr,flush=True)
    flush_device(fd)
    if verify_data_only:
        require(written_chunks,'no nonzero chunks to verify')
        checked=0
        next_progress=0
        for off,length,digest in written_chunks:
            data=read_device_exact(fd,length,off,'Verify written data')
            require(hashlib.sha256(data).digest()==digest,
                    f'written data digest mismatch at byte offset {off:,} (0x{off:x})')
            checked+=length
            if checked>=next_progress:
                print(f'Verify written data {checked/1024**3:.1f}/{written/1024**3:.1f} GiB',
                      file=sys.stderr,flush=True)
                next_progress=(checked//1024**3+1)*1024**3
        print(f'Verified {checked:,} written bytes; {skipped:,} skipped bytes unverified',
              file=sys.stderr,flush=True)
        return expected.hexdigest()
    actual=device_digest(fd,size)
    if sparse_after_trim and skipped and actual!=expected.digest():
        print('Sparse readback mismatch; checking skipped zero chunks',file=sys.stderr,flush=True)
        repaired=0
        checked=0
        next_progress=1024**3
        for index,was_skipped in enumerate(skipped_chunks):
            if not was_skipped:
                continue
            off=index*chunk
            length=min(chunk,size-off)
            zeros=zero[:length]
            data=read_device_exact(fd,length,off,'Sparse fallback read')
            if data!=zeros:
                write_exact(fd,zeros,off)
                repaired+=length
            checked+=length
            if checked>=next_progress:
                print(f'Sparse fallback: checked {checked/1024**3:.1f}/{skipped/1024**3:.1f} GiB, repaired {repaired:,} bytes',
                      file=sys.stderr,flush=True)
                next_progress+=1024**3
        if repaired:
            print(f'Sparse fallback: wrote {repaired:,} nonzero discarded bytes; verifying again',
                  file=sys.stderr,flush=True)
            flush_device(fd)
            actual=device_digest(fd,size,'Verify device after fallback')
    require(actual==expected.digest(),
            f'device readback digest mismatch: expected {expected.hexdigest()}, received {actual.hex()}')
    return expected.hexdigest()


def confirm_replacement(requested, binding, assume_yes=False):
    """Require an explicit affirmative response before destructive deployment."""
    path,_,size,_,_=binding
    print(f'WARNING: replacing ALL bytes of {path} ({size:,} bytes; {size/10**9:.2f} GB)',
          file=sys.stderr,flush=True)
    if str(requested)!=path:
        print('Requested device: '+str(requested),file=sys.stderr,flush=True)
    if assume_yes:
        print('Confirmation supplied by --yes.',file=sys.stderr,flush=True)
        return
    require(sys.stdin.isatty(),
            'interactive confirmation required; use --force --yes for unattended replacement')
    print('Type yes and press Enter to permanently replace this device [no]: ',
          end='',file=sys.stderr,flush=True)
    require(sys.stdin.readline().strip().lower()=='yes',
            'replacement cancelled; destination has not been written')


def deploy(image, requested, binding, *, assume_yes=False, sparse_after_trim=False, verify_data_only=False):
    """Destructive only after staging succeeded; verify the selected scope."""
    path,dev,size,seq,head=binding
    require(target_snapshot(requested)==binding,'target changed before replacement')
    check_offline(path)
    with RawReader(image) as src:
        source_snapshot=vt.snapshot_stat(src.fd)
        require(src.size==size,'staged image capacity differs from target')
        confirm_replacement(requested,binding,assume_yes)
        # Revalidate after the potentially long interactive pause.
        require(target_snapshot(requested)==binding,'target changed during confirmation')
        require(vt.snapshot_stat(src.fd)==source_snapshot,'source image changed during confirmation')
        check_offline(path)
        # Linux O_EXCL on a block device refuses a claimed/mounted device.
        fd=os.open(path,os.O_RDWR|os.O_EXCL|os.O_CLOEXEC)
        try:
            s=os.fstat(fd)
            actual_size=struct.unpack('=Q',fcntl.ioctl(fd,GETSIZE,bytes(8)))[0]
            require(stat.S_ISBLK(s.st_mode) and s.st_rdev==dev and
                    actual_size==size and diskseq(dev)==seq and
                    hashlib.sha256(os.pread(fd,0x10000,0)).hexdigest()==head and
                    os.stat(requested).st_rdev==dev,'target changed before destructive write')
            digest=deploy_contents(src,fd,sparse_after_trim=sparse_after_trim,verify_data_only=verify_data_only)
            require(vt.snapshot_stat(src.fd)==source_snapshot,'source image changed during deployment')
            return digest
        finally:
            os.close(fd)


def deploy_image(args):
    """Redeploy a completed, offline image without reconstructing its contents."""
    require(args.force or args.dry_run,'--force is required to deploy an image to a block device')
    require(not args.yes or args.force,'--yes requires --force')
    require(not args.verify_data_only or args.sparse_after_trim,'--verify-data-only requires --sparse-after-trim')
    image=Path(args.source).absolute()
    manager.check_state_dir()
    vt.offline(image)
    binding=target_snapshot(args.output)
    lock=manager.STATE/('.device-restore-'+str(binding[1])+'.lock')
    with manager.file_lock(lock):
        require(target_snapshot(args.output)==binding,'target changed')
        check_offline(binding[0])
        with RawReader(image) as src:
            require(src.size==binding[2],'staged image capacity differs from target')
        report=dict(source=str(image),target=binding[0],bytes=binding[2],
                    sparse_after_trim=args.sparse_after_trim,
                    verification='written-data-only' if args.verify_data_only else 'full-device')
        if args.dry_run:
            return dict(report,status='dry-run')
        digest=deploy(image,args.output,binding,assume_yes=args.yes,
                      sparse_after_trim=args.sparse_after_trim,verify_data_only=args.verify_data_only)
        report['written_data_sha256' if args.verify_data_only else 'image_sha256']=digest
        return dict(report,status='deployed-image')


def restore_device(args):
    from .titles import archives, command as title_command
    from .volume_resize import (target_geometry, placement_for_target, plan_resize,
                                RetainedInodesOutsideTarget, use_modulo_placement, Decoded)
    from .volume_capture import Layout
    # Direct restore chooses identity and placement from authoritative archives.
    # Existing experimental manual overrides remain available on managed mounts.
    require(not any(getattr(args,k,None) for k in
                    ('resume','support_source','allow_cross_volume_identity',
                     'package_identity_only','preserve_inode_identity','exact_placement','sanitize_bgft')),
            'manual identity, placement, resume and BGFT overrides require a managed mount')
    require(args.titles,'explicit title IDs required for direct drive restore')
    selected=archives(args.source,args.titles,hash_payload=False)
    ps4=[(p,m) for p,m in selected if m['title_id'].startswith('CUSA')]
    ps5=[m['title_id'] for _,m in selected if m['title_id'].startswith('PPSA')]
    require(len(ps4)<=1,'direct restore currently supports one PS4 title per operation')
    require(not args.force or ps4,'--force requires a PS4 archive with a volume template')
    assume_yes=getattr(args,'yes',False)
    require(not assume_yes or args.force,'--yes requires --force')
    sparse_after_trim=getattr(args,'sparse_after_trim',False)
    verify_data_only=getattr(args,'verify_data_only',False)
    require(not verify_data_only or sparse_after_trim,'--verify-data-only requires --sparse-after-trim')
    require(not sparse_after_trim or args.force,'--sparse-after-trim requires --force')
    modulo=getattr(args,'experiment_modulo_placement',False)
    require(not modulo or ps4,'--experiment-modulo-placement requires a PS4 archive')
    expected=None
    template=None
    placement=None
    if ps4:
        path,archive=ps4[0]
        binding=archive.get('volume_template')
        require(binding and 'placement' in archive,
                'PS4 archive lacks volume association; enrich from original source with backup --resume')
        template=path.parent/'volume-templates'/binding['id']
        _,manifest=vt.load_template(template)
        expected=manifest['volume']
        require(binding['id']==expected['header_sha256'] and
                binding['content_sha256']==manifest['content']['sha256'],
                'archive template association mismatch')
        placement=archive['placement']
        vt.check_archive(args.source,archive['title_id'],placement,expected)
    master=read_master()
    manager.check_state_dir()
    requested=args.output
    initial=target_snapshot(requested)
    if ps4:
        modulo=use_modulo_placement(expected['geometry']['size_bytes'],initial[2],modulo)
    # Serialize direct restore operations for this device. Existing mount
    # management additionally checks its registry and kernel attachments.
    lock=manager.STATE/('.device-restore-'+str(initial[1])+'.lock')
    with manager.file_lock(lock):
        require(target_snapshot(requested)==initial,'target changed')
        target=initial[0]
        check_offline(target)
        actual=None
        invalid=None
        with RawReader(target) as reader:
            try:
                actual=vt.describe(reader,master,empty=False)
            except ValueError as exc:
                invalid=str(exc)
            if ps4 and compatible(actual,expected):
                key=derive(reader,master)
                sb=read_aligned(reader,key,0x10000,8192)
                size_frags=struct.unpack_from('<q',sb,1080)[0]
                check_inode_bounds(archive,actual['geometry'])
                free_maps=None
                if modulo:
                    layout=Layout(Decoded(reader,key),actual).scan(set())
                    free_maps={cg:row[:2] for cg,row in enumerate(layout.maps)}
                in_place_plan,moves=placement_for_target(placement,actual['geometry'],size_frags,
                                                         modulo,free_maps=free_maps)
                check_bounds(archive,in_place_plan,actual['geometry'],size_frags)
        action=decide(actual,expected,initial[2],args.force)
        require(not sparse_after_trim or action=='replace',
                '--sparse-after-trim requires an incompatible target being replaced, not an in-place restore')
        report=dict(target=target,bytes=initial[2],action=action,actual=actual,
                    invalid_format=invalid,expected_header_sha256=expected['header_sha256'] if expected else None,
                    titles=[m['title_id'] for _,m in selected])
        if action=='replace':
            report['sparse_after_trim']=sparse_after_trim
            report['verification']='written-data-only' if verify_data_only else 'full-device'
        support_relocation=None
        if action=='replace' and initial[2]<expected['geometry']['size_bytes']:
            newg,frags=target_geometry(expected['geometry'],initial[2])
            check_inode_bounds(archive,newg)
            # Full retained-ownership and proposed-placement audit, read-only.
            template_image,_=vt.load_template(template)
            vt.verify(template,master)
            try:
                with RawReader(template_image) as template_raw:
                    resize_report,_,_,_=plan_resize(template_raw,master,initial[2],archive,placement,modulo)
            except RetainedInodesOutsideTarget as exc:
                # Directory-only support relocation is independent of package remapping.
                from .support_relocation import inspect_template, inode_number
                support_relocation=inspect_template(template_image,archive,newg,exc.inodes,args.fuse_bin)
                resize_report=dict(source_bytes=expected['geometry']['size_bytes'],
                                   target_bytes=initial[2],
                                   source_cg_count=expected['geometry']['ncg'],
                                   target_cg_count=newg['ncg'],
                                   final_cg_fragments=frags-(newg['ncg']-1)*newg['fpg'],
                                   remapped_extents=None,
                                   support_relocation=[dict(path=p,old_inode=inode_number(v))
                                                       for p,v in sorted(support_relocation.items())],
                                   validation='conditional: full truncation and collision-aware placement after staging cleanup')
            report['resize']=resize_report
        elif ps4 and action=='in-place':
            report['remapped_extents']=moves
        if args.dry_run:
            validation=('support tree and archive inode bounds checked; full shrink and placement audit deferred until staging cleanup'
                        if support_relocation else
                        'identity and bounds checked; resize ownership checked where applicable; allocation conflicts checked during restore')
            return dict(report,status='dry-run',validation=validation)
        mp=Path(tempfile.mkdtemp(prefix='psstorage-device-mount-'))
        try:
            if action=='replace':
                require(assume_yes or sys.stdin.isatty(),
                        'interactive confirmation required; use --force --yes for unattended replacement')
                # No target writes until the entire original-lineage image is
                # restored, read back, unmounted and identity-checked.
                host=Path(args.work_dir or ps4[0][0].parent).resolve(strict=True)
                require(host.is_dir(),'invalid host work directory')
                stage=Path(tempfile.mkdtemp(prefix='.device-restore-',dir=host))
                image=stage/'restore.img'
                try:
                    restored=vt.restore_image(template,args.source,image,mp,archive['title_id'],
                                              placement,ps5,args.fuse_bin,master,
                                              target_size=initial[2],experiment_modulo=modulo,
                                              support_relocation=support_relocation)
                    digest=deploy(image,requested,initial,assume_yes=assume_yes,
                                  sparse_after_trim=sparse_after_trim,verify_data_only=verify_data_only)
                    with RawReader(target) as reader:
                        final=vt.describe(reader,master,empty=False)
                    require(final==restored['volume'],'deployed volume metadata differs from staged image')
                    if restored.get('resize') is not None:
                        report['resize']=restored['resize']
                    if restored.get('support_relocation'):
                        report['support_relocation']=restored['support_relocation']
                    image.unlink()
                    stage.rmdir()
                    report['written_data_sha256' if verify_data_only else 'image_sha256']=digest
                    return dict(report,status='restored-device',volume=final,
                                restores=restored['restores'],
                                native_validation='required')
                except BaseException:
                    print('Replacement incomplete; staging directory retained at '+str(stage),
                          file=sys.stderr)
                    raise
            require(target_snapshot(requested)==initial,'target changed before restore')
            manager.mount(target,str(mp),args.fuse_bin,read_write=True,profile='ps5',allocator='sony')
            restores=[]
            try:
                for titles,exact in (([archive['title_id']] if ps4 else [],True),(ps5,False)):
                    if not titles:
                        continue
                    restores.append(title_command(argparse.Namespace(
                        command='restore',source=args.source,output=str(mp),titles=titles,
                        quiet=args.quiet,verbose=args.verbose,dry_run=False,readback=True,
                        resume=False,checkpoint_mib=args.checkpoint_mib,support_source=None,
                        sanitize_bgft=False,preserve_inode_identity=exact,
                        allow_cross_volume_identity=False,package_identity_only=False,
                        exact_placement=in_place_plan if exact else None)))
            finally:
                manager.unmount(str(mp))
            with RawReader(target) as reader:
                final=vt.describe(reader,master,empty=False)
            require(compatible(final,actual),'target identity changed during restore')
            return dict(report,status='restored-device',volume=final,restores=restores,
                        native_validation='required')
        finally:
            if not manager.mounted(str(mp)) and not manager.record_path(str(mp)).exists():
                mp.rmdir()
            else:
                print('Managed mount retained at '+str(mp),file=sys.stderr)
