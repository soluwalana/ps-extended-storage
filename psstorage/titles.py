"""File-level SonyUFS title archives; packages remain opaque.

All mutating commands require exclusive access to offline storage.
The CLI holds the mount manager lock for the duration of the operation.
"""
import base64
import errno
import struct
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

from .progress import Progress, amount
from .transfer import Journal, DEFAULT_INTERVAL, fingerprint, identity

from .bgft import (Volume, PDB, TITLE, CONTENT, TASK_ID, TASK, TASK_REF,
                   REF_FIELD, task_owner, task_records, require, sync_dir, MAX_PDB)

CHUNK = 16 * 1024 * 1024
SCHEMA = 1
LIBRARY_SCHEMA = 2
NATIVE_INODE = 'user.psstorage.inode-v1'
NATIVE_INODE_V2 = 'user.psstorage.inode-v2'
PACKAGE_HINT = 'user.psstorage.package-v1'
NATIVE_DIRENT = 'user.psstorage.dirent-v1.'
NATIVE_FIELDS = ('native_inode', 'native_dirent')
NATIVE_IDENTITY = 'user.psstorage.identity-v1'
CREATE_IDENTITY = 'user.psstorage.create-identity-v1'
CREATE_PS4_PACKAGE = 'user.psstorage.create-ps4-package-v1'
INODE_FREE = 'user.psstorage.inode-free-v1.'
ARCHIVE_NATIVE_FIELDS = (*NATIVE_FIELDS, 'native_identity')
PS4_SUPPORT_DIRS = ('ps5', 'system_data/temp', 'system_data/temp/move',
                    'system_data/temp/move/playgo')
ROOTS = tuple(prefix + suffix for prefix in ('', 'ps5/') for suffix in (
    'user/app', 'user/patch', 'user/addcont', 'user/addcont_nest',
    'user/appmeta', 'system_data/playgo', 'system_data/priv/appmeta',
    'user/playgo/app'))
APP_ROOTS = ('user/app', 'ps5/user/app')
TASK_ROOTS = (TASK, 'ps5/' + TASK)


def rel_owner(rel):
    for root in ROOTS:
        if rel.startswith(root + '/'):
            component = rel[len(root)+1:].split('/')[0]
            if TITLE.fullmatch(component):
                return component
            m = CONTENT.fullmatch(component)
            if m:
                return m[1]
    return None


def task_root(rel):
    for root in TASK_ROOTS:
        if rel.startswith(root + '/'):
            component = rel[len(root)+1:].split('/')[0]
            if TASK_ID.fullmatch(component):
                return root + '/' + component
    return None


def app_payload(v, root):
    return any(p.lower().endswith(('.pkg', '.pfs')) for p in v.files(root))


def read_small(v, rel):
    return v.original(rel).raw


def discover(root):
    v = Volume(root)
    titles = {}
    warnings = []
    orphan_tasks, unresolved_tasks = [], []
    task_names, base_content = {}, {}
    for parent in APP_ROOTS:
        for rel in v.children(parent):
            title = rel_owner(rel)
            if not title or not v.path(rel).is_dir():
                warnings.append('unassociated: ' + rel)
                continue
            if not app_payload(v, rel):
                warnings.append('no application payload: ' + rel)
                continue
            require(title not in titles, 'duplicate application title: ' + title)
            titles[title] = {'title_id': title, 'platform': 'PS4' if title.startswith('CUSA') else 'PS5',
                             'display_name': None, 'content_ids': [], 'roots': [],
                             'transfer_tasks': [], 'total_bytes': 0, 'warnings': []}
    for parent in ROOTS:
        for rel in v.children(parent):
            title = rel_owner(rel)
            if title not in titles:
                warnings.append('unassociated: ' + rel)
                continue
            require(v.path(rel).is_dir(), 'expected title directory: ' + rel)
            row = titles[title]
            row['roots'].append(rel)
            m = CONTENT.fullmatch(rel.rsplit('/', 1)[1])
            if m:
                row['content_ids'].append(m[0])
                if parent in ('user/playgo/app','ps5/user/playgo/app'):
                    base_content.setdefault(title,set()).add(m[0])
            row['total_bytes'] += sum(v.path(p).stat().st_size for p in v.files(rel))
    for parent in TASK_ROOTS:
        for rel in v.children(parent):
            try:
                require(task_root(rel) == rel, 'unrecognized task ID')
                paths, records, (owner,content) = task_records(v,rel)
            except (ValueError, OSError) as exc:
                warnings.append(f'unassociated task {rel}: {exc}')
                unresolved_tasks.append(rel)
                continue
            if owner not in titles:
                warnings.append('orphan task: ' + rel)
                orphan_tasks.append({'path':rel,'title_id':owner,'content_id':content})
                continue
            row = titles[owner]
            row['transfer_tasks'].append(rel)
            row['content_ids'].append(content)
            row['total_bytes'] += sum(v.path(p).stat().st_size for p in paths)
            for record in reversed(records):
                names = record.values(0x69)
                if len(names)==1:
                    name = names[0].decode('utf-8',errors='replace').strip('\0 \t\r\n')
                    if name:
                        task_names.setdefault(owner,{}).setdefault(content,[]).append(name)
                        break
    # PS5 application PDBs use a different field namespace from PS4.
    # Prefer the base application's d1, then d0; never use DLC display names.
    for row in titles.values():
        ps5 = row['platform'] == 'PS5'
        content_key, name_key = (0xf4241, 0xf424d) if ps5 else (0x74, 0x69)
        app_dir = ('ps5/' if ps5 else '') + 'user/app/' + row['title_id']
        names_by_path = {}
        ps4_candidates = []
        base_ids = base_content.setdefault(row['title_id'],set())
        for root in row['roots']:
            for p in v.files(root):
                if p.rsplit('/', 1)[1] not in ('d0.pdb', 'd1.pdb'):
                    continue
                raw = read_small(v, p)
                if not raw:
                    continue
                try:
                    parsed = PDB.parse(raw)
                    valid_identity = False
                    matched = set()
                    for content in parsed.values(content_key):
                        value = content.decode('ascii')
                        m = CONTENT.fullmatch(value)
                        if m and m[1] == row['title_id']:
                            row['content_ids'].append(value)
                            valid_identity = True
                            matched.add(value)
                    if p.startswith(app_dir+'/'):
                        base_ids.update(matched)
                    names = parsed.values(name_key)
                    if len(names) == 1:
                        name = names[0].decode('utf-8', errors='replace').strip()
                        if ps5:
                            if p in (app_dir + '/d0.pdb', app_dir + '/d1.pdb'):
                                if valid_identity and name:
                                    names_by_path[p] = name
                                elif not valid_identity:
                                    row['warnings'].append(f'{p}: missing or mismatched PS5 content identity')
                        elif name and matched and (p.startswith(app_dir+'/') or p.startswith('user/playgo/app/')):
                            ps4_candidates.append((p,matched,name))
                except (ValueError, UnicodeError) as exc:
                    row['warnings'].append(f'{p}: {exc}')
        fallback = next((names[-1] for content,names in sorted(
            task_names.get(row['title_id'],{}).items()) if content in base_ids),None)
        if ps5:
            row['display_name'] = (names_by_path.get(app_dir + '/d1.pdb')
                                   or names_by_path.get(app_dir + '/d0.pdb')
                                   or fallback)
        else:
            candidates = sorted(ps4_candidates,key=lambda x:(
                not x[0].startswith(app_dir+'/'),not x[0].endswith('/d1.pdb'),x[0]))
            row['display_name'] = next((name for _,ids,name in candidates if ids & base_ids),fallback)
        row['roots'].sort()
        row['transfer_tasks'].sort()
        row['content_ids'] = sorted(set(row['content_ids']))
        row['patch'] = any('/patch/' in p for p in row['roots'])
        row['dlc'] = any('/addcont' in p for p in row['roots'])
    return {'titles': [titles[k] for k in sorted(titles)], 'warnings': sorted(set(warnings)),
            'orphan_tasks': sorted(orphan_tasks,key=lambda x:x['path']),
            'unresolved_tasks': sorted(set(unresolved_tasks))}


def package_entry(e):
    return e['type'] == 'file' and e['path'].lower().endswith(('.pkg', '.pfs'))


def decode_native_inode(encoded):
    raw = base64.b64decode(encoded, validate=True)
    require(len(raw) in (40, 48), 'invalid Sony inode metadata length')
    require(struct.unpack_from('<I', raw, 24)[0] < 1_000_000_000 and
            struct.unpack_from('<I', raw, 36)[0] < 1_000_000_000,
            'invalid Sony inode timestamp')
    return raw


def read_native_attrs(path, entry, *, required=False):
    """Read synthetic metadata explicitly; it is not an on-disk xattr."""
    unavailable = (errno.ENODATA, errno.ENOTSUP, errno.ENOSYS)
    try:
        raw = os.getxattr(path, NATIVE_INODE_V2, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in unavailable:
            raise
        require(not required, 'Sony inode v2 metadata API unavailable; upgrade driver and mount with --profile ps5')
        try:
            raw = os.getxattr(path, NATIVE_INODE, follow_symlinks=False)
        except OSError as legacy:
            if legacy.errno not in unavailable:
                raise
            return {}
    if required:
        require(len(raw) == 48, 'Sony inode v2 metadata must include modrev')
    encoded = base64.b64encode(raw).decode('ascii')
    decode_native_inode(encoded)
    result = {'native_inode': encoded}
    if package_entry(entry):
        dtype = os.getxattr(path.parent, NATIVE_DIRENT + path.name, follow_symlinks=False)
        require(dtype in (b'\x08', b'\x88'), 'unsupported Sony package dirent type: ' + entry['path'])
        result['native_dirent'] = dtype[0]
    return result


def native_inode_name(raw):
    return NATIVE_INODE_V2 if len(raw) == 48 else NATIVE_INODE


def apply_native_inode(path, entry):
    if 'native_inode' in entry:
        raw = decode_native_inode(entry['native_inode'])
        os.setxattr(path, native_inode_name(raw), raw, follow_symlinks=False)


def sony_ps4_payload(entry):
    if not package_entry(entry) or 'native_inode' not in entry:
        return False
    flags, = struct.unpack_from('<I', decode_native_inode(entry['native_inode']))
    return flags & 0x60000000 == 0x60000000


@contextmanager
def package_creation(path, entry, allocator, exact):
    if exact or allocator != 'sony' or not sony_ps4_payload(entry) or os.path.lexists(path):
        yield
        return
    os.setxattr(path.parent, CREATE_PS4_PACKAGE, os.fsencode(path.name), follow_symlinks=False)
    try:
        yield
    finally:
        os.setxattr(path.parent, CREATE_PS4_PACKAGE, b'', follow_symlinks=False)


def sony_ps5_payload(entry):
    # Small split-package descriptors do not merit a fresh 128 MiB region.
    return (package_entry(entry) and entry['path'].startswith('ps5/') and
            entry.get('size', 0) >= 128 * 1024**2)


def prepare_payload(path, entry, allocator, placement=None):
    apply_native_inode(path, entry)
    if placement is not None:
        from .placement import XATTR
        require(path.stat().st_size == 0, 'exact placement requires an empty package')
        os.setxattr(path, XATTR, placement, follow_symlinks=False)
    if allocator == 'sony' and sony_ps5_payload(entry):
        os.setxattr(path, PACKAGE_HINT, b'\x05', follow_symlinks=False)


def apply_native_dirent(path, entry):
    if 'native_dirent' in entry:
        os.setxattr(path.parent, NATIVE_DIRENT + path.name,
                    bytes([entry['native_dirent']]), follow_symlinks=False)


def decode_native_identity(encoded):
    require(isinstance(encoded, str), 'invalid native inode identity')
    raw = base64.b64decode(encoded, validate=True)
    require(len(raw) == 32, 'invalid native inode identity length')
    _, _, ipg, fpg, fsize, iblkno, number, generation = struct.unpack('<8I', raw)
    require(ipg > 0 and fpg > 0 and fsize > 0 and iblkno > 0 and
            number > 3 and generation > 0, 'invalid native inode identity')
    return raw


def read_identity(path):
    return os.getxattr(path, NATIVE_IDENTITY, follow_symlinks=False)


def verify_identity(path, entry):
    expected = decode_native_identity(entry['native_identity'])
    require(read_identity(path) == expected, 'native inode identity mismatch: ' + entry['path'])


def rebind_identity(entry, destination):
    """Return a restore-only copy; retain geometry, inode and generation."""
    raw = decode_native_identity(entry['native_identity'])
    require(len(destination) == 32, 'invalid destination filesystem identity')
    require(raw[8:24] == destination[8:24],
            'filesystem geometry differs: ' + entry['path'])
    return {**entry, 'native_identity': base64.b64encode(
        destination[:8] + raw[8:]).decode('ascii')}


def package_identity_paths(files):
    """Select package inodes and every alias of their canonical hardlinks."""
    owners = {e.get('hardlink_to', rel) for rel, (_, e, _) in files.items()
              if package_entry(e)}
    return {rel for rel, (_, e, _) in files.items()
            if e.get('hardlink_to', rel) in owners}


def identity_preflight(v, dirs, files):
    """Check the entire plan before any directory or payload is created."""
    root = read_identity(v.root)
    require(len(root) == 32, 'invalid destination filesystem identity')
    planned = {**dirs, **{rel: e for rel, (_, e, _) in files.items()}}
    owners = {}
    for rel, e in planned.items():
        require('native_identity' in e,
                'archive lacks native identity: ' + rel +
                '; back up again from the original Sony-written image with --preserve-inode-identity --resume')
        raw = decode_native_identity(e['native_identity'])
        require(raw[:24] == root[:24], 'filesystem identity or geometry differs: ' + rel)
        number, generation = struct.unpack_from('<II', raw, 24)
        canonical = e.get('hardlink_to', rel)
        if canonical != rel:
            require(canonical in planned and planned[canonical].get('native_identity') == e['native_identity'],
                    'hardlink native identity differs: ' + rel)
        require(number not in owners or owners[number] == canonical,
                'multiple objects request inode ' + str(number) + ': ' + rel)
        owners[number] = canonical
        existing = v.path(rel, missing=True)
        if existing is not None:
            verify_identity(existing, e)
        elif canonical == rel:
            free = os.getxattr(v.root, INODE_FREE + str(number), follow_symlinks=False)
            require(free == b'\x01', 'requested inode already allocated: ' + str(number) + ' for ' + rel)


@contextmanager
def exact_creation(path, entry, enabled):
    # The synthetic xattr is a root-only, one-shot request bound to the
    # parent and basename. It never becomes an on-disk extended attribute.
    if not enabled or os.path.lexists(path):
        yield
        return
    raw = decode_native_identity(entry['native_identity'])
    os.setxattr(path.parent, CREATE_IDENTITY, raw + os.fsencode(path.name), follow_symlinks=False)
    try:
        yield
        verify_identity(path, entry)
    finally:
        os.setxattr(path.parent, CREATE_IDENTITY, b'', follow_symlinks=False)


def support_entries(v, *, native_required=False, preserve_inode_identity=False):
    roots = []
    for rel in PS4_SUPPORT_DIRS:
        p = v.path(rel, missing=True)
        if p is not None:
            require(p.is_dir(), 'expected support directory: ' + rel)
            roots.append((rel, 'parent'))
    return entries(v, roots, native_required=native_required,
                   preserve_inode_identity=preserve_inode_identity)


def entries(v, roots, *, native_required=False, preserve_inode_identity=False):
    result = {}
    hardlinks = {}
    def walk(rel, role):
        p = v.path(rel)
        s = p.lstat()
        typ = 'directory' if stat.S_ISDIR(s.st_mode) else 'file'
        xattrs = {}
        try:
            for name in sorted(os.listxattr(p, follow_symlinks=False)):
                xattrs[name] = base64.b64encode(os.getxattr(p, name, follow_symlinks=False)).decode()
        except OSError as exc:
            # Distinguish unsupported from permission or I/O failure.
            import errno
            if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            xattrs = None
        entry = {'path': rel, 'type': typ, 'role': role, 'mode': stat.S_IMODE(s.st_mode),
                 'uid': s.st_uid, 'gid': s.st_gid, 'mtime_ns': s.st_mtime_ns,
                 'atime_ns': s.st_atime_ns, 'xattrs': xattrs}
        if typ == 'file':
            entry['size'] = s.st_size
            if s.st_nlink > 1:
                group = hardlinks.setdefault(s.st_ino, [])
                if group:
                    entry['hardlink_to'] = group[0]
                group.append(rel)
        entry.update(read_native_attrs(p, entry, required=native_required))
        if preserve_inode_identity:
            entry['native_identity'] = base64.b64encode(read_identity(p)).decode('ascii')
            decode_native_identity(entry['native_identity'])
        require(rel not in result, 'duplicate inventory path: ' + rel)
        result[rel] = entry
        if typ == 'directory' and role != 'parent':
            for child in v.children(rel):
                walk(child, role)
    for root, role in sorted(roots):
        for ancestor in reversed(Path(root).parents):
            if str(ancestor) != '.' and str(ancestor) not in result:
                walk(str(ancestor), 'parent')
        if root not in result:
            walk(root, role)
        else:
            require(role == 'parent' and result[root]['role'] == 'parent',
                    'duplicate inventory root: ' + root)
    return list(result.values())


def hash_file(path, *, progress=None, label=None, action='hash'):
    h = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
        before = os.fstat(f.fileno())
        require(stat.S_ISREG(before.st_mode), 'not a regular file: ' + str(path))
        if progress:
            progress.start_file(action, label or path, before.st_size)
        while data := f.read(CHUNK):
            h.update(data)
            if progress:
                progress.advance(len(data))
        after = os.fstat(f.fileno())
        require((before.st_size, before.st_mtime_ns, before.st_ino) ==
                (after.st_size, after.st_mtime_ns, after.st_ino), 'file changed: ' + str(path))
    if progress:
        progress.finish_file()
    return h.hexdigest()


def copy_file(source, dest, expected=None, raw=None, *, progress=None, label=None,
              readback=True, journal=None, size=None, sync=None, prepare=None):
    """Hash and fsync a copy, optionally verifying destination bytes by readback."""
    if journal is not None:
        require(not readback and label is not None and size is not None,
                'checkpoint copy requires explicit size and key')
        return journal.copy(source, dest, label, size, expected, raw,
                            progress=progress, sync=sync, chunk=CHUNK, prepare=prepare)
    h = hashlib.sha256()
    with dest.open('xb') as out:
        if raw is not None:
            if progress:
                progress.start_file('copy', label or source, len(raw))
            require(out.write(raw) == len(raw), 'short destination write')
            h.update(raw)
            if progress:
                progress.advance(len(raw))
        else:
            with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as inp:
                before = os.fstat(inp.fileno())
                require(stat.S_ISREG(before.st_mode), 'source is not a regular file')
                if progress:
                    progress.start_file('copy', label or source, before.st_size)
                while data := inp.read(CHUNK):
                    require(out.write(data) == len(data), 'short destination write')
                    h.update(data)
                    if progress:
                        progress.advance(len(data))
                after = os.fstat(inp.fileno())
                require((before.st_ino, before.st_size, before.st_mtime_ns) ==
                        (after.st_ino, after.st_size, after.st_mtime_ns), 'source changed during copy')
        if progress:
            progress.finish_file()
            if progress.verbose or progress.file_total >= 64 * 1024**2:
                progress.log(f'flush {label or dest}')
        out.flush()
        os.fsync(out.fileno())
    digest = h.hexdigest()
    require(expected is None or digest == expected, 'source hash mismatch: ' + str(source))
    if readback:
        require(hash_file(dest, progress=progress, label=label, action='readback') == digest,
                'readback hash mismatch: ' + str(dest))
    return digest


def atomic_json(path, obj):
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def index_manifest(path):
    """Read only the published title manifest, not package payloads."""
    require(path.is_dir() and not path.is_symlink(), 'invalid title archive: ' + path.name)
    require({p.name for p in path.iterdir()} == {'manifest.json', 'filesystem'},
            'unexpected title archive inventory: ' + path.name)
    v = Volume(path)
    manifest = json.loads(v.path('manifest.json').read_text())
    require(manifest['schema_version'] == SCHEMA and manifest['complete'] is True and
            manifest['title_id'] == path.name and TITLE.fullmatch(path.name),
            'invalid/incomplete title manifest: ' + path.name)
    require(v.path('filesystem').is_dir(), 'missing archive filesystem: ' + path.name)
    name = manifest.get('display_name')
    require(name is None or isinstance(name, str), 'invalid display name: ' + path.name)
    return manifest


def update_library(out):
    # The index is advisory; title manifests remain schema 1 and authoritative.
    grouped = {}
    for p in sorted(out.iterdir()):
        if not TITLE.fullmatch(p.name):
            continue
        m = index_manifest(p)
        name = (m.get('display_name') or '').strip() or p.name
        grouped.setdefault(name, []).append(p.name)
    index = {'schema_version': LIBRARY_SCHEMA,
             'titles': {name: sorted(grouped[name])
                        for name in sorted(grouped, key=lambda n: (n.casefold(), n))}}
    atomic_json(out / 'library.json', index)
    return index


def legacy_library(out):
    p = out / 'library.json'
    if not p.exists():
        return False
    require(p.is_file() and not p.is_symlink(), 'invalid library index')
    data = json.loads(p.read_text())
    return (data.get('schema_version') == 1 and isinstance(data.get('titles'), list)
            and all(isinstance(t, str) and TITLE.fullmatch(t) for t in data['titles']))


def migrate_library(out, plans):
    # This is an index migration, not a new archive verification. Check the
    # current inventory against the published manifest without hashing payloads.
    for row, es in plans:
        title = row['title_id']
        m = index_manifest(out / title)
        require([stable_entry(e) for e in es] ==
                [stable_entry(e) for e in m['entries']],
                'resume inventory differs from source: ' + title)
    update_library(out)
    return {'status': 'index-updated', 'verification': 'not-repeated',
            'titles': [{'title_id': row['title_id'], 'status': 'index-only'}
                       for row, _ in plans]}


def select(rows, titles):
    by_id = {r['title_id']: r for r in rows}
    ids = sorted(set(titles)) if titles else sorted(by_id)
    require(ids and all(TITLE.fullmatch(t) and t in by_id for t in ids),
            'requested title not found (or no titles)')
    return [by_id[t] for t in ids]


def separate(a, b):
    require(a != b and a not in b.parents and b not in a.parents,
            'source and destination must not overlap')


def safe_host_dir(path, create=False):
    p = Path(path).absolute()
    if create:
        p.mkdir(parents=True, exist_ok=True)
    require(p.is_dir() and not p.is_symlink(), 'expected host directory: ' + str(p))
    return p.resolve(strict=True)


def stable_entry(e):
    return {k: val for k, val in e.items() if k not in ('sha256', 'atime_ns')}


def check_resume(v, path, title, es, *, progress=None, association=None):
    """Reuse only a complete, verified archive matching the current source."""
    manifest = verify_archive(path, expected_title=title, progress=progress)
    # Legacy archives can be enriched only after verifying their original
    # inventory and full source hashes. Never overwrite existing native evidence.
    def old_fields(entry):
        return {k:v for k,v in stable_entry(entry).items() if k not in ARCHIVE_NATIVE_FIELDS}
    require([old_fields(e) for e in es] ==
            [old_fields(e) for e in manifest['entries']],
            'resume inventory differs from source: ' + title)
    for old, new in zip(manifest['entries'], es):
        for k in ARCHIVE_NATIVE_FIELDS:
            if k not in old or k not in new:
                continue
            if k == 'native_inode':
                a, b = decode_native_inode(old[k]), decode_native_inode(new[k])
                require(b.startswith(a), 'resume native metadata differs: ' + old['path'])
            else:
                require(old[k] == new[k], 'resume native metadata differs: ' + old['path'])
    if progress:
        progress.phase(f'{title} resume source verification', sum(e.get('size', 0) for e in es))
    for e in manifest['entries']:
        if e['type'] == 'file':
            require(hash_file(v.path(e['path']), progress=progress, label=e['path'], action='source hash') == e['sha256'],
                    'resume source hash differs: ' + e['path'])
    if progress:
        progress.finish_phase()
    changed = False
    for old, new in zip(manifest['entries'], es):
        for k in ARCHIVE_NATIVE_FIELDS:
            if k in new and (k not in old or
                             (k == 'native_inode' and len(decode_native_inode(new[k])) >
                              len(decode_native_inode(old[k])))):
                old[k] = new[k]
                changed = True
    if association:
        for key,value in association.items():
            require(key not in manifest or manifest[key]==value,
                    'resume volume or placement differs: '+title)
            if key not in manifest:
                manifest[key] = value
                changed = True
    if changed:
        atomic_json(path / 'manifest.json', manifest)
    return manifest


def backup(root, output, titles=(), *, dry_run=False, resume=False, progress=None,
           checkpoint=DEFAULT_INTERVAL, source_identity=None, native_required=False,
           preserve_inode_identity=False, volume_context=None):
    if progress:
        progress.log('backup: discovering titles and building source inventory')
    v = Volume(root)
    out = Path(output).resolve()
    separate(v.root, out)
    inventory = discover(v.root)
    chosen = select(inventory['titles'], titles)
    plans = [(row, entries(v, [(r, 'title') for r in row['roots']] +
                           [(r, 'transfer-evidence') for r in row['transfer_tasks']],
                           native_required=native_required,
                           preserve_inode_identity=preserve_inode_identity or
                           (volume_context is not None and row['title_id'].startswith('CUSA'))))
             for row in chosen]
    associations = {}
    if volume_context is not None and any(row['title_id'].startswith('CUSA') for row,_ in plans):
        from .volume_capture import association
        if not dry_run:
            out = safe_host_dir(out, create=True)
            require(out.stat().st_dev != v.dev, 'backup must be on separate host storage')
        associations = association(v.root, out, inventory, plans, volume_context, dry_run=dry_run)
    reused = {}
    journals = {}
    for index, (row, es) in enumerate(plans, 1):
        title = row['title_id']
        if progress:
            progress.log(f'preflight {index}/{len(plans)} {title} {row.get("display_name") or ""}: '
                         f'{amount(sum(e.get("size", 0) for e in es))}')
        # Check every selected package inventory before copying payloads.
        by_path = {e['path']: e for e in es}
        for rel, e in by_path.items():
            if e['type'] == 'file' and e['role'] != 'transfer-evidence' and rel.endswith(('/app.json', '/patch.json')):
                verify_package_json(rel, json.loads(read_small(v, rel)), by_path)
        existing = [out / name for name in (title, title + '.partial')
                    if os.path.lexists(out / name)]
        if existing:
            require(resume and len(existing) == 1, 'archive conflict: ' + title)
            path = existing[0]
            if (path / 'manifest.json').is_file():
                reused[title] = path
            else:
                require(path == out / (title + '.partial') and
                        os.path.lexists(out / (title + '.partial.json')),
                        'resume requires a completed manifest or transfer journal: ' + title)
        if title not in reused:
            jp = out / (title + '.partial.json')
            binding = {'kind': 'backup', 'source': source_identity or identity(v.root),
                       'output': str(out), 'title': title,
                       'inventory': fingerprint([stable_entry(e) for e in es])}
            if title in associations:
                # Identity and exact placement are bound even for dry-run.
                binding['volume_template_id'] = associations[title]['volume_template']['id']
                binding['placement_sha256'] = fingerprint(associations[title]['placement'])
            j = Journal(jp, binding, resume=resume, interval=checkpoint, inspect=True)
            journals[title] = j
    total = sum(e['size'] - journals[row['title_id']].offset(e['path'], e['size'])
                for row, es in plans if row['title_id'] not in reused
                for e in es if e['type'] == 'file')
    library_bytes = sum(e.get('size', 0) for _, es in plans for e in es)
    if progress:
        progress.log(f'backup plan: {len(plans)} titles, {amount(library_bytes)} payload, '
                     f'{len(reused)} resume candidates, {amount(total)} new copies')
    if dry_run:
        return {'status': 'dry-run', 'titles': chosen, 'bytes': total,
                'warnings': inventory['warnings'], 'resume_candidates': sorted(reused)}
    out = safe_host_dir(out, create=True)
    require(out.stat().st_dev != v.dev, 'backup must be on separate host storage')
    st = os.statvfs(out)
    require(total <= st.f_bavail * st.f_frsize, 'insufficient archive capacity')
    # One-time migration for a fully published v1 library. Never use this
    # shortcut for partial stages, new copies, or ordinary v2 resume.
    if resume and not preserve_inode_identity and not associations and legacy_library(out) and len(reused) == len(plans) and all(
            reused[row['title_id']] == out / row['title_id'] and not native_required
            for row, _ in plans):
        if progress:
            progress.log('resume: upgrading library index only; no payload rehash')
        return {**migrate_library(out, plans), 'warnings': inventory['warnings']}
    # Verify existing archives before publishing stages or copying anything.
    for row, es in plans:
        title = row['title_id']
        if title in reused:
            if progress:
                progress.log(f'resume: checking {title} {reused[title].name}')
            check_resume(v, reused[title], title, es, progress=progress, association=associations.get(title))
    reports = []
    completed_bytes = 0
    for index, (row, es) in enumerate(plans, 1):
        title = row['title_id']
        title_bytes = sum(e.get('size', 0) for e in es)
        if progress:
            progress.log(f'backup title {index}/{len(plans)} {title} {row.get("display_name") or ""}: '
                         f'{amount(title_bytes)}; library published {amount(completed_bytes)}/{amount(library_bytes)}')
        stage = out / (title + '.partial')
        if title in reused:
            if reused[title] == stage:
                # The previous backup wrote its manifest but failed semantic
                # validation. Recheck durability before publishing it.
                for e in reversed(es):
                    p = stage / 'filesystem' / e['path']
                    if e['type'] == 'directory':
                        sync_dir(p)
                    else:
                        with p.open('rb') as f:
                            os.fsync(f.fileno())
                sync_dir(stage / 'filesystem')
                sync_dir(stage)
                require(not os.path.lexists(out / title), 'archive appeared during resume')
                stage.rename(out / title)
                sync_dir(out)
            stale = out / (title + '.partial.json')
            if stale.exists():
                stale.unlink()
                sync_dir(out)
            reports.append({'title_id': title, 'files': sum(e['type'] == 'file' for e in es),
                            'bytes': sum(e.get('size', 0) for e in es), 'status': 'reused-verified'})
            update_library(out)
            completed_bytes += title_bytes
            if progress:
                progress.log(f'{title} reused and verified; library {index}/{len(plans)} titles, '
                             f'{amount(completed_bytes)}/{amount(library_bytes)} published')
            continue
        if progress:
            progress.phase(f'{title} copy', title_bytes)
        journal = journals[title]
        if not journal.exists:
            journal.save()
        stage.mkdir(mode=0o700, exist_ok=journal.exists)
        require(stage.is_dir() and not stage.is_symlink(), 'unsafe staging directory')
        sync_dir(out)
        fs = stage / 'filesystem'
        fs.mkdir(mode=0o700, exist_ok=journal.exists)
        require(fs.is_dir() and not fs.is_symlink(), 'unsafe staging filesystem')
        sync_dir(stage)
        stage_volume = Volume(fs)
        for e in es:
            dest = fs / e['path']
            existing = stage_volume.path(e['path'], missing=True)
            if e['type'] == 'directory':
                if existing is None:
                    dest.mkdir(mode=0o700)
                    sync_dir(dest.parent)
                else:
                    require(journal.exists and existing.is_dir(), 'unexpected stage directory')
            else:
                source = v.path(e['path'])
                s = source.stat()
                require(s.st_size == e['size'] and s.st_mtime_ns == e['mtime_ns'],
                        'source changed since inventory: ' + e['path'])
                # verify_archive below hashes every staged file before publication.
                # Avoid reading the same payload twice; retain copy-time hash and fsync.
                e['sha256'] = copy_file(source, dest, progress=progress, label=e['path'],
                                        readback=False, journal=journal, size=e['size'])
                require(source.stat().st_mtime_ns == e['mtime_ns'] and
                        dest.stat().st_size == e['size'], 'source changed since inventory')
        if progress:
            progress.finish_phase()
            progress.log(f'{title}: rechecking source inventory and writing manifest')
        # Directory enumeration detects added/removed files during copying.
        after = entries(v, [(r, 'title') for r in row['roots']] +
                        [(r, 'transfer-evidence') for r in row['transfer_tasks']],
                        native_required=native_required,
                        preserve_inode_identity=preserve_inode_identity or title in associations)
        require([stable_entry(e) for e in es] == [stable_entry(e) for e in after],
                'source inventory changed during backup')
        manifest = {**row, 'schema_version': SCHEMA, 'complete': True, 'entries': es,
                    **associations.get(title,{})}
        atomic_json(stage / 'manifest.json', manifest)
        verify_archive(stage, expected_title=title, progress=progress)
        if progress:
            progress.log(f'{title}: syncing directories and publishing archive')
        for e in reversed(es):
            if e['type'] == 'directory':
                sync_dir(fs / e['path'])
        sync_dir(fs)
        sync_dir(stage)
        require(not os.path.lexists(out / title), 'archive appeared during backup')
        stage.rename(out / title)
        sync_dir(out)
        journal.remove()
        reports.append({'title_id': title, 'files': sum(e['type'] == 'file' for e in es),
                        'bytes': sum(e.get('size', 0) for e in es), 'status': 'verified'})
        # Index is advisory; independently published manifests are authoritative.
        update_library(out)
        completed_bytes += title_bytes
        if progress:
            progress.log(f'{title} verified and published; library {index}/{len(plans)} titles, '
                         f'{amount(completed_bytes)}/{amount(library_bytes)} published')
    return {'status': 'complete', 'titles': reports, 'warnings': inventory['warnings']}


def validate_entry(e, title, by_path):
    require(isinstance(e, dict), 'bad manifest entry')
    rel = e['path']
    require(isinstance(rel, str) and all(p not in ('', '.', '..') for p in rel.split('/')),
            'unsafe archive path')
    require(rel not in by_path, 'duplicate archive entry')
    require(e['type'] in ('file', 'directory') and
            e['role'] in ('title', 'parent', 'transfer-evidence'), 'unknown entry type or role')
    for k in ('mode', 'uid', 'gid', 'atime_ns', 'mtime_ns'):
        require(type(e[k]) is int, 'invalid attribute: ' + k)
    require(0 <= e['mode'] <= 0o7777 and e['uid'] >= 0 and e['gid'] >= 0,
            'invalid mode or owner')
    attrs = e['xattrs']
    require(attrs is None or isinstance(attrs, dict), 'invalid xattrs')
    if attrs is not None:
        for k, value in attrs.items():
            require(isinstance(k, str) and k and '\0' not in k, 'invalid xattr name')
            require(k not in (NATIVE_INODE, NATIVE_INODE_V2, PACKAGE_HINT, NATIVE_IDENTITY, CREATE_IDENTITY)
                    and not k.startswith((NATIVE_DIRENT, INODE_FREE)),
                    'synthetic metadata must not be stored as a native xattr')
            base64.b64decode(value, validate=True)
    if 'native_inode' in e:
        native = decode_native_inode(e['native_inode'])
    else:
        native = None
    if 'native_identity' in e:
        decode_native_identity(e['native_identity'])
    if 'native_dirent' in e:
        require(native is not None and package_entry(e) and type(e['native_dirent']) is int and
                e['native_dirent'] in (8, 136), 'invalid Sony package dirent metadata')
        require(e['native_dirent'] != 136 or struct.unpack_from('<I', native)[0] & 0x60000000 == 0x60000000,
                'Sony package dirent requires matching inode flags')
    if e['role'] == 'title':
        require(rel_owner(rel) == title, 'foreign title path: ' + rel)
    elif e['role'] == 'transfer-evidence':
        t = task_root(rel)
        require(t and (rel == t and e['type'] == 'directory' or
                str(Path(rel).parent) == t and e['type'] == 'file'),
                'invalid transfer evidence path')
    else:
        require(e['type'] == 'directory' and rel_owner(rel) is None and task_root(rel) is None,
                'parent must be a shared namespace directory')
    parent = str(Path(rel).parent)
    if parent != '.':
        require(parent in by_path and by_path[parent]['type'] == 'directory',
                'missing or misordered parent: ' + rel)
    if e['type'] == 'file':
        require(type(e['size']) is int and e['size'] >= 0 and
                re.fullmatch('[0-9a-f]{64}', e['sha256']), 'invalid file size or hash')
        if 'hardlink_to' in e:
            target = by_path.get(e['hardlink_to'], {})
            require(target.get('type') == 'file' and target.get('role') == e['role'] and
                    'hardlink_to' not in target and all(target.get(k) == e.get(k) for k in
                    ('sha256', 'size', 'mode', 'uid', 'gid', 'mtime_ns', 'xattrs', 'native_inode', 'native_identity')),
                    'invalid hardlink relation')
    by_path[rel] = e


def verify_package_json(rel, data, by_path):
    """Check observed native JSON layouts; do not fetch URLs or decrypt packages."""
    require(isinstance(data, dict), 'invalid package JSON')
    pieces = data.get('pieces')
    require(isinstance(pieces, list) and pieces and
            data.get('numberOfSplitFiles') == len(pieces) and
            type(data.get('originalFileSize')) is int,
            'invalid package piece inventory: ' + rel)
    parent = rel.rsplit('/', 1)[0]
    basename = rel.rsplit('/',1)[1].removesuffix('.json')
    ps5 = parent.startswith('ps5/')
    logical_size = data['originalFileSize']
    require(logical_size > 0, 'invalid logical package size: ' + rel)
    for piece in pieces:
        require(isinstance(piece, dict) and type(piece.get('fileOffset')) is int and
                piece['fileOffset'] >= 0 and type(piece.get('fileSize')) is int and
                piece['fileSize'] > 0, 'invalid package range: ' + rel)
    cursor = 0
    for piece in sorted(pieces, key=lambda p: p['fileOffset']):
        offset = piece['fileOffset']
        require(offset >= cursor, 'overlap in package JSON: ' + rel)
        require(ps5 or offset == cursor, 'gap in consolidated PS4 package: ' + rel)
        cursor = offset + piece['fileSize']
        require(cursor <= logical_size, 'package range exceeds logical size: ' + rel)
    # Native PS5 split packages can omit logical ranges (PPSA03208).
    # Preserve the pieces and JSON as-is; do not materialize the holes.
    require(ps5 or cursor == logical_size, 'package piece size mismatch: ' + rel)
    if ps5:
        # SF1 PS5 app.json uses local split names, not source URLs.
        names = set()
        for piece in pieces:
            name = piece['url']
            require(isinstance(name,str) and re.fullmatch(r'[A-Za-z0-9_.-]+\.pkg',name)
                    and name not in names, 'unsupported PS5 package piece: '+rel)
            names.add(name)
            e = by_path.get(parent+'/'+name, {})
            require(e.get('type')=='file' and e.get('size')==piece['fileSize'],
                    'missing/wrong-size PS5 package piece: '+name)
    else:
        # SF1 PS4 app/patch.json records download/disc pieces, consolidated
        # into a single app.pkg/patch.pkg on external storage.
        e = by_path.get(parent+'/'+basename+'.pkg', {})
        require(e.get('type')=='file' and e.get('size')==cursor,
                'missing/wrong-size consolidated PS4 package: '+rel)


def verify_archive(path, expected_title=None, *, progress=None, hash_payload=True):
    """Validate archive structure; optionally hash every archived file."""
    path = Path(path)
    require(path.is_dir() and not path.is_symlink(), 'invalid title archive')
    require({p.name for p in path.iterdir()} == {'manifest.json', 'filesystem'},
            'unexpected title archive inventory')
    archive = Volume(path)
    manifest = json.loads(archive.path('manifest.json').read_text())
    title = manifest['title_id']
    require(TITLE.fullmatch(title) and title == (expected_title or path.name) and
            manifest['schema_version'] == SCHEMA and manifest['complete'] is True,
            'invalid/incomplete manifest')
    fs = Volume(archive.path('filesystem'))
    by_path = {}
    for e in manifest['entries']:
        validate_entry(e, title, by_path)
    require(by_path, 'empty archive')
    if 'volume_template' in manifest or 'placement' in manifest:
        from .placement import load_plan
        binding = manifest['volume_template']
        require(title.startswith('CUSA') and set(binding)=={'id','content_sha256'} and
                all(isinstance(v,str) and re.fullmatch('[0-9a-f]{64}',v) for v in binding.values()),
                'invalid volume template association')
        load_plan(manifest['placement'], {rel:(None,e,None) for rel,e in by_path.items() if e['type']=='file'}, {title})
    if progress and hash_payload:
        progress.phase(f'{title} archive verification', sum(e.get('size', 0) for e in by_path.values()))
    for rel, e in by_path.items():
        if e['role'] == 'parent':
            require(any(p.startswith(rel + '/') and x['role'] != 'parent'
                        for p, x in by_path.items()), 'unrelated parent path')
        p = fs.path(rel)
        require(p.is_dir() == (e['type'] == 'directory'), 'object type mismatch: ' + rel)
        if e['type'] == 'file':
            require(p.stat().st_size == e['size'], 'archive integrity failure: ' + rel)
            if hash_payload:
                require(hash_file(p, progress=progress, label=rel, action='archive hash') == e['sha256'],
                        'archive integrity failure: ' + rel)
            if e['role'] != 'transfer-evidence' and rel.endswith('.pdb'):
                raw = read_small(fs, rel)
                require(hashlib.sha256(raw).hexdigest() == e['sha256'], 'archive metadata hash mismatch: ' + rel)
                if raw:
                    PDB.parse(raw)
                else:
                    require(rel.endswith('/f0.pdb'), 'unexpected empty PDB')
            if e['role'] != 'transfer-evidence' and rel.endswith(('/app.json', '/patch.json')):
                raw = read_small(fs, rel)
                require(hashlib.sha256(raw).hexdigest() == e['sha256'], 'archive metadata hash mismatch: ' + rel)
                data = json.loads(raw)
                verify_package_json(rel, data, by_path)
                expected = data.get('playgoChunkCrcHashValue')
                if expected is not None:
                    crc = rel.rsplit('/', 1)[0] + '/app.crc'
                    require(crc in by_path and by_path[crc].get('sha256','').lower() ==
                            expected.lower(), 'app.crc digest mismatch')
            if e['role'] != 'transfer-evidence' and rel.endswith('.pbm.backup'):
                other = by_path.get(rel[:-7])
                require(other and other.get('sha256') == e['sha256'], 'PBM backup mismatch')
    # Check directory entries too: no undeclared empty dirs or extra files.
    def inventory(rel):
        for p in fs.children(rel):
            yield p
            if fs.path(p).is_dir():
                yield from inventory(p)
    actual = set()
    for p in fs.root.iterdir():
        rel = p.name
        fs.path(rel)
        actual.add(rel)
        if p.is_dir():
            actual.update(inventory(rel))
    require(actual == set(by_path), 'archive inventory mismatch')
    require(any(e['role'] == 'title' and e['type'] == 'file' and
                any(e['path'].startswith(root+'/'+title+'/') for root in APP_ROOTS) and
                e['path'].lower().endswith(('.pkg','.pfs')) for e in by_path.values()),
            'archive lacks application payload')
    for task in {task_root(p) for p,e in by_path.items() if e['role']=='transfer-evidence'}:
        require(task and by_path.get(task,{}).get('role') == 'transfer-evidence',
                'missing BGFT evidence directory')
        paths, records, (owner,_) = task_records(fs,task)
        require(owner == title and all(by_path[p]['role']=='transfer-evidence' for p in paths),
                'foreign BGFT task evidence')
        for name,record in zip(('d0.pdb','d1.pdb'),records):
            rel = task+'/'+name
            require(hashlib.sha256(record.encode()).hexdigest()==by_path[rel]['sha256'],
                    'archive BGFT metadata hash mismatch: '+rel)
    if progress and hash_payload:
        progress.finish_phase()
    return manifest


def archives(source, titles=(), *, progress=None, hash_payload=True):
    root = safe_host_dir(source)
    if os.path.lexists(root / 'manifest.json'):
        require(not titles or set(titles) == {root.name}, 'requested title differs from archive')
        paths = [root]
    else:
        by_id = {p.name: p for p in root.iterdir() if TITLE.fullmatch(p.name)}
        ids = sorted(set(titles)) if titles else sorted(by_id)
        require(ids and all(TITLE.fullmatch(t) and t in by_id for t in ids), 'title archive not found')
        paths = [by_id[t] for t in ids]
    result = []
    for index, p in enumerate(paths, 1):
        if progress:
            action = 'verify' if hash_payload else 'preflight'
            progress.log(f'{action} title {index}/{len(paths)} {p.name}')
        result.append((p, verify_archive(p, progress=progress, hash_payload=hash_payload)))
    return result


def verify(source, titles=(), *, progress=None):
    return {'status': 'verified', 'titles': [
        {'title_id': m['title_id'], 'files': sum(e['type']=='file' for e in m['entries']),
         'bytes': sum(e.get('size',0) for e in m['entries'])}
        for _,m in archives(source,titles,progress=progress)]}


# SH1 established the duplicate-title issue for Magicka, not for all titles.
SH1_TITLE = 'CUSA02421'


def magicka_bgft_omissions(manifest, fs):
    """Resolve Magicka's PlayGo references to its own archived task pairs."""
    if manifest['title_id'] != SH1_TITLE:
        return set()
    entries_by_path = {e['path']: e for e in manifest['entries']}
    referenced = set()
    for rel, e in entries_by_path.items():
        parts = rel.split('/')
        if (e['type'] != 'file' or e['role'] != 'title' or not e['size'] or
                len(parts) != 6 or parts[:3] != ['user', 'playgo', 'app'] or
                rel_owner(rel) != SH1_TITLE or parts[4] != '00' or
                parts[5] not in ('d0.pdb', 'd1.pdb')):
            continue
        raw = read_small(fs, rel)
        require(hashlib.sha256(raw).hexdigest() == e['sha256'],
                'PlayGo archive metadata hash mismatch: ' + rel)
        pdb = PDB.parse(raw)
        if pdb.version != 1:
            continue
        for ref in pdb.values(REF_FIELD):
            if not ref.startswith(TASK_REF):
                continue
            ident = ref[len(TASK_REF):]
            if not ident.isascii() or not TASK_ID.fullmatch(ident.decode('ascii')):
                continue
            referenced.add(TASK + '/' + ident.decode('ascii'))
    omissions = set()
    for task in referenced:
        root = entries_by_path.get(task, {})
        if root.get('type') != 'directory' or root.get('role') != 'transfer-evidence':
            continue
        pair = {task + '/d0.pdb', task + '/d1.pdb'}
        if {p for p in entries_by_path if p.startswith(task + '/')} != pair:
            continue
        owners = []
        for rel in sorted(pair):
            e = entries_by_path[rel]
            if e['type'] != 'file' or e['role'] != 'transfer-evidence':
                break
            raw = read_small(fs, rel)
            require(len(raw) == e['size'] and hashlib.sha256(raw).hexdigest() == e['sha256'],
                    'BGFT archive metadata hash mismatch: ' + rel)
            owners.append(task_owner(PDB.parse(raw)))
        if len(owners) == 2 and owners[0] == owners[1] and owners[0][0] == SH1_TITLE:
            # Omit the directory too: an empty task shell is not a valid task.
            omissions.update(pair | {task})
    return omissions


def set_attrs(path, entry):
    os.chown(path, entry['uid'], entry['gid'], follow_symlinks=False)
    os.chmod(path, entry['mode'])
    if entry['xattrs'] is not None:
        for name, value in entry['xattrs'].items():
            os.setxattr(path, name, base64.b64decode(value, validate=True), follow_symlinks=False)
    os.utime(path, ns=(entry['atime_ns'], entry['mtime_ns']), follow_symlinks=False)


def restore(source, output, titles=(), *, dry_run=False, sync=None, progress=None,
            readback=False, resume=False, checkpoint=DEFAULT_INTERVAL,
            journal_path=None, destination_identity=None, native_required=False, allocator='default',
            sanitize_bgft=False, preserve_inode_identity=False, support_source=None,
            allow_cross_volume_identity=False, package_identity_only=False, exact_placement=None):
    if exact_placement is not None:
        require(preserve_inode_identity,
                '--exact-placement requires --preserve-inode-identity')
        require(not allow_cross_volume_identity or package_identity_only,
                'cross-volume exact placement requires --package-identity-only')
        require(allocator == 'sony' and readback and not resume,
                '--exact-placement requires Sony allocator and --readback; resume is unsupported')
    require(not package_identity_only or preserve_inode_identity,
            '--package-identity-only requires --preserve-inode-identity')
    require(not package_identity_only or support_source is None,
            '--package-identity-only conflicts with --support-source')
    require(not allow_cross_volume_identity or preserve_inode_identity,
            '--allow-cross-volume-identity requires --preserve-inode-identity')
    if progress:
        progress.log('restore: validating manifests and metadata; payload SHA-256 checked during copy')
    v = Volume(output)
    selected = archives(source, titles, progress=progress, hash_payload=False)
    if progress:
        progress.log('restore: checking destination conflicts and available space')
    selected_ids = {m['title_id'] for _,m in selected}
    dirs, files = {}, {}
    skipped = []
    supplemental = []
    for p,m in selected:
        separate(p.resolve(), v.root)
        require(p.stat().st_dev != v.dev, 'archive must be on separate host storage')
        fs = Volume(p / 'filesystem')
        omissions = magicka_bgft_omissions(m, fs) if sanitize_bgft else set()
        for e in m['entries']:
            rel = e['path']
            if rel in omissions:
                skipped.append(rel)
                continue
            if e['type'] == 'directory':
                require(rel not in files, 'path conflict: ' + rel)
                if rel in dirs:
                    require(e['role']==dirs[rel]['role']=='parent' and
                            all(e[k]==dirs[rel][k] for k in ('mode','uid','gid','xattrs')),
                            'shared parent attributes conflict')
                    if preserve_inode_identity and not package_identity_only:
                        require(e.get('native_identity') == dirs[rel].get('native_identity'),
                                'shared parent identity conflict: ' + rel)
                else:
                    dirs[rel]=e
            else:
                require(rel not in dirs and rel not in files, 'shared file conflict: ' + rel)
                if native_required and m['title_id'].startswith('CUSA') and package_entry(e):
                    require(all(k in e for k in NATIVE_FIELDS),
                            'legacy PS4 archive lacks native package metadata: ' + rel +
                            '; re-extract from the original Sony-written source into a new backup library')
                    require(len(decode_native_inode(e['native_inode'])) == 48,
                            'PS4 package archive lacks native modrev: ' + rel +
                            '; re-extract or verify/enrich with backup --resume from the original source')
                files[rel]=(fs,e,None)
    placement_wires = {}
    if exact_placement is not None:
        from .placement import load_plan, XATTR
        placement_wires = load_plan(exact_placement, files, selected_ids)
        require(os.getxattr(v.root, XATTR, follow_symlinks=False) == b'\x01',
                'upgrade driver: exact package placement unavailable')
    if support_source is not None:
        require(preserve_inode_identity and all(t.startswith('CUSA') for t in selected_ids),
                'support source requires PS4-only inode identity restoration')
        support = Volume(support_source)
        separate(support.root, v.root)
        # Bind the supplemental directory evidence to the original archive source.
        for rel, (_, e, _) in files.items():
            verify_identity(support.path(rel), e)
        supplemental = support_entries(support, native_required=native_required,
                                       preserve_inode_identity=True)
        for e in supplemental:
            rel = e['path']
            require(rel not in files, 'support directory conflicts with file: ' + rel)
            if rel in dirs:
                require(dirs[rel].get('native_identity') == e.get('native_identity'),
                        'support source identity conflict: ' + rel)
            else:
                dirs[rel] = e
    exact_dirs = set(dirs) if preserve_inode_identity and not package_identity_only else set()
    exact_files = (package_identity_paths(files) if package_identity_only else set(files)) \
        if preserve_inode_identity else set()
    if package_identity_only:
        require(exact_files, '--package-identity-only requires at least one package')
        if progress:
            progress.log(f'restore: preserving exact identity for {len(exact_files)} package paths only')
    # Only the destination-bound creation request is rebound. The source
    # manifests, support-source checks, and archive fingerprints remain original.
    if allow_cross_volume_identity:
        destination = read_identity(v.root)
        for rel, e in {**{rel: dirs[rel] for rel in exact_dirs},
                       **{rel: files[rel][1] for rel in exact_files}}.items():
            require('native_identity' in e, 'archive lacks native identity: ' + rel)
        dirs = {rel: rebind_identity(e, destination) if rel in exact_dirs else e
                for rel, e in dirs.items()}
        files = {rel: (fs, rebind_identity(e, destination) if rel in exact_files else e, raw)
                 for rel, (fs, e, raw) in files.items()}
        if placement_wires:
            from .placement import rebind_wire
            placement_wires = {
                rel: rebind_wire(wire, destination,
                                 decode_native_identity(files[rel][1]['native_identity']))
                for rel, wire in placement_wires.items()
            }
        if progress:
            progress.log('restore: cross-volume identity override; retaining geometry, inode and generation')
    if native_required and any('native_inode' in e for e in
                               list(dirs.values())+[e for _,e,_ in files.values()]):
        read_native_attrs(v.root, {'type':'directory','path':'.'}, required=True)
    require(allocator in ('default', 'sony'), 'unsupported restore allocator')
    if allocator == 'sony' and any(sony_ps5_payload(e) for _,e,_ in files.values()):
        require(os.getxattr(v.root, PACKAGE_HINT, follow_symlinks=False) == b'\x00',
                'upgrade driver: Sony PS5 package hint unavailable')
    portable_ps4 = allocator == 'sony' and not preserve_inode_identity and any(
        sony_ps4_payload(e) for _,e,_ in files.values())
    if portable_ps4:
        require(os.getxattr(v.root, CREATE_PS4_PACKAGE, follow_symlinks=False) == b'\x01',
                'upgrade driver: portable Sony PS4 package creation unavailable')
    journal_path = Path(journal_path) if journal_path is not None else v.root.with_name(v.root.name + '.psstorage-restore.json')
    separate(v.root, journal_path.resolve())
    binding = {'kind': 'restore', 'destination': destination_identity or identity(v.root),
               'archives': [[str(p), fingerprint(m)] for p,m in selected]}
    if allocator == 'sony':
        binding['allocator'] = allocator
    # Compatible with prior explicit preservation journals, never with
    # the old blanket sanitizer's journals.
    binding['preserve_bgft'] = True
    if preserve_inode_identity:
        binding['preserve_inode_identity'] = True
    if allow_cross_volume_identity:
        binding['allow_cross_volume_identity'] = True
    if package_identity_only:
        binding['package_identity_only'] = True
    if placement_wires:
        binding['exact_placement'] = {p: hashlib.sha256(w).hexdigest()
                                      for p, w in sorted(placement_wires.items())}
    if portable_ps4:
        binding['portable_ps4_inode'] = 'bitmap-home-v1'
    if support_source is not None:
        binding['support_dirs'] = fingerprint([stable_entry(e) for e in supplemental])
    if sanitize_bgft:
        binding['sanitize_bgft'] = 'magicka-referenced-v1'
    journal = Journal(journal_path, binding, resume=resume, interval=checkpoint, inspect=True)
    owned_dirs = set(journal.data['directories'])
    # Existing task IDs may never be overwritten. On resume, only accept
    # the exact task paths created by this journal, even if still partial.
    for task_parent in TASK_ROOTS:
        for rel in v.children(task_parent):
            pair = v.children(rel)
            if rel in owned_dirs and rel in dirs:
                require(task_root(rel) == rel and all(p in files and journal.record(p) is not None
                                                     for p in pair),
                        'unplanned content in journal-owned BGFT task: ' + rel)
                continue
            require(task_root(rel)==rel,'unknown existing BGFT task: '+rel)
            _,_,(owner,_) = task_records(v,rel)
            require(owner not in selected_ids and rel not in dirs,
                    'conflicting or ambiguous destination BGFT task: '+rel)
    require(owned_dirs <= dirs.keys() and journal.data['files'].keys() <= files.keys(),
            'journal paths outside restore plan')
    newdirs = {}
    for rel,e in dirs.items():
        existing = v.path(rel,missing=True)
        if existing is not None:
            require(existing.is_dir() and (e['role']=='parent' or rel in owned_dirs),
                    'destination title path exists: ' + rel)
            if rel in owned_dirs:
                newdirs[rel]=e
                require(all(child in dirs or child in files for child in v.children(rel)),
                        'unplanned destination content: ' + rel)
        else:
            require(not journal.exists or rel in owned_dirs, 'preexisting parent disappeared: ' + rel)
            newdirs[rel]=e
    for rel,(fs,e,raw) in files.items():
        existing = v.path(rel,missing=True)
        if existing is not None:
            require(journal.record(rel) is not None and existing.is_file(),
                    'destination file exists: ' + rel)
        if 'hardlink_to' in e:
            target = files.get(e['hardlink_to'])
            require(target and raw is None and target[2] is None, 'unsafe hardlink restoration')
            require(not rel.lower().endswith(('.pkg','.pfs')) or
                    e['hardlink_to'].lower().endswith(('.pkg','.pfs')),
                    'payload hardlink target must be payload')
    if preserve_inode_identity:
        identity_preflight(v, {rel: dirs[rel] for rel in sorted(exact_dirs)},
                           {rel: files[rel] for rel in sorted(exact_files)})
    # Conservative capacity bound, including fragment rounding, directories and
    # indirect blocks. The driver remains authoritative for actual ENOSPC.
    st = os.statvfs(v.root)
    unit = max(st.f_frsize, 8192)
    size = sum(((len(raw) if raw is not None else e['size'])+unit-1)//unit*unit
               for fs,e,raw in files.values())
    remaining = 0
    for rel,(_,e,raw) in files.items():
        length = len(raw) if raw is not None else e['size']
        digest = hashlib.sha256(raw).hexdigest() if raw is not None else e['sha256']
        offset = journal.offset(rel, length, digest)
        remaining += ((length+unit-1)//unit - offset//unit)*unit
    missing = sum(v.path(rel,missing=True) is None for rel in list(newdirs)+list(files))
    required = remaining + (remaining//100) + (missing+1)*65536
    require(required <= st.f_bavail*st.f_frsize, 'insufficient conservative restore capacity')
    require(not st.f_files or missing<=st.f_favail, 'insufficient free inodes')
    report = {'titles': sorted(selected_ids), 'files': len(files), 'bytes': size,
              'verification': 'streaming-sha256+readback' if readback else 'streaming-sha256',
              'omitted_transfer_evidence': sorted(set(skipped)),
              'detached_playgo_references': [],
              'preserve_bgft': not sanitize_bgft,
              'sanitize_bgft': sanitize_bgft,
              'preserve_inode_identity': preserve_inode_identity,
              'allow_cross_volume_identity': allow_cross_volume_identity,
              'package_identity_only': package_identity_only,
              'exact_identity_paths': len(exact_dirs) + len(exact_files),
              'restored_transfer_evidence': sorted(rel for rel,(_,e,_) in files.items()
                                                   if e['role']=='transfer-evidence'),
              'native_modrev_entries': sum(len(decode_native_inode(e['native_inode'])) == 48
                                          for e in list(newdirs.values())+[e for _,e,_ in files.values()]
                                          if 'native_inode' in e),
              'native_inode_entries': sum('native_inode' in e for e in newdirs.values())+
                                      sum('native_inode' in e for _,e,_ in files.values()),
              'native_package_dirents': sum('native_dirent' in e for _,e,_ in files.values()),
              'missing_native_inode_metadata': [rel for rel,e in newdirs.items() if 'native_inode' not in e]+
                                               [rel for rel,(_,e,_) in files.items() if 'native_inode' not in e],
              'unsupported_xattrs': [e['path'] for e in dirs.values() if e['xattrs'] is None]+
                                    [e['path'] for _,e,_ in files.values() if e['xattrs'] is None]}
    if support_source is not None:
        report['support_directories'] = sorted(e['path'] for e in supplemental
                                               if e['path'] in PS4_SUPPORT_DIRS)
    if placement_wires:
        report['exact_placement_paths'] = sorted(placement_wires)
    if dry_run:
        return {**report, 'status':'dry-run'}
    require(sync is not None, 'restore requires a filesystem flush callback')
    require(journal_path.parent.stat().st_dev != v.dev or destination_identity is None,
            'restore journal must be on host storage')
    if not journal.exists:
        journal.data['directories'] = sorted(newdirs)
        journal.save()
    # Payload first, registration metadata last; create directories with
    # temporary permissions and restore their attributes after all writes.
    try:
        if progress:
            progress.log(f'restore: creating {len(newdirs)} directories')
        for rel,e in sorted(newdirs.items(),key=lambda x:x[0].count('/')):
            if v.path(rel,missing=True) is None:
                path = v.root/rel
                with exact_creation(path, e, rel in exact_dirs):
                    path.mkdir(mode=0o700)
        sync()
        def priority(item):
            rel,(fs,e,raw)=item
            return (rel not in placement_wires and not (e.get('hardlink_to') in placement_wires),
                    not rel.lower().endswith(('.pkg','.pfs')), 'hardlink_to' in e, rel)
        expected={}
        if progress:
            progress.phase('restore copy + streaming SHA-256', sum(len(raw) if raw is not None else e['size']
                           for _,e,raw in files.values() if 'hardlink_to' not in e))
        for rel,(fs,e,raw) in sorted(files.items(),key=priority):
            path=v.root/rel
            if 'hardlink_to' in e:
                target = v.path(e['hardlink_to'])
                require(journal.record(e['hardlink_to']) and journal.record(e['hardlink_to'])['complete'],
                        'hardlink target not durable: ' + rel)
                rec = journal.record(rel)
                if rec is None:
                    require(not os.path.lexists(path), 'unowned hardlink: ' + rel)
                    rec = {'size': e['size'], 'expected': e['sha256'], 'offset': 0,
                           'sha256': hashlib.sha256(b'').hexdigest(), 'complete': False, 'inode': None}
                    journal.data['files'][rel] = rec
                    journal.save()
                if not os.path.lexists(path):
                    require(not rec['complete'], 'completed hardlink missing: ' + rel)
                    os.link(target, path, follow_symlinks=False)
                require(path.stat().st_ino == target.stat().st_ino, 'hardlink changed: ' + rel)
                sync()
                rec.update(offset=e['size'], sha256=e['sha256'], complete=True, inode=target.stat().st_ino)
                journal.save()
                expected[rel]=e['sha256']
            else:
                digest=hashlib.sha256(raw).hexdigest() if raw is not None else e['sha256']
                with exact_creation(path, e, rel in exact_files), \
                        package_creation(path, e, allocator, rel in exact_files):
                    copy_file(fs.path(rel),path,digest,raw=raw,progress=progress,label=rel,readback=False,
                              journal=journal,size=len(raw) if raw is not None else e['size'],sync=sync,
                              prepare=lambda p: prepare_payload(p,e,allocator,placement_wires.get(rel)))
                require(path.stat().st_size == (len(raw) if raw is not None else e['size']),
                        'destination size mismatch: ' + rel)
                set_attrs(path,e)
                expected[rel]=digest
            if progress and progress.verbose:
                progress.log('restored '+rel)
        if progress:
            progress.finish_phase()
            progress.log('restore: flushing filesystem after streaming verification')
        sync()
        # Optional single post-flush readback; default verifies only bytes
        # streamed from the archive, not the physical destination contents.
        if readback:
            if progress:
                progress.phase('restore final readback', sum(len(raw) if raw is not None else e['size']
                               for _,e,raw in files.values()))
            for rel,digest in expected.items():
                require(hash_file(v.path(rel),progress=progress,label=rel,action='destination hash')==digest,
                        'restore readback mismatch: '+rel)
            if progress:
                progress.finish_phase()
        if progress:
            progress.log('restore: applying final timestamps and directory attributes')
        for rel,(fs,e,raw) in files.items():
            path=v.path(rel)
            os.utime(path,ns=(e['atime_ns'],e['mtime_ns']),follow_symlinks=False)
            if 'hardlink_to' in e:
                require(path.stat().st_ino==v.path(e['hardlink_to']).stat().st_ino,'hardlink mismatch')
            apply_native_inode(path,e)
            apply_native_dirent(path,e)
        for rel,e in sorted(newdirs.items(),key=lambda x:x[0].count('/'),reverse=True):
            set_attrs(v.path(rel),e)
            apply_native_inode(v.path(rel),e)
        if progress:
            progress.log('restore: final filesystem flush and attribute verification')
        sync()
        for rel,e in list(newdirs.items())+[(p,e) for p,(_,e,_) in files.items()]:
            p=v.path(rel)
            s=p.stat()
            if rel in exact_dirs or rel in exact_files:
                verify_identity(p, e)
            require((stat.S_IMODE(s.st_mode),s.st_uid,s.st_gid,s.st_mtime_ns)==
                    (e['mode'],e['uid'],e['gid'],e['mtime_ns']), 'restored attributes mismatch: '+rel)
            if e['xattrs'] is not None:
                require(all(os.getxattr(p,k,follow_symlinks=False)==base64.b64decode(val)
                            for k,val in e['xattrs'].items()),'restored xattr mismatch: '+rel)
            if 'native_inode' in e:
                native = decode_native_inode(e['native_inode'])
                require(os.getxattr(p,native_inode_name(native),follow_symlinks=False)==native,
                        'restored Sony inode metadata mismatch: '+rel)
            if 'native_dirent' in e:
                require(os.getxattr(p.parent,NATIVE_DIRENT+p.name,follow_symlinks=False)==bytes([e['native_dirent']]),
                        'restored Sony dirent mismatch: '+rel)
        # Archived transfer tasks are preserved except opt-in Magicka referenced pairs.
        # Existing unrelated registrations remain untouched.
        if progress:
            progress.log('restore complete; native validation required')
        journal.remove()
        return {**report,'status':'restored','native_validation':'required'}
    except Exception as exc:
        raise RuntimeError('restore incomplete; resume only on the same healthy backing storage: '+str(exc)) from exc


@contextmanager
def managed(source, writable=False):
    from . import mount as manager
    root=str(Path(source).resolve(strict=True))
    with manager.mount_locked(root, shared=not writable):
        state=json.loads(manager.record_path(root).read_text())
        def check():
            now=manager.mounted(root)
            require(now and now['id']==state['mount_id'] and now['type']=='fuse.ufs' and
                    now['source']=='fusefs' and state['target']==root and state['mapped'],
                    'not the intended managed SonyUFS mount')
            if writable:
                require(state['read_write'] and 'rw' in now['options'] and
                        manager.writable_backing(state) and
                        state.get('profile')=='ps5',
                        'restore requires a managed writable image or block device mounted with --profile ps5')
            return now
        check()
        def flush():
            check()
            manager.run('sync','-f',root)
            check()
        flush.backing = Path(state['source']).resolve(strict=True)
        flush.identity = identity(flush.backing)
        flush.allocator = state.get('allocator', 'default')
        flush.read_write = state['read_write']
        flush.mapper = '/dev/mapper/' + state['name']
        flush.fuse_bin = state.get('fuse_bin')
        if not flush.fuse_bin and state.get('fuse_pid') and manager.process_start(state['fuse_pid']) == state.get('fuse_start'):
            try:
                flush.fuse_bin = os.readlink('/proc/'+str(state['fuse_pid'])+'/exe')
            except OSError:
                pass
        yield root,flush
        check()


def command(args):
    op=args.command
    progress = None if op=='list' or getattr(args, 'quiet', False) else Progress(verbose=getattr(args, 'verbose', False))
    if op=='verify':
        return verify(args.source,args.titles,progress=progress)
    if op=='restore':
        from .device_restore import is_block_output, restore_device
        if is_block_output(args.output):
            return restore_device(args)
        require(not getattr(args,'sparse_after_trim',False),
                '--sparse-after-trim requires a block-device output')
        require(not getattr(args,'verify_data_only',False),
                '--verify-data-only requires a block-device output')
        require(not any(getattr(args,k,None) for k in ('force','yes','work_dir','fuse_bin','experiment_modulo_placement')),
                '--force, --yes, --work-dir, --fuse-bin and --experiment-modulo-placement require a block-device output')
        from . import mount as manager
        from contextlib import ExitStack
        with ExitStack() as stack:
            support_root = None
            if args.support_source:
                require(Path(args.support_source).resolve() != Path(args.output).resolve(),
                        'support source must differ from destination')
                support_root, _ = stack.enter_context(managed(args.support_source))
            root, flush = stack.enter_context(managed(args.output,writable=True))
            return restore(args.source,root,args.titles,dry_run=args.dry_run,sync=flush,
                           progress=progress,readback=args.readback,resume=args.resume,
                           checkpoint=args.checkpoint_mib*1024**2,
                           journal_path=manager.restore_journal(flush.backing, flush.identity),
                           destination_identity=flush.identity,native_required=True,
                           allocator=flush.allocator, sanitize_bgft=args.sanitize_bgft,
                           preserve_inode_identity=args.preserve_inode_identity, support_source=support_root,
                           allow_cross_volume_identity=args.allow_cross_volume_identity,
                           package_identity_only=args.package_identity_only,
                           exact_placement=getattr(args, 'exact_placement', None))
    with managed(args.source) as (root,flush):
        if op=='list':
            return discover(root)
        require(not args.all or not args.titles,'--all conflicts with explicit title IDs')
        require(args.all or args.titles,'specify --all or title IDs')
        from . import mount as manager
        # Per-mount shared lease first, output-specific writer lock second.
        # A list command never acquires the output lock.
        if progress:
            progress.log('backup: acquiring archive output lock')
        with manager.backup_locked(args.output):
            flush.template_fuse_bin = getattr(args, 'fuse_bin', None)
            return backup(root,args.output,args.titles,dry_run=args.dry_run,
                          resume=args.resume,progress=progress,
                          checkpoint=args.checkpoint_mib*1024**2,source_identity=flush.identity,
                          native_required=True, preserve_inode_identity=args.preserve_inode_identity,
                          volume_context=flush)
