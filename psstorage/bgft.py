"""Conservative post-transfer BGFT reconciliation on an offline SonyUFS mount.

Only explicitly completed titles with no remaining application/patch/DLC files
are eligible. Preserve originals off-volume before changing any metadata.
The caller is responsible for independently verifying the destination payload.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import tempfile

TITLE = re.compile(r'(?:CUSA|PPSA)[0-9]{5}')
TASK_ID = re.compile(r'[0-9a-fA-F]{8}')
CONTENT = re.compile(r'[A-Z]{2}[0-9]{4}-((?:CUSA|PPSA)[0-9]{5})_[0-9]{2}-[A-Z0-9]{16}')
TASK = 'user/bgft/task'
TASK_REF = b'/mnt/ext0/user/bgft/task/'
REF_FIELD = 0xf431a
MAX_PDB = 16 * 1024 * 1024
PAYLOAD_ROOTS = tuple(p + 'user/' + k for p in ('', 'ps5/') for k in
                      ('app', 'patch', 'addcont', 'addcont_nest', 'appmeta'))
PDB_ROOTS = ('user/playgo', 'ps5/user/playgo', 'user/app', 'ps5/user/app',
             'user/patch', 'ps5/user/patch', 'user/appmeta', 'ps5/user/appmeta',
             'system_data/playgo', 'ps5/system_data/playgo',
             'user/addcont', 'ps5/user/addcont',
             'user/addcont_nest', 'ps5/user/addcont_nest')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def crc32c(data):
    c = 0xffffffff
    for byte in data:
        c ^= byte
        for _ in range(8):
            c = (c >> 1) ^ (0x82f63b78 if c & 1 else 0)
    return c ^ 0xffffffff


@dataclass(frozen=True)
class PDB:
    version: int
    fields: tuple
    secondary_lengths: tuple = ()  # (field index, original second length)

    @classmethod
    def parse(cls, raw):
        require(4 <= len(raw) <= MAX_PDB, 'invalid PDB length')
        version, = struct.unpack_from('<I', raw)
        require(version in (0, 1), 'unsupported PDB version')
        end = len(raw) - (4 if version == 1 else 0)
        require(end >= 4, 'truncated PDB')
        if version == 1:
            require(crc32c(raw[:end]) == struct.unpack_from('<I', raw, end)[0],
                    'PDB CRC32C mismatch')
        fields = []
        secondary = []
        pos = 4
        while pos < end:
            require(end - pos >= 12, 'truncated PDB field header')
            key, a, b = struct.unpack_from('<III', raw, pos)
            pos += 12
            require(b <= a <= end - pos, 'unsupported PDB field length')
            if a != b:
                secondary.append((len(fields), b))
            fields.append((key, raw[pos:pos+a]))
            pos += a
        return cls(version, tuple(fields), tuple(secondary))

    def values(self, key):
        return [v for k, v in self.fields if k == key]

    def meaningful_values(self, key):
        # Candidate logical-length view; raw values are authoritative.
        lengths = dict(self.secondary_lengths)
        return [v[:lengths.get(i,len(v))] for i,(k,v) in enumerate(self.fields) if k==key]

    def encode(self):
        lengths = dict(self.secondary_lengths)
        require(len(lengths)==len(self.secondary_lengths) and all(
            0 <= i < len(self.fields) and 0 <= n <= len(self.fields[i][1])
            for i,n in lengths.items()), 'invalid PDB secondary length')
        raw = struct.pack('<I', self.version) + b''.join(
            struct.pack('<III', k, len(v), lengths.get(i,len(v))) + v
            for i,(k,v) in enumerate(self.fields))
        return raw + struct.pack('<I', crc32c(raw)) if self.version == 1 else raw

    def without_reference(self, ref):
        require(self.version == 1 and self.values(REF_FIELD) == [ref],
                'ambiguous or unsupported PlayGo task reference')
        lengths = dict(self.secondary_lengths)
        fields, secondary = [], []
        for i,(k,v) in enumerate(self.fields):
            if k == REF_FIELD:
                require(lengths.get(i,len(v)) == len(v), 'unsupported reference length')
                continue
            if i in lengths:
                secondary.append((len(fields),lengths[i]))
            fields.append((k,v))
        return PDB(self.version,tuple(fields),tuple(secondary)).encode()


@dataclass(frozen=True)
class Original:
    path: str
    raw: bytes
    mode: int
    uid: int
    gid: int
    atime_ns: int
    mtime_ns: int
    inode: int

    @property
    def digest(self):
        return hashlib.sha256(self.raw).hexdigest()


@dataclass(frozen=True)
class Plan:
    titles: tuple
    tasks: tuple
    originals: tuple
    rewrites: tuple

    def report(self):
        return {'completed_titles': list(self.titles), 'remove_tasks': list(self.tasks),
                'detach_references': [p for p, _ in self.rewrites],
                'originals': [{'path': o.path, 'size': len(o.raw), 'sha256': o.digest}
                              for o in self.originals]}


class Volume:
    """Reject symlinks, special files and nested mounts in inspected trees."""
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        require(self.root.is_dir(), 'volume is not a directory')
        self.dev = self.root.stat().st_dev

    def path(self, rel, missing=False):
        parts = rel.split('/')
        require(all(p not in ('', '.', '..') for p in parts), 'unsafe relative path')
        current = self.root
        for i, part in enumerate(parts):
            current /= part
            try:
                s = current.lstat()
            except FileNotFoundError:
                if missing:
                    return None
                raise
            require(s.st_dev == self.dev and not stat.S_ISLNK(s.st_mode),
                    f'unsafe path: {current}')
            require(stat.S_ISDIR(s.st_mode) if i < len(parts)-1 else
                    (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode)),
                    f'unsupported path type: {current}')
        return current

    def children(self, rel):
        p = self.path(rel, missing=True)
        if p is None:
            return []
        require(p.is_dir(), f'expected directory: {rel}')
        return [rel + '/' + c.name for c in sorted(p.iterdir())]

    def files(self, rel):
        p = self.path(rel, missing=True)
        if p is None:
            return
        if p.is_file():
            yield rel
        else:
            for c in self.children(rel):
                yield from self.files(c)

    def original(self, rel):
        p = self.path(rel)
        with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
            s = os.fstat(f.fileno())
            require(stat.S_ISREG(s.st_mode) and s.st_dev == self.dev and
                    s.st_size <= MAX_PDB and s.st_nlink == 1, f'unsupported PDB: {rel}')
            raw = f.read(MAX_PDB + 1)
            require(len(raw) == s.st_size, f'PDB changed while reading: {rel}')
        return Original(rel, raw, stat.S_IMODE(s.st_mode), s.st_uid, s.st_gid,
                        s.st_atime_ns, s.st_mtime_ns, s.st_ino)

    def has_payload(self, title):
        # Fail closed even on leftover regular metadata in an application tree.
        for parent in PAYLOAD_ROOTS:
            if next(self.files(parent + '/' + title), None) is not None:
                return True
        return False


def task_owner(pdb):
    require(pdb.version == 0, 'unexpected BGFT PDB version')
    titles, contents = pdb.values(0x7c), pdb.values(0x74)
    require(len(titles) == len(contents) == 1, 'ambiguous BGFT identity')
    title, content = titles[0].decode('ascii'), contents[0].decode('ascii')
    match = CONTENT.fullmatch(content)
    require(TITLE.fullmatch(title) and match and match[1] == title,
            'inconsistent BGFT title/content identity')
    return title, content


def task_records(v, rel):
    """Accept flat regular-file inventories, but require consistent PDB ownership."""
    require(TASK_ID.fullmatch(rel.rsplit('/',1)[1]), 'unrecognized task ID')
    paths = v.children(rel)
    require({rel+'/d0.pdb',rel+'/d1.pdb'} <= set(paths) and
            all(v.path(p).is_file() for p in paths), 'unrecognized task inventory')
    records = [PDB.parse(v.original(rel+'/'+name).raw) for name in ('d0.pdb','d1.pdb')]
    owner = task_owner(records[0])
    require(task_owner(records[1]) == owner, 'conflicting task owners')
    return paths, records, owner


def plan_cleanup(root, completed_titles):
    """Pure planning except ordinary read access (which may update atime)."""
    v = Volume(root)
    titles = tuple(sorted(set(completed_titles)))
    require(titles and all(TITLE.fullmatch(t) for t in titles), 'explicit completed title IDs required')
    for title in titles:
        require(not v.has_payload(title), f'{title}: files remain in application/patch/DLC/appmeta tree')

    tasks = []
    originals = []
    # Unknown task layout blocks cleanup, even if it may belong to another title.
    for rel in v.children(TASK):
        require(TASK_ID.fullmatch(rel.rsplit('/', 1)[1]), f'unknown task entry: {rel}')
        paths = v.children(rel)
        require({p.rsplit('/', 1)[1] for p in paths} == {'d0.pdb', 'd1.pdb'},
                f'unknown BGFT task inventory: {rel}')
        pair = [v.original(p) for p in paths]
        owners = [task_owner(PDB.parse(o.raw)) for o in pair]
        require(owners[0] == owners[1], f'conflicting BGFT task owners: {rel}')
        if owners[0][0] in titles:
            tasks.append(rel)
            originals.extend(pair)
    refs = {TASK_REF + t.rsplit('/', 1)[1].encode() for t in tasks}
    rewrites = []
    if refs:
        for parent in PDB_ROOTS:
            for rel in v.files(parent):
                if not rel.lower().endswith('.pdb'):
                    continue
                original = v.original(rel)
                if not original.raw:
                    require(rel.endswith('/f0.pdb'), f'unknown empty PDB: {rel}')
                    continue
                pdb = PDB.parse(original.raw)
                matches = [ref for ref in refs if ref in pdb.values(REF_FIELD)]
                # Refuse references hidden in another field or unsupported encoding.
                for ref in refs:
                    require(not any(ref in value and
                                    (key != REF_FIELD or value != ref)
                                    for key, value in pdb.fields),
                            f'unknown reference representation: {rel}')
                if not matches:
                    continue
                require(len(matches) == 1, f'ambiguous task references: {rel}')
                # Only the native SG13 -> SG14 PS4 PlayGo transformation is
                # established. Other references require manual review.
                parts = rel.split('/')
                owner = CONTENT.fullmatch(parts[3]) if len(parts) == 6 else None
                require(parts[:3] == ['user', 'playgo', 'app'] and owner and
                        parts[4] == '00' and parts[5] in ('d0.pdb', 'd1.pdb') and
                        owner[1] not in titles and v.has_payload(owner[1]),
                        f'unsupported or ambiguous surviving reference: {rel}')
                require(not os.listxattr(v.path(rel), follow_symlinks=False),
                        f'cannot safely replace PDB with extended attributes: {rel}')
                rewrites.append((rel, pdb.without_reference(matches[0])))
                originals.append(original)
    return Plan(titles, tuple(tasks), tuple(originals), tuple(rewrites))


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_evidence(v, plan, evidence):
    dest = Path(evidence).absolute()
    parent = dest.parent.resolve(strict=True)
    require(parent != v.root and v.root not in parent.parents and
            parent.stat().st_dev != v.dev, 'evidence must be on separate host storage')
    dest = parent / dest.name
    dest.mkdir(mode=0o700, exist_ok=False)
    manifest = plan.report()
    for o, row in zip(plan.originals, manifest['originals']):
        path = dest / o.path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open('xb') as f:
            f.write(o.raw)
            f.flush()
            os.fsync(f.fileno())
        require(hashlib.sha256(path.read_bytes()).hexdigest() == o.digest,
                f'evidence verification failed: {o.path}')
        row.update(mode=o.mode, uid=o.uid, gid=o.gid, atime_ns=o.atime_ns,
                   mtime_ns=o.mtime_ns, inode=o.inode)
    with (dest / 'manifest.json').open('x') as f:
        json.dump(manifest, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    for directory, _, _ in os.walk(dest, topdown=False):
        sync_dir(directory)
    sync_dir(parent)
    return dest


def replace_pdb(v, original, raw):
    path = v.path(original.path)
    fd, tmp = tempfile.mkstemp(prefix='.psstorage-bgft-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fchown(f.fileno(), original.uid, original.gid)
            os.fchmod(f.fileno(), original.mode)
            os.utime(f.fileno(), ns=(original.atime_ns, original.mtime_ns))
            os.fsync(f.fileno())
        require(v.original(original.path).raw == original.raw, 'PDB changed before replacement')
        os.replace(tmp, path)
        require(v.original(original.path).raw == raw, 'rewritten PDB verification failed')
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def finalize_transfer(root, completed_titles, *, destination_verified, evidence_dir, sync):
    """Call only after successful durable destination verification and source removal.

    Caller owns the offline writable mount exclusively for this entire call.
    sync must flush the backing filesystem and raise on failure. On failure
    after mutation the disposable clone is invalid until inspected; no
    automatic rollback is attempted. Evidence is durable before mutation.
    """
    require(destination_verified is True, 'destination must be independently verified first')
    v = Volume(root)
    plan = plan_cleanup(v.root, completed_titles)
    if not plan.tasks:
        return {**plan.report(), 'status': 'already-clean'}
    evidence = write_evidence(v, plan, evidence_dir)
    # Revalidate after archiving. Compare identity, data and intended edits,
    # ignoring atime changes caused by the scan itself.
    current = plan_cleanup(v.root, completed_titles)
    require(current.report() == plan.report() and
            [(o.inode, o.mode, o.uid, o.gid, o.mtime_ns) for o in current.originals] ==
            [(o.inode, o.mode, o.uid, o.gid, o.mtime_ns) for o in plan.originals],
            'metadata changed since evidence capture')
    originals = {o.path: o for o in plan.originals}
    # Never remove a task while a known surviving PlayGo reference points at it.
    for rel, raw in plan.rewrites:
        replace_pdb(v, originals[rel], raw)
    sync()
    for task in plan.tasks:
        expected = {p for p in originals if p.startswith(task + '/')}
        require(set(v.children(task)) == expected, 'task directory changed')
        for rel in sorted(expected):
            actual = v.original(rel)
            require(actual.raw == originals[rel].raw and actual.inode == originals[rel].inode,
                    'task changed before deletion')
        for rel in sorted(expected):
            v.path(rel).unlink()
        v.path(task).rmdir()
    sync()
    require(not plan_cleanup(v.root, completed_titles).tasks, 'BGFT cleanup incomplete')
    for rel, raw in plan.rewrites:
        require(v.original(rel).raw == raw, 'PlayGo postcondition failed')
    return {**plan.report(), 'status': 'cleaned', 'evidence': str(evidence)}


def managed_cleanup(source, titles, *, apply=False, destination_verified=False,
                    evidence_dir=None):
    from . import mount as manager
    root = str(Path(source).resolve(strict=True))
    with manager.mount_locked(root, shared=not apply):
        state = json.loads(manager.record_path(root).read_text())
        current = manager.mounted(root)
        require(current and current['id'] == state['mount_id'] and
                current['type'] == 'fuse.ufs' and current['source'] == 'fusefs' and
                state['target'] == root and state['mapped'], 'not the intended managed SonyUFS mount')
        if not apply:
            return {**plan_cleanup(root, titles).report(), 'status': 'dry-run'}
        require(state['read_write'] and 'rw' in current['options'] and
                state['loop'] and Path(state['source']).is_file(),
                'cleanup requires a managed writable disposable image')
        require(evidence_dir is not None, '--evidence-dir is required for --apply')
        def flush():
            now = manager.mounted(root)
            require(now and now['id'] == state['mount_id'] and 'rw' in now['options'],
                    'mount changed during cleanup')
            manager.run('sync', '-f', root)
        return finalize_transfer(root, titles, destination_verified=destination_verified,
                                 evidence_dir=evidence_dir, sync=flush)
