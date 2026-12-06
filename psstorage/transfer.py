"""Durable host-side transfer checkpoints for offline, exclusively owned trees."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from .bgft import require, sync_dir

DEFAULT_INTERVAL = 256 * 1024**2
CHUNK = 16 * 1024**2
EMPTY = hashlib.sha256(b'').hexdigest()


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True).encode()).hexdigest()


def identity(path):
    p = Path(path).resolve(strict=True)
    s = p.stat()
    return [str(p), s.st_dev, s.st_ino, s.st_rdev,
            s.st_size if stat.S_ISREG(s.st_mode) else None]


def atomic(path, obj):
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(obj, f, sort_keys=True)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def regular(path):
    s = path.lstat()
    require(stat.S_ISREG(s.st_mode), 'unsafe checkpoint file: ' + str(path))
    return s


class Journal:
    def __init__(self, path, binding, *, resume=False, interval=DEFAULT_INTERVAL,
                 directories=(), inspect=False):
        self.path = Path(path)
        require(isinstance(interval, int) and interval > 0, 'invalid checkpoint interval')
        self.interval = interval
        self.exists = os.path.lexists(self.path)
        if self.exists:
            require(resume, 'unfinished transfer; use --resume: ' + str(self.path))
            regular(self.path)
            self.data = json.loads(self.path.read_text())
            require(self.data.get('schema') == 1 and self.data.get('binding') == binding,
                    'checkpoint belongs to another transfer or changed source: ' + str(self.path))
            require(isinstance(self.data.get('files'), dict) and
                    isinstance(self.data.get('directories'), list), 'invalid transfer journal')
        else:
            self.data = {'schema': 1, 'binding': binding, 'files': {},
                         'directories': sorted(directories)}
            if not inspect:
                self.save()

    def save(self):
        atomic(self.path, self.data)

    def remove(self):
        self.path.unlink(missing_ok=True)
        sync_dir(self.path.parent)

    def record(self, key):
        return self.data['files'].get(key)

    def offset(self, key, size, digest=None):
        rec = self.record(key)
        if rec is None:
            return 0
        require(rec.get('size') == size and rec.get('expected') == digest and
                isinstance(rec.get('offset'), int) and 0 <= rec['offset'] <= size and
                isinstance(rec.get('complete'), bool) and
                re.fullmatch('[0-9a-f]{64}', rec.get('sha256', '')) is not None and
                (not rec['complete'] or rec['offset'] == size),
                'invalid checkpoint: ' + key)
        if rec['complete'] and digest is not None:
            require(rec['sha256'] == digest, 'completed checkpoint digest mismatch: ' + key)
        return rec['offset']

    def copy(self, source, dest, key, size, expected=None, raw=None, *,
             progress=None, sync=None, chunk=CHUNK, prepare=None):
        """Resume at the last durable offset; never serialize hashlib internals."""
        dest = Path(dest)
        rec = self.record(key)
        offset = self.offset(key, size, expected)
        exists = os.path.lexists(dest)
        if rec is None:
            require(not exists, 'unowned destination file: ' + key)
            rec = {'size': size, 'expected': expected, 'offset': 0,
                   'sha256': EMPTY, 'complete': False, 'inode': None}
            self.data['files'][key] = rec
            self.save()  # durable creation intent before touching destination
        if exists:
            st = regular(dest)
            require(offset <= st.st_size <= size and
                    (rec['inode'] is None or st.st_ino == rec['inode']),
                    'checkpoint destination changed: ' + key)
            if rec['complete']:
                require(st.st_size == size and rec['inode'] == st.st_ino,
                        'completed destination changed: ' + key)
                if progress:
                    progress.log('resume: already durable ' + key)
                    progress.start_file('reuse', key, size)
                    progress.advance(size)
                    progress.finish_file()
                return rec['sha256']
        else:
            require(offset == 0 and rec['inode'] is None and not rec['complete'],
                    'checkpoint destination missing: ' + key)
        h = hashlib.sha256()
        prefix = hashlib.sha256()
        inp = (io.BytesIO(raw) if raw is not None else
               os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), 'rb'))
        with inp:
            before = None if raw is not None else os.fstat(inp.fileno())
            require(len(raw) == size if raw is not None else
                    stat.S_ISREG(before.st_mode) and before.st_size == size,
                    'source size or type changed: ' + key)
            if exists and offset:
                # Rebuild whole-file SHA state and independently check durable
                # destination prefix. No data from the prefix is rewritten.
                with os.fdopen(os.open(dest, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as old:
                    left = offset
                    while left:
                        n = min(chunk, left)
                        a, b = inp.read(n), old.read(n)
                        require(len(a) == len(b) == n, 'short checkpoint prefix: ' + key)
                        h.update(a)
                        prefix.update(b)
                        left -= n
                require(h.hexdigest() == prefix.hexdigest() == rec['sha256'],
                        'checkpoint prefix hash mismatch: ' + key)
            elif offset == 0:
                require(rec['sha256'] == EMPTY, 'invalid empty checkpoint: ' + key)
            if progress:
                if exists:
                    progress.log(f'resume: {key} at {offset} bytes')
                progress.start_file('copy', key, size)
                if offset:
                    progress.advance(offset)
            flags = os.O_WRONLY | os.O_NOFOLLOW | (0 if exists else os.O_CREAT | os.O_EXCL)
            with os.fdopen(os.open(dest, flags, 0o600), 'wb') as out:
                st = os.fstat(out.fileno())
                require(stat.S_ISREG(st.st_mode) and
                        (rec['inode'] is None or rec['inode'] == st.st_ino),
                        'checkpoint destination replaced: ' + key)
                # Uncommitted suffix may exist after interruption. Discard it.
                if st.st_size != offset:
                    out.truncate(offset)
                out.seek(offset)
                # Select the native allocation class before the first payload
                # write. Existing durable prefixes are never relocated.
                if prepare is not None:
                    prepare(dest)
                pos = offset
                def checkpoint(complete):
                    out.flush()
                    os.fsync(out.fileno())
                    if sync is not None:
                        sync()
                    else:
                        sync_dir(dest.parent)
                    rec.update(offset=pos, sha256=h.hexdigest(), inode=st.st_ino,
                               complete=complete)
                    self.save()
                # Bind the newly created file even before the first large chunk.
                if rec['inode'] is None:
                    checkpoint(False)
                # One bounded read-ahead buffer overlaps source I/O with
                # destination writes and hashing. Only this thread advances
                # the written offset, digest, progress and durable journal.
                # Join the reader before closing inp, including on failure.
                def next_size(at):
                    return min(chunk, size - at, self.interval - at % self.interval)

                pipeline = raw is None and size - pos > chunk
                with (ThreadPoolExecutor(max_workers=1, thread_name_prefix='psstorage-read')
                      if pipeline else nullcontext(None)) as reader:
                    future = reader.submit(inp.read, next_size(pos)) if reader else None
                    while pos < size:
                        n = next_size(pos)
                        data = future.result() if future is not None else inp.read(n)
                        require(len(data) == n, 'short source read: ' + key)
                        following = pos + n
                        # Prefetch can cross a checkpoint, but never publishes
                        # a digest or a durable offset ahead of the writer.
                        future = (reader.submit(inp.read, next_size(following))
                                  if reader and following < size else None)
                        require(out.write(data) == n, 'short destination write: ' + key)
                        h.update(data)
                        pos = following
                        if progress:
                            progress.advance(n)
                        if pos < size and pos % self.interval == 0:
                            checkpoint(False)
                if before is not None:
                    after = os.fstat(inp.fileno())
                    require((before.st_ino, before.st_size, before.st_mtime_ns) ==
                            (after.st_ino, after.st_size, after.st_mtime_ns),
                            'source changed during copy: ' + key)
                digest = h.hexdigest()
                require(expected is None or digest == expected, 'source hash mismatch: ' + str(source))
                checkpoint(True)
            if progress:
                progress.finish_file()
            return digest
