"""Experimental original-lineage image templates.

The native empty image is the template: keep every raw byte at its original
offset, including ciphertext, allocator metadata and raw zero padding.
No formatting, rekeying, block-device writes or populated-volume cleanup.
"""
import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import sys

from .block import RawReader
from .extended import (CAPACITY_OFFSET, HEADER_MAGIC, capacity_counts,
                       capacity_replacement, decrypt_sector, derive, geometry,
                       read_aligned, read_master)
from .bgft import require, sync_dir
from .transfer import atomic

CHUNK = 1024 * 1024
ZERO = bytes(CHUNK)
SCHEMA = 1
ALGORITHM = 'sha256-indexed-nonzero-1mib-v1'


def snapshot_stat(fd):
    s = os.fstat(fd)
    require(stat.S_ISREG(s.st_mode), 'template requires an offline regular image file')
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def regular_image(path):
    require(stat.S_ISREG(path.lstat().st_mode),
            'expected regular image file (no symlink or block device)')
    return path


def offline(path):
    from . import mount
    regular_image(path)
    require(not mount.run('losetup', '-j', str(path)),
            'image has a loop attachment; close all mappings first')


def sparse_content(reader, output=None):
    """Canonical logical-content fingerprint, independent of extent layout.

    Hash size then (aligned offset, SHA256 of nonzero chunk) in ascending order.
    Skip holes if supported; dense zero chunks are equivalent to sparse holes.
    If output is provided it must be a newly created empty file.
    """
    before = snapshot_stat(reader.fd)
    size = reader.size
    require(before[2] == size, 'image size changed')
    if output is not None:
        output.truncate(size)
    digest = hashlib.sha256(b'psstorage-template-v1\0' + struct.pack('<Q', size))
    offset = 0
    chunks = 0
    nonzero_bytes = 0
    seek_data = hasattr(os, 'SEEK_DATA')
    while offset < size:
        if seek_data:
            try:
                data_offset = os.lseek(reader.fd, offset, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
                    raise
                seek_data = False
            else:
                require(offset <= data_offset < size, 'invalid SEEK_DATA offset')
                offset = (data_offset // CHUNK) * CHUNK
        length = min(CHUNK, size - offset)
        data = reader.read_at(offset, length)
        if data != ZERO[:length]:
            digest.update(struct.pack('<Q', offset))
            digest.update(hashlib.sha256(data).digest())
            chunks += 1
            nonzero_bytes += length
            if output is not None:
                output.seek(offset)
                if output.write(data) != length:
                    raise OSError('short template image write')
        offset += length
    require(snapshot_stat(reader.fd) == before, 'image changed during read')
    if output is not None:
        output.flush()
        os.fsync(output.fileno())
    return {'algorithm': ALGORITHM, 'sha256': digest.hexdigest(),
            'bytes': size, 'nonzero_chunks': chunks,
            'nonzero_chunk_bytes': nonzero_bytes}


def describe(reader, master, *, empty=True):
    """Strict checks for the currently observed native empty layout.

    Allocation counts are a gate, not a full structural audit or proof of
    provenance. The operator must supply a clean native empty baseline.
    """
    raw = reader.read_at(0, 512)
    header = decrypt_sector(master, raw, 0)
    require(header[:16] == HEADER_MAGIC and header[16:20] == b'\x01\0\0\0',
            'unsupported Sony header')
    require(hashlib.sha256(header[:0x1e0]).digest() == header[0x1e0:],
            'Sony header checksum mismatch')
    require(reader.read_at(0x8000, 512) == raw,
            'Sony redundant header mismatch')
    key = derive(reader, master)
    sb = read_aligned(reader, key, 0x10000, 8192)
    fs = geometry(sb, reader.size)
    counts = capacity_counts(sb, reader.size)
    raw_capacity = reader.read_at(CAPACITY_OFFSET, 512)
    require(capacity_replacement(raw_capacity, counts) == raw_capacity,
            'Sony capacity record does not match clean superblock')
    ndir, nbfree, nifree, nffree = struct.unpack_from('<4q', sb, 0x3f0)
    allocated = fs['ncg'] * fs['ipg'] - nifree
    require(0 <= nifree <= fs['ncg'] * fs['ipg'] and ndir >= 0,
            'invalid inode accounting')
    if empty:
        require(allocated == 12 and ndir == 8,
                'not the observed native empty baseline (12 allocated inodes, 8 directories)')
    return {'geometry': fs, 'fs_id': list(struct.unpack_from('<II', sb, 0x90)),
            'header_sha256': hashlib.sha256(raw).hexdigest(),
            'allocated_inodes': allocated, 'directories': ndir,
            'capacity_bytes': list(counts)}


def copy_checked(reader, destination, expected=None):
    """Exclusive creation, durable copy, independent logical readback."""
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as out:
            content = sparse_content(reader, out)
        require(expected is None or content == expected, 'template content mismatch')
        with RawReader(destination) as copied:
            require(sparse_content(copied) == content, 'template clone readback mismatch')
        sync_dir(destination.parent)
        return content
    except BaseException:
        destination.unlink()
        raise


def capture(source, output, master):
    source = Path(source).absolute()
    output = Path(output).absolute()
    offline(source)
    # Never replace an existing directory, even if empty.
    output.mkdir(mode=0o700)
    image = output / 'volume.img'
    try:
        with RawReader(source) as reader:
            before = snapshot_stat(reader.fd)
            desc = describe(reader, master)
            print('Capturing original encrypted template; preserving sparse offsets.', file=sys.stderr)
            content = copy_checked(reader, image)
            require(snapshot_stat(reader.fd) == before, 'source changed during capture')
        with RawReader(image) as copied:
            require(describe(copied, master) == desc, 'template identity readback mismatch')
        image.chmod(0o400)
        manifest = {'schema': SCHEMA, 'kind': 'native-empty-volume',
                    'volume': desc, 'content': content}
        atomic(output / 'manifest.json', manifest)
        sync_dir(output.parent)
        return {'status': 'captured', 'template': str(output), **manifest}
    except BaseException:
        (output / 'manifest.json').unlink(missing_ok=True)
        image.unlink(missing_ok=True)
        output.rmdir()
        raise


def load_template(source):
    root = Path(source).absolute()
    require(stat.S_ISDIR(root.lstat().st_mode), 'expected template directory')
    require({p.name for p in root.iterdir()} == {'manifest.json', 'volume.img'},
            'incomplete or unexpected template inventory')
    manifest_path = regular_image(root / 'manifest.json')
    manifest = json.loads(manifest_path.read_text())
    require(manifest.get('schema') == SCHEMA and manifest.get('kind') in ('native-empty-volume', 'native-stripped-volume'),
            'unsupported template manifest')
    require(manifest['content']['algorithm'] == ALGORITHM, 'unsupported template fingerprint')
    image = regular_image(root / 'volume.img')
    offline(image)
    return image, manifest


def verify(source, master):
    image, manifest = load_template(source)
    with RawReader(image) as reader:
        require(describe(reader, master, empty=manifest['kind']=='native-empty-volume') == manifest['volume'], 'template identity mismatch')
        require(sparse_content(reader) == manifest['content'], 'template content mismatch')
    return {'status': 'verified', **manifest}


def instantiate(source, output, master):
    image, manifest = load_template(source)
    output = Path(output).absolute()
    with RawReader(image) as reader:
        before = snapshot_stat(reader.fd)
        require(describe(reader, master, empty=manifest['kind']=='native-empty-volume') == manifest['volume'], 'template identity mismatch')
        print('Instantiating and verifying encrypted image clone.', file=sys.stderr)
        content = copy_checked(reader, output, manifest['content'])
        try:
            require(snapshot_stat(reader.fd) == before, 'template changed during clone')
            with RawReader(output) as copied:
                require(describe(copied, master, empty=manifest['kind']=='native-empty-volume') == manifest['volume'], 'clone identity mismatch')
        except BaseException:
            output.unlink()
            raise
    return {'status': 'instantiated', 'image': str(output),
            'volume': manifest['volume'], 'content': content}


def check_archive(source, title, placement, volume):
    """Reject obviously incompatible PS4 archives before creating a clone."""
    from .titles import archives, decode_native_identity
    from .placement import load_plan
    rows = archives(source, [title], hash_payload=False)
    _, manifest = rows[0]
    fs = volume['geometry']
    prefix = struct.pack('<6I', *volume['fs_id'], fs['ipg'], fs['fpg'],
                         fs['fsize'], fs['iblkno'])
    files = {}
    for entry in manifest['entries']:
        identity = decode_native_identity(entry['native_identity'])
        require(identity[:24] == prefix, 'archive differs from template identity: ' + entry['path'])
        if entry['type'] == 'file':
            files[entry['path']] = (None, entry, None)
    load_plan(placement, files, {title})


def restore_image(template, source, output, mountpoint, title, placement, ps5_titles,
                  fuse_bin, master, *, target_size=None, experiment_modulo=False,
                  support_relocation=None):
    """One exact PS4 title followed by optional portable PS5 titles.

    Keep any failed work image for diagnosis. A failed restore never returns
    a success report. No attempt to resume or write the physical device.
    """
    from . import mount as manager
    from .titles import archives, command as title_command
    require(title.startswith('CUSA'), 'one PS4 CUSA title is required')
    require(all(t.startswith('PPSA') for t in ps5_titles) and
            len(set(ps5_titles)) == len(ps5_titles), 'PS5 titles must be unique PPSA IDs')
    archive_path, archive = archives(source,[title],hash_payload=False)[0]
    binding = archive.get('volume_template')
    if template is None:
        require(binding is not None,'legacy archive requires --template')
        template = archive_path.parent/'volume-templates'/binding['id']
    if placement is None:
        require('placement' in archive,'legacy archive requires --placement')
        placement = archive['placement']
    _, manifest = load_template(template)
    if binding is not None:
        require(binding['id']==manifest['volume']['header_sha256'] and
                binding['content_sha256']==manifest['content']['sha256'],
                'archive template association mismatch')
        selected_plan = placement if isinstance(placement,dict) else json.loads(Path(placement).read_text())
        require(selected_plan==archive['placement'],'explicit placement differs from archive')
    check_archive(source, title, placement, manifest['volume'])
    if ps5_titles:
        archives(source, ps5_titles, hash_payload=False)
    output = Path(output).absolute()
    mountpoint = Path(mountpoint).resolve(strict=True)
    require(mountpoint.is_dir() and not any(mountpoint.iterdir()),
            'mountpoint must be an existing empty directory')
    # The manager will reject active/stacked mounts as well.
    manager.check_state_dir()
    clone = instantiate(template, output, master)
    resize_report=None
    support_rows=[]
    support_report=[]
    if support_relocation:
        from .support_relocation import remove_from_clone
        from .volume_resize import target_geometry
        require(target_size is not None and
                target_size<clone['volume']['geometry']['size_bytes'],
                'support relocation requires smaller-capacity shrink')
        newg,_=target_geometry(clone['volume']['geometry'],target_size)
        manager.mount(str(output),str(mountpoint),fuse_bin,
                      read_write=True,profile='ps5',allocator='sony')
        try:
            support_rows=remove_from_clone(mountpoint,archive,newg,support_relocation)
        finally:
            manager.unmount(str(mountpoint))
    if target_size is not None and target_size!=clone['volume']['geometry']['size_bytes']:
        from .volume_resize import shrink_image, use_modulo_placement
        if not isinstance(placement,dict):
            placement=json.loads(Path(placement).read_text())
        modulo=use_modulo_placement(clone['volume']['geometry']['size_bytes'],target_size,experiment_modulo)
        final,placement,resize_report=shrink_image(output,master,target_size,archive,placement,modulo)
        clone['volume']=final

    def restore_batch(titles, exact):
        return title_command(argparse.Namespace(
            command='restore', source=source, output=str(mountpoint),
            titles=titles, quiet=False, verbose=False, dry_run=False,
            readback=True, resume=False, checkpoint_mib=256, support_source=None,
            sanitize_bgft=False, preserve_inode_identity=exact,
            allow_cross_volume_identity=False, package_identity_only=False,
            exact_placement=placement if exact else None))

    reports = []
    try:
        # Existing manager obtains the same master key from the environment
        # or its hidden prompt. Do not persist the key or alter environment.
        manager.mount(str(output), str(mountpoint), fuse_bin,
                      read_write=True, profile='ps5', allocator='sony')
        try:
            reports.append(restore_batch([title], True))
            if support_rows:
                from .support_relocation import recreate
                support_report=recreate(mountpoint,support_rows,clone['volume']['geometry'])
            if ps5_titles:
                reports.append(restore_batch(ps5_titles, False))
        finally:
            manager.unmount(str(mountpoint))
        with RawReader(output) as reader:
            final = describe(reader, master, empty=False)
        require(all(final[k] == clone['volume'][k] for k in
                    ('geometry', 'fs_id', 'header_sha256')), 'restored volume identity changed')
    except BaseException as exc:
        print('Incomplete work image retained; do not deploy: ' + str(output), file=sys.stderr)
        raise
    return {'status': 'restored-image', 'image': str(output),
            'volume': final, 'restores': reports, 'resize':resize_report,
            'support_relocation':support_report, 'native_validation': 'required'}


def add_parser(sub):
    parser = sub.add_parser('template', help='experimental native empty volume templates')
    ops = parser.add_subparsers(dest='template_op', required=True)
    a = ops.add_parser('capture', help='capture a clean native empty encrypted image')
    a.add_argument('--source', required=True)
    a.add_argument('--output', required=True, help='new template directory')
    a = ops.add_parser('verify', help='verify template identity and all logical bytes')
    a.add_argument('--source', required=True)
    a = ops.add_parser('instantiate', help='clone a template to a new sparse image')
    a.add_argument('--source', required=True)
    a.add_argument('--output', required=True)
    a = ops.add_parser('restore', help='instantiate, mount and restore one PS4 title plus optional PS5 titles')
    a.add_argument('--template', help='override template directory for legacy archives')
    a.add_argument('--source', required=True, help='title archive library')
    a.add_argument('--output', required=True, help='new regular image file')
    a.add_argument('--mountpoint', required=True, help='existing empty directory')
    a.add_argument('--placement', help='override placement plan for legacy archives')
    a.add_argument('--fuse-bin')
    a.add_argument('--ps5', nargs='+', default=[], metavar='PPSA')
    a.add_argument('title', help='one CUSA title')


def command(args):
    master = read_master()
    if args.template_op == 'capture':
        return capture(args.source, args.output, master)
    if args.template_op == 'verify':
        return verify(args.source, master)
    if args.template_op == 'instantiate':
        return instantiate(args.source, args.output, master)
    return restore_image(args.template, args.source, args.output, args.mountpoint,
                         args.title, args.placement, args.ps5, args.fuse_bin, master)
