"""Experimental relocation of a directory-only, out-of-range ps5 support tree.

Only the disposable staging clone may be modified. Never relax the ordinary
truncation audit or alter native identities of archived PS4 objects.
"""
import os
from pathlib import Path
import stat
import struct
import tempfile

from .bgft import Volume, require
from .titles import (entries, read_identity, decode_native_identity,
                     set_attrs, apply_native_inode, INODE_FREE)


def inode_number(identity):
    return struct.unpack_from('<I', decode_native_identity(identity), 24)[0]


def validate_entries(rows, archive, geometry, expected):
    limit=geometry['ncg']*geometry['ipg']
    require(rows and rows[0]['path']=='ps5', 'expected ps5 support root')
    paths={e['path'] for e in rows}
    require(len(paths)==len(rows) and all(
        e['type']=='directory' and
        (e['path']=='ps5' or e['path'].startswith('ps5/')) for e in rows),
        'support relocation requires a directory-only ps5 tree')
    require(all(e['path']=='ps5' or str(Path(e['path']).parent) in paths
                for e in rows), 'incomplete support tree')
    ids={inode_number(e['native_identity']) for e in rows}
    require(len(ids)==len(rows) and all(i>=limit for i in ids),
            'support relocation would change an in-range or shared inode')
    require(ids==set(expected),
            'out-of-range retained inodes are not exclusively the ps5 support tree')
    for e in archive['entries']:
        require(e['path'] not in paths and not e['path'].startswith('ps5/') and
                inode_number(e['native_identity']) not in ids,
                'support relocation conflicts with selected PS4 archive: '+e['path'])
    return {e['path']:e['native_identity'] for e in rows}


def inventory(root, archive, geometry, expected):
    root=Path(root)
    # Do not descend through links, special objects or ordinary files.
    def walk(path):
        require(stat.S_ISDIR(path.lstat().st_mode),
                'support relocation requires directories only: '+str(path))
        for child in sorted(path.iterdir()):
            walk(child)
    walk(root/'ps5')
    rows=entries(Volume(root), [('ps5','title')], native_required=True,
                 preserve_inode_identity=True)
    return rows,validate_entries(rows,archive,geometry,expected)


def inspect_template(image, archive, geometry, expected, fuse_bin):
    """Read-only candidate inspection; no changes to original template."""
    from . import mount as manager
    mp=Path(tempfile.mkdtemp(prefix='psstorage-support-inspect-'))
    try:
        manager.mount(str(image),str(mp),fuse_bin,profile='ps5')
        try:
            _,plan=inventory(mp,archive,geometry,expected)
            return plan
        finally:
            manager.unmount(str(mp))
    finally:
        if not manager.mounted(str(mp)) and not manager.record_path(str(mp)).exists():
            mp.rmdir()


def remove_from_clone(root, archive, geometry, plan):
    """Capture metadata and remove only verified directories, deepest first."""
    root=Path(root)
    expected={inode_number(v) for v in plan.values()}
    rows,actual=inventory(root,archive,geometry,expected)
    require(actual==plan,'support tree identity changed since inspection')
    for e in sorted(rows,key=lambda e:e['path'].count('/'),reverse=True):
        (root/e['path']).rmdir()
        require(os.getxattr(root,INODE_FREE+str(inode_number(e['native_identity'])),
                            follow_symlinks=False)==b'\x01',
                'support inode remains allocated: '+e['path'])
    return rows


def recreate(root, rows, geometry):
    """Recreate after exact PS4 restore so its reserved identities win."""
    root=Path(root)
    limit=geometry['ncg']*geometry['ipg']
    for e in sorted(rows,key=lambda e:e['path'].count('/')):
        (root/e['path']).mkdir(mode=0o700)
    report=[]
    for e in sorted(rows,key=lambda e:e['path'].count('/'),reverse=True):
        path=root/e['path']
        set_attrs(path,e)
        apply_native_inode(path,e)
        raw=read_identity(path)
        new,gen=struct.unpack_from('<II',raw,24)
        old=inode_number(e['native_identity'])
        require(3<new<limit and new!=old and gen>0,
                'recreated support inode outside target: '+e['path'])
        s=path.stat()
        require((stat.S_IMODE(s.st_mode),s.st_uid,s.st_gid,s.st_mtime_ns)==
                (e['mode'],e['uid'],e['gid'],e['mtime_ns']),
                'recreated support attributes differ: '+e['path'])
        report.append(dict(path=e['path'],old_inode=old,new_inode=new,new_generation=gen))
    return sorted(report,key=lambda e:e['path'])
