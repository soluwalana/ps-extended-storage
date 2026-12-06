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
                   REF_FIELD, task_owner, require, sync_dir, MAX_PDB)

CHUNK = 16 * 1024 * 1024
SCHEMA = 1
LIBRARY_SCHEMA = 2
NATIVE_INODE = 'user.psstorage.inode-v1'
NATIVE_DIRENT = 'user.psstorage.dirent-v1.'
NATIVE_FIELDS = ('native_inode', 'native_dirent')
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
            row['total_bytes'] += sum(v.path(p).stat().st_size for p in v.files(rel))
    for parent in TASK_ROOTS:
        for rel in v.children(parent):
            try:
                require(task_root(rel) == rel, 'unrecognized task ID')
                paths = v.children(rel)
                require({p.rsplit('/', 1)[1] for p in paths} == {'d0.pdb', 'd1.pdb'},
                        'unrecognized task inventory')
                records = [PDB.parse(read_small(v, p)) for p in paths]
                owner, content = task_owner(records[0])
                require(task_owner(records[1]) == (owner, content), 'conflicting task owners')
            except (ValueError, OSError) as exc:
                warnings.append(f'unassociated task {rel}: {exc}')
                continue
            if owner not in titles:
                warnings.append('orphan task: ' + rel)
                continue
            row = titles[owner]
            row['transfer_tasks'].append(rel)
            row['content_ids'].append(content)
            row['total_bytes'] += sum(v.path(p).stat().st_size for p in paths)
            names = records[0].values(0x69)
            if len(names) == 1:
                row['display_name'] = names[0].decode('utf-8', errors='replace')
    # PS5 application PDBs use a different field namespace from PS4.
    # Prefer the base application's d1, then d0; never use DLC display names.
    for row in titles.values():
        ps5 = row['platform'] == 'PS5'
        content_key, name_key = (0xf4241, 0xf424d) if ps5 else (0x74, 0x69)
        app_dir = 'ps5/user/app/' + row['title_id']
        names_by_path = {}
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
                    for content in parsed.values(content_key):
                        value = content.decode('ascii')
                        m = CONTENT.fullmatch(value)
                        if m and m[1] == row['title_id']:
                            row['content_ids'].append(value)
                            valid_identity = True
                    names = parsed.values(name_key)
                    if len(names) == 1:
                        name = names[0].decode('utf-8', errors='replace').strip()
                        if ps5:
                            if p in (app_dir + '/d0.pdb', app_dir + '/d1.pdb'):
                                if valid_identity and name:
                                    names_by_path[p] = name
                                elif not valid_identity:
                                    row['warnings'].append(f'{p}: missing or mismatched PS5 content identity')
                        elif name and not row['display_name']:
                            row['display_name'] = name
                except (ValueError, UnicodeError) as exc:
                    row['warnings'].append(f'{p}: {exc}')
        if ps5:
            row['display_name'] = (names_by_path.get(app_dir + '/d1.pdb')
                                   or names_by_path.get(app_dir + '/d0.pdb')
                                   or row['display_name'])
        row['roots'].sort()
        row['transfer_tasks'].sort()
        row['content_ids'] = sorted(set(row['content_ids']))
        row['patch'] = any('/patch/' in p for p in row['roots'])
        row['dlc'] = any('/addcont' in p for p in row['roots'])
    return {'titles': [titles[k] for k in sorted(titles)], 'warnings': sorted(set(warnings))}


def package_entry(e):
    return e['type'] == 'file' and e['path'].lower().endswith(('.pkg', '.pfs'))


def decode_native_inode(encoded):
    raw = base64.b64decode(encoded, validate=True)
    require(len(raw) == 40, 'invalid Sony inode metadata length')
    require(struct.unpack_from('<I', raw, 24)[0] < 1_000_000_000 and
            struct.unpack_from('<I', raw, 36)[0] < 1_000_000_000,
            'invalid Sony inode timestamp')
    return raw


def read_native_attrs(path, entry, *, required=False):
    """Read synthetic metadata explicitly; it is not an on-disk xattr."""
    try:
        raw = os.getxattr(path, NATIVE_INODE, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, errno.ENOTSUP, errno.ENOSYS):
            raise
        require(not required, 'Sony inode metadata API unavailable; upgrade driver and mount with --profile ps5')
        return {}
    encoded = base64.b64encode(raw).decode('ascii')
    decode_native_inode(encoded)
    result = {'native_inode': encoded}
    if package_entry(entry):
        dtype = os.getxattr(path.parent, NATIVE_DIRENT + path.name, follow_symlinks=False)
        require(dtype in (b'\x08', b'\x88'), 'unsupported Sony package dirent type: ' + entry['path'])
        result['native_dirent'] = dtype[0]
    return result


def apply_native_inode(path, entry):
    if 'native_inode' in entry:
        os.setxattr(path, NATIVE_INODE, decode_native_inode(entry['native_inode']),
                    follow_symlinks=False)


def apply_native_dirent(path, entry):
    if 'native_dirent' in entry:
        os.setxattr(path.parent, NATIVE_DIRENT + path.name,
                    bytes([entry['native_dirent']]), follow_symlinks=False)


def entries(v, roots, *, native_required=False):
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
        require(rel not in result, 'duplicate inventory path: ' + rel)
        result[rel] = entry
        if typ == 'directory' and role != 'parent':
            for child in v.children(rel):
                walk(child, role)
    for root, role in sorted(roots):
        for ancestor in reversed(Path(root).parents):
            if str(ancestor) != '.' and str(ancestor) not in result:
                walk(str(ancestor), 'parent')
        walk(root, role)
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


def check_resume(v, path, title, es, *, progress=None):
    """Reuse only a complete, verified archive matching the current source."""
    manifest = verify_archive(path, expected_title=title, progress=progress)
    # Legacy archives can be enriched only after verifying their original
    # inventory and full source hashes. Never overwrite existing native evidence.
    def old_fields(entry):
        return {k:v for k,v in stable_entry(entry).items() if k not in NATIVE_FIELDS}
    require([old_fields(e) for e in es] ==
            [old_fields(e) for e in manifest['entries']],
            'resume inventory differs from source: ' + title)
    for old, new in zip(manifest['entries'], es):
        require(all(k not in old or k not in new or old[k] == new[k] for k in NATIVE_FIELDS),
                'resume native metadata differs: ' + old['path'])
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
        for k in NATIVE_FIELDS:
            if k in new and k not in old:
                old[k] = new[k]
                changed = True
    if changed:
        atomic_json(path / 'manifest.json', manifest)
    return manifest


def backup(root, output, titles=(), *, dry_run=False, resume=False, progress=None,
           checkpoint=DEFAULT_INTERVAL, source_identity=None, native_required=False):
    if progress:
        progress.log('backup: discovering titles and building source inventory')
    v = Volume(root)
    out = Path(output).resolve()
    separate(v.root, out)
    inventory = discover(v.root)
    chosen = select(inventory['titles'], titles)
    plans = [(row, entries(v, [(r, 'title') for r in row['roots']] +
                           [(r, 'transfer-evidence') for r in row['transfer_tasks']],
                           native_required=native_required))
             for row in chosen]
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
            if e['type'] == 'file' and rel.endswith(('/app.json', '/patch.json')):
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
    if resume and legacy_library(out) and len(reused) == len(plans) and all(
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
            check_resume(v, reused[title], title, es, progress=progress)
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
                        [(r, 'transfer-evidence') for r in row['transfer_tasks']])
        require([stable_entry(e) for e in es] == [stable_entry(e) for e in after],
                'source inventory changed during backup')
        manifest = {**row, 'schema_version': SCHEMA, 'complete': True, 'entries': es}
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
            require(k != NATIVE_INODE and not k.startswith(NATIVE_DIRENT),
                    'synthetic metadata must not be stored as a native xattr')
            base64.b64decode(value, validate=True)
    if 'native_inode' in e:
        native = decode_native_inode(e['native_inode'])
    else:
        native = None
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
                rel in (t+'/d0.pdb', t+'/d1.pdb') and e['type'] == 'file'),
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
                    ('sha256', 'size', 'mode', 'uid', 'gid', 'mtime_ns', 'xattrs', 'native_inode')),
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
            if rel.endswith('.pdb'):
                raw = read_small(fs, rel)
                require(hashlib.sha256(raw).hexdigest() == e['sha256'], 'archive metadata hash mismatch: ' + rel)
                if raw:
                    pdb = PDB.parse(raw)
                    if e['role'] == 'transfer-evidence':
                        require(task_owner(pdb)[0] == title, 'foreign BGFT task evidence')
                else:
                    require(rel.endswith('/f0.pdb'), 'unexpected empty PDB')
            if rel.endswith(('/app.json', '/patch.json')):
                raw = read_small(fs, rel)
                require(hashlib.sha256(raw).hexdigest() == e['sha256'], 'archive metadata hash mismatch: ' + rel)
                data = json.loads(raw)
                verify_package_json(rel, data, by_path)
                expected = data.get('playgoChunkCrcHashValue')
                if expected is not None:
                    crc = rel.rsplit('/', 1)[0] + '/app.crc'
                    require(crc in by_path and by_path[crc].get('sha256','').lower() ==
                            expected.lower(), 'app.crc digest mismatch')
            if rel.endswith('.pbm.backup'):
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
        require(task and set(p for p in by_path if p.startswith(task+'/')) ==
                {task+'/d0.pdb',task+'/d1.pdb'}, 'incomplete BGFT evidence pair')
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


def prepared_pdb(fs, e):
    """Never replay transfer-task registrations. Only detach known PS4 refs."""
    rel = e['path']
    if not rel.endswith('.pdb') or not e['size']:
        return None
    raw = read_small(fs, rel)
    require(hashlib.sha256(raw).hexdigest() == e['sha256'], 'archive metadata hash mismatch: ' + rel)
    pdb = PDB.parse(raw)
    refs = pdb.values(REF_FIELD)
    require(not any(TASK_REF in value and key != REF_FIELD for key,value in pdb.fields),
            'unsupported embedded task reference: ' + rel)
    if not refs:
        return None
    parts = rel.split('/')
    require(len(parts)==6 and parts[:3]==['user','playgo','app'] and
            CONTENT.fullmatch(parts[3]) and parts[4]=='00' and parts[5] in ('d0.pdb','d1.pdb')
            and len(refs)==1 and refs[0].startswith(TASK_REF) and
            TASK_ID.fullmatch(refs[0][len(TASK_REF):].decode('ascii')),
            'unsupported transfer reference: ' + rel)
    require('hardlink_to' not in e and not e['xattrs'], 'cannot rewrite linked/extended PDB')
    return pdb.without_reference(refs[0])


def set_attrs(path, entry):
    os.chown(path, entry['uid'], entry['gid'], follow_symlinks=False)
    os.chmod(path, entry['mode'])
    if entry['xattrs'] is not None:
        for name, value in entry['xattrs'].items():
            os.setxattr(path, name, base64.b64decode(value, validate=True), follow_symlinks=False)
    os.utime(path, ns=(entry['atime_ns'], entry['mtime_ns']), follow_symlinks=False)


def restore(source, output, titles=(), *, dry_run=False, sync=None, progress=None,
            readback=False, resume=False, checkpoint=DEFAULT_INTERVAL,
            journal_path=None, destination_identity=None, native_required=False):
    if progress:
        progress.log('restore: validating manifests and metadata; payload SHA-256 checked during copy')
    v = Volume(output)
    selected = archives(source, titles, progress=progress, hash_payload=False)
    if progress:
        progress.log('restore: checking destination conflicts and available space')
    selected_ids = {m['title_id'] for _,m in selected}
    dirs, files, modified = {}, {}, []
    skipped = []
    for p,m in selected:
        separate(p.resolve(), v.root)
        require(p.stat().st_dev != v.dev, 'archive must be on separate host storage')
        fs = Volume(p / 'filesystem')
        for e in m['entries']:
            rel = e['path']
            if e['role'] == 'transfer-evidence' or rel in TASK_ROOTS or rel.startswith('ps5/user/bgft/') or rel.startswith('user/bgft/'):
                skipped.append(rel)
                continue
            if e['role'] == 'parent' and not any(x['role']=='title' and x['path'].startswith(rel+'/') for x in m['entries']):
                continue
            if e['type'] == 'directory':
                require(rel not in files, 'path conflict: ' + rel)
                if rel in dirs:
                    require(e['role']==dirs[rel]['role']=='parent' and
                            all(e[k]==dirs[rel][k] for k in ('mode','uid','gid','xattrs')),
                            'shared parent attributes conflict')
                else:
                    dirs[rel]=e
            else:
                require(rel not in dirs and rel not in files, 'shared file conflict: ' + rel)
                if native_required and m['title_id'].startswith('CUSA') and package_entry(e):
                    require(all(k in e for k in NATIVE_FIELDS),
                            'legacy PS4 archive lacks native package metadata: ' + rel +
                            '; enrich from original source with backup --resume or import-inode-metadata')
                raw = prepared_pdb(fs,e)
                if raw is not None:
                    modified.append(rel)
                files[rel]=(fs,e,raw)
    if native_required and any('native_inode' in e for e in
                               list(dirs.values())+[e for _,e,_ in files.values()]):
        read_native_attrs(v.root, {'type':'directory','path':'.'}, required=True)
    # Destination title paths must be absent, including stale task registrations.
    for task_parent in TASK_ROOTS:
        for rel in v.children(task_parent):
            pair = v.children(rel)
            require({p.rsplit('/',1)[1] for p in pair} == {'d0.pdb','d1.pdb'},
                    'unknown existing BGFT task: ' + rel)
            owners = [task_owner(PDB.parse(read_small(v,p))) for p in pair]
            require(task_root(rel)==rel and owners[0]==owners[1] and owners[0][0] not in selected_ids,
                    'conflicting or ambiguous destination BGFT task: ' + rel)
    journal_path = Path(journal_path) if journal_path is not None else v.root.with_name(v.root.name + '.psstorage-restore.json')
    separate(v.root, journal_path.resolve())
    binding = {'kind': 'restore', 'destination': destination_identity or identity(v.root),
               'archives': [[str(p), fingerprint(m)] for p,m in selected]}
    journal = Journal(journal_path, binding, resume=resume, interval=checkpoint, inspect=True)
    owned_dirs = set(journal.data['directories'])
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
              'detached_playgo_references': modified,
              'native_inode_entries': sum('native_inode' in e for e in newdirs.values())+
                                      sum('native_inode' in e for _,e,_ in files.values()),
              'native_package_dirents': sum('native_dirent' in e for _,e,_ in files.values()),
              'missing_native_inode_metadata': [rel for rel,e in newdirs.items() if 'native_inode' not in e]+
                                               [rel for rel,(_,e,_) in files.items() if 'native_inode' not in e],
              'unsupported_xattrs': [e['path'] for e in dirs.values() if e['xattrs'] is None]+
                                    [e['path'] for _,e,_ in files.values() if e['xattrs'] is None]}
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
                (v.root/rel).mkdir(mode=0o700)
        sync()
        def priority(item):
            rel,(fs,e,raw)=item
            return (not rel.lower().endswith(('.pkg','.pfs')), 'hardlink_to' in e, rel)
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
                copy_file(fs.path(rel),path,digest,raw=raw,progress=progress,label=rel,readback=False,
                          journal=journal,size=len(raw) if raw is not None else e['size'],sync=sync,
                          prepare=(lambda p: apply_native_inode(p,e)) if 'native_inode' in e else None)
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
            require((stat.S_IMODE(s.st_mode),s.st_uid,s.st_gid,s.st_mtime_ns)==
                    (e['mode'],e['uid'],e['gid'],e['mtime_ns']), 'restored attributes mismatch: '+rel)
            if e['xattrs'] is not None:
                require(all(os.getxattr(p,k,follow_symlinks=False)==base64.b64decode(val)
                            for k,val in e['xattrs'].items()),'restored xattr mismatch: '+rel)
            if 'native_inode' in e:
                require(os.getxattr(p,NATIVE_INODE,follow_symlinks=False)==decode_native_inode(e['native_inode']),
                        'restored Sony inode metadata mismatch: '+rel)
            if 'native_dirent' in e:
                require(os.getxattr(p.parent,NATIVE_DIRENT+p.name,follow_symlinks=False)==bytes([e['native_dirent']]),
                        'restored Sony dirent mismatch: '+rel)
        # No archived transfer task is created by restore. Existing unrelated
        # registrations remain untouched; the preflight rejects selected-title tasks.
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
        yield root,flush
        check()


def import_inode_metadata(source, output, titles=(), *, dry_run=False, allow_mtime_mismatch=False):
    """Enrich legacy package manifests from independently captured native metadata.
    No payload is copied or hashed. A different capture timestamp requires
    explicit opt-in and an exact match of the captured package JSON digest.
    """
    source = Path(source)
    raw = source.read_bytes()
    data = json.loads(raw)
    require(data.get('schema') == 1 and isinstance(data.get('titles'), dict),
            'invalid native metadata evidence')
    ids = sorted(set(titles) if titles else set(data['titles']))
    require(ids and all(t in data['titles'] for t in ids), 'missing title evidence')
    plans = []
    for p,m in archives(output,ids,hash_payload=False):
        rows = data['titles'][m['title_id']]
        require(isinstance(rows,list), 'invalid title evidence')
        by_path = {e['path']:e for e in rows}
        require(len(by_path)==len(rows), 'duplicate evidence path')
        payloads = [e for e in m['entries'] if e['role']=='title' and package_entry(e)]
        require({e['path'] for e in payloads} == set(by_path),
                'capture/manifest package inventory differs: '+m['title_id'])
        mismatches = []
        manifest_paths = {e['path']:e for e in m['entries']}
        for e in payloads:
            x = by_path[e['path']]
            require(x['size']==e['size'], 'capture does not match archive size: '+e['path'])
            if x['mtime_ns'] != e['mtime_ns']:
                sidecar = e['path'].rsplit('.',1)[0]+'.json'
                digest = x.get('package_json_sha256')
                require(allow_mtime_mismatch and isinstance(digest,str) and
                        manifest_paths.get(sidecar,{}).get('sha256')==digest,
                        'capture mtime differs; require matching package JSON and --allow-mtime-mismatch: '+e['path'])
                mismatches.append(e['path'])
            for k in NATIVE_FIELDS:
                require(k in x and (k not in e or e[k]==x[k]),
                        'missing/conflicting native metadata: '+e['path'])
                e[k]=x[k]
        checked={}
        for e in m['entries']:
            validate_entry(e,m['title_id'],checked)
        m['native_metadata_evidence']={'kind':'capture','sha256':hashlib.sha256(raw).hexdigest(),
                                       'label':data.get('label'),'mtime_mismatches':mismatches}
        plans.append((p,m,len(payloads)))
    if not dry_run:
        for p,m,_ in plans:
            atomic_json(p/'manifest.json',m)
    return {'status':'dry-run' if dry_run else 'native-metadata-imported',
            'payload_verification':'not-repeated',
            'titles':[{'title_id':m['title_id'],'packages':n,
                       'mtime_mismatches':m['native_metadata_evidence']['mtime_mismatches']}
                      for _,m,n in plans]}


def apply_package_metadata(source, output, titles, *, sync, dry_run=False,
                           inode_only=False, readback=False, progress=None):
    """Controlled experiment on existing packages: patch format fields, not extents."""
    require(titles, 'explicit title IDs required')
    v = Volume(output)
    plan = []
    for p,m in archives(source,titles,hash_payload=False):
        separate(p.resolve(),v.root)
        require(p.stat().st_dev != v.dev, 'archive must be on separate host storage')
        by_path = {e['path']:e for e in m['entries']}
        for e in m['entries']:
            if e['role']!='title' or not package_entry(e):
                continue
            rel=e['path']
            require(all(k in e for k in NATIVE_FIELDS), 'missing package metadata: '+rel)
            target=v.path(rel)
            require(target.is_file() and target.stat().st_size==e['size'],
                    'destination package size/type mismatch: '+rel)
            sidecar=rel.rsplit('.',1)[0]+'.json'
            require(sidecar in by_path and hash_file(v.path(sidecar))==by_path[sidecar]['sha256'],
                    'destination package JSON mismatch: '+rel)
            if readback:
                require(hash_file(target,progress=progress,label=rel,action='destination hash')==e['sha256'],
                        'destination package hash mismatch: '+rel)
            before=os.getxattr(target,NATIVE_INODE,follow_symlinks=False)
            require(len(before)==40,'invalid destination native inode metadata')
            # Preserve destination birth/change times in this experiment.
            raw=decode_native_inode(e['native_inode'])[:16]+before[16:]
            plan.append((target,e,raw))
    require(plan,'no existing packages selected')
    if not dry_run:
        for target,e,raw in plan:
            os.setxattr(target,NATIVE_INODE,raw,follow_symlinks=False)
            if not inode_only:
                apply_native_dirent(target,e)
        sync()
        for target,e,raw in plan:
            require(os.getxattr(target,NATIVE_INODE,follow_symlinks=False)==raw,
                    'native inode readback mismatch: '+e['path'])
            if not inode_only:
                require(os.getxattr(target.parent,NATIVE_DIRENT+target.name,follow_symlinks=False)==bytes([e['native_dirent']]),
                        'native dirent readback mismatch: '+e['path'])
    return {'status':'dry-run' if dry_run else 'package-metadata-applied',
            'packages':[e['path'] for _,e,_ in plan],
            'dirent_updated':not inode_only,'allocation_relocated':False,
            'payload_verification':'sha256' if readback else 'size-and-package-json'}


def command(args):
    op=args.command
    progress = None if op=='list' or getattr(args, 'quiet', False) else Progress(verbose=getattr(args, 'verbose', False))
    if op=='verify':
        return verify(args.source,args.titles,progress=progress)
    if op=='import-inode-metadata':
        from . import mount as manager
        with manager.backup_locked(args.output):
            return import_inode_metadata(args.source,args.output,args.titles,dry_run=args.dry_run,
                                         allow_mtime_mismatch=args.allow_mtime_mismatch)
    if op=='apply-package-metadata':
        with managed(args.output,writable=True) as (root,flush):
            return apply_package_metadata(args.source,root,args.titles,sync=flush,dry_run=args.dry_run,
                                          inode_only=args.inode_only,readback=args.readback,progress=progress)
    if op=='restore':
        from . import mount as manager
        with managed(args.output,writable=True) as (root,flush):
            return restore(args.source,root,args.titles,dry_run=args.dry_run,sync=flush,
                           progress=progress,readback=args.readback,resume=args.resume,
                           checkpoint=args.checkpoint_mib*1024**2,
                           journal_path=manager.restore_journal(flush.backing, flush.identity),
                           destination_identity=flush.identity,native_required=True)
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
            return backup(root,args.output,args.titles,dry_run=args.dry_run,
                          resume=args.resume,progress=progress,
                          checkpoint=args.checkpoint_mib*1024**2,source_identity=flush.identity,
                          native_required=True)
