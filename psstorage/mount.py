"""Manage loop, dm-crypt and fuse-ufs resources on Linux.

State contains resource identifiers, never encryption keys. Run as root.
"""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
import uuid
from .block import RawReader
from .extended import derive, inspect, read_master
from .ufs import MAGIC_OFFSET, SB_OFFSET, MAGIC

STATE = Path('/run/psstorage')


def run(*args, data=None):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False)
    if result.returncode:
        error = result.stderr.decode(errors='replace').strip()
        raise RuntimeError(f'{args[0]} failed ({result.returncode}): {error}')
    return result.stdout.decode(errors='replace').strip()


@contextlib.contextmanager
def locked():
    if os.geteuid() != 0:
        raise PermissionError('mount management requires root; use sudo with the venv Python')
    STATE.mkdir(mode=0o700, exist_ok=True)
    s = STATE.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o077:
        raise RuntimeError(f'unsafe state directory: {STATE}')
    with (STATE / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def record_path(target):
    return STATE / (hashlib.sha256(os.fsencode(target)).hexdigest() + '.json')


def save(path, state):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(state, f, indent=2)
    tmp.replace(path)


def unescape(value):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)


def mounted(target):
    # Exact mountpoint match; findmnt --target would also match its parent.
    with open('/proc/self/mountinfo') as f:
        matches = []
        for line in f:
            left, right = line.rstrip('\n').split(' - ', 1)
            fields = left.split()
            if unescape(fields[4]) == target:
                matches.append({'id': fields[0], 'source': unescape(right.split()[1]),
                                'options': fields[5].split(','), 'type': right.split()[0]})
        if len(matches) > 1:
            raise RuntimeError(f'stacked mounts at {target}; refusing to manage')
        return matches[0] if matches else None


def loop_info(loop):
    result = json.loads(run('losetup', '--list', '--json', '--output',
                            'NAME,BACK-FILE,RO'))
    return next((x for x in result['loopdevices'] if x['name'] == loop), None)


def cleanup(path, state):
    """Release in reverse order. Retain recovery state on any error."""
    target = state['target']
    current = mounted(target) if target is not None else None
    if current:
        if current['id'] != state.get('mount_id'):
            raise RuntimeError(f'unrecognized mount at {target}; refusing to unmount')
        run('umount', '--', target)
        if mounted(target):
            raise RuntimeError(f'{target} is still mounted')
    state['mount_id'] = None
    save(path, state)
    if state['mapped']:
        if os.path.exists('/dev/mapper/' + state['name']):
            run('cryptsetup', 'close', state['name'])
        state['mapped'] = False
        save(path, state)
    if state['loop']:
        info = loop_info(state['loop'])
        if info is not None:
            if info['back-file'] != state['source']:
                raise RuntimeError('loop backing path changed; refusing to detach')
            run('losetup', '--detach', state['loop'])
        state['loop'] = None
        save(path, state)
    path.unlink()
    path.with_suffix('.log').unlink(missing_ok=True)


def prepare_source(source, read_write):
    """Validate source and reject conflicting managed or loop attachments."""
    for command in ('losetup', 'cryptsetup'):
        if not shutil.which(command):
            raise RuntimeError(f'missing dependency: {command}')
    source_stat = os.stat(source)
    is_image = stat.S_ISREG(source_stat.st_mode)
    if read_write:
        if not is_image:
            raise ValueError('experimental --rw requires a regular disk image')
        if not source_stat.st_mode & 0o222:
            raise ValueError('image has no write permission bits; use a disposable writable clone')
        if run('losetup', '-j', source):
            raise RuntimeError('image already has a loop device; release it before --rw')
    # Prevent a second managed mount while a writer exists (including hardlink aliases).
    for existing in STATE.glob('*.json'):
        other = json.loads(existing.read_text())
        if read_write or other.get('read_write', False):
            try:
                same = os.path.samefile(source, other['source'])
            except FileNotFoundError:
                same = False
            if same:
                raise RuntimeError('source already managed; unmount it before sharing a writable image')
    with RawReader(source) as reader:
        key = derive(reader, read_master())
        inspect(reader, key)
    return is_image, key


def map_source(path, state, is_image, key):
    """Create only the backing devices; caller owns rollback and state."""
    source = state['source']
    read_write = state['read_write']
    device = source
    if is_image:
        loop_opts = [] if read_write else ['--read-only']
        state['loop'] = run('losetup', '--find', '--show', *loop_opts, '--', source)
        save(path, state)
        device = state['loop']
    crypt_opts = [] if read_write else ['--readonly']
    run('cryptsetup', 'open', '--type', 'plain', '--cipher', 'aes-xts-plain64',
        '--key-size', '256', '--sector-size', '512', '--hash', 'plain',
        '--key-file', '-', *crypt_opts, device, state['name'], data=key)
    state['mapped'] = True
    save(path, state)
    mapper = '/dev/mapper/' + state['name']
    with RawReader(mapper) as reader:
        if reader.read_at(SB_OFFSET + MAGIC_OFFSET, 4) != MAGIC.to_bytes(4, 'little'):
            raise RuntimeError('mapped device superblock verification failed')
    return mapper


def mapper_record(name):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', name):
        raise ValueError('invalid mapper name')
    return record_path('mapper:' + name)


def open_mapping(source, name, *, read_write=False):
    """Create a managed mapping without mounting a filesystem."""
    source = os.path.realpath(source)
    with locked():
        path = mapper_record(name)
        mapper = '/dev/mapper/' + name
        if path.exists() or os.path.lexists(mapper):
            raise RuntimeError('mapper name already in use; inspect status first')
        for existing in STATE.glob('*.json'):
            if json.loads(existing.read_text())['name'] == name:
                raise RuntimeError('mapper name already managed; inspect status first')
        is_image, key = prepare_source(source, read_write)
        state = {'source': source, 'target': None, 'name': name,
                 'loop': None, 'mapped': False, 'mount_id': None,
                 'read_write': read_write, 'mapper': mapper}
        save(path, state)
        try:
            map_source(path, state, is_image, key)
        except BaseException as original:
            try:
                cleanup(path, state)
            except Exception as failure:
                raise RuntimeError(f'open failed: {original}; cleanup failed: {failure}; '
                                   f'recovery record: {path}') from original
            raise
        return state


def close_mapping(name):
    """Close only a standalone managed mapper, never unmount external FUSE."""
    with locked():
        path = mapper_record(name)
        if not path.exists():
            raise ValueError(f'no standalone managed mapper named {name}')
        state = json.loads(path.read_text())
        if state.get('target') is not None or state['name'] != name:
            raise RuntimeError('unexpected mapping record; refusing to close')
        # cryptsetup close refuses a busy mapping. Keep state/loop on failure.
        cleanup(path, state)


def mount(source, target, fuse_bin=None, allow_other=False, *, read_write=False):
    source = os.path.realpath(source)
    target = os.path.realpath(target)
    with locked():
        path = record_path(target)
        if path.exists() or mounted(target):
            raise RuntimeError('mountpoint already managed or mounted; inspect status first')
        if not os.path.isdir(target) or os.listdir(target):
            raise ValueError('mountpoint must be an existing empty directory')
        fuse = shutil.which(fuse_bin or 'fuse-ufs') or (shutil.which('fuse-ufs-bin') if not fuse_bin else None)
        if not fuse:
            raise RuntimeError('fuse-ufs not found; specify --fuse-bin /path/to/fuse-ufs-bin')
        if not shutil.which('umount'):
            raise RuntimeError('missing dependency: umount')
        is_image, key = prepare_source(source, read_write)
        state = {'source': source, 'target': target, 'name': 'psstorage-' + uuid.uuid4().hex,
                 'loop': None, 'mapped': False, 'mount_id': None, 'read_write': read_write}
        save(path, state)
        try:
            mapper = map_source(path, state, is_image, key)
            mode = 'rw' if read_write else 'ro'
            opts = mode + ',nodev,nosuid,noexec' + (',allow_other' if allow_other else '')
            # Upstream uses FSName("fusefs"), Subtype("ufs"). Its daemon mode
            # exits before mounting, so keep the foreground child and poll.
            log = path.with_suffix('.log')
            child = None
            try:
                with log.open('ab') as output:
                    child = subprocess.Popen([fuse, '-f', '-o', opts, mapper, target],
                                             stdin=subprocess.DEVNULL, stdout=output,
                                             stderr=output, start_new_session=True)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    current = mounted(target)
                    if current:
                        if current['source'] != 'fusefs' or current['type'] != 'fuse.ufs':
                            raise RuntimeError('unexpected filesystem at mountpoint')
                        state['mount_id'] = current['id']
                        save(path, state)
                        if mode not in current['options']:
                            raise RuntimeError(f'FUSE mount did not use requested {mode} mode')
                        break
                    if child.poll() is not None:
                        raise RuntimeError(f'fuse-ufs exited ({child.returncode}): '
                                           + log.read_text(errors='replace')[-4096:])
                    time.sleep(0.1)
                else:
                    raise RuntimeError('timed out waiting for FUSE mount')
            except BaseException:
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                current = mounted(target)
                if current and current['source'] == 'fusefs' and current['type'] == 'fuse.ufs':
                    state['mount_id'] = current['id']
                    save(path, state)
                raise
        except BaseException as original:
            try:
                cleanup(path, state)
            except Exception as failure:
                raise RuntimeError(f'mount failed: {original}; cleanup failed: {failure}; '
                                   f'recovery record: {path}') from original
            raise
        return state


def unmount(target):
    target = os.path.realpath(target)
    with locked():
        path = record_path(target)
        if not path.exists():
            raise ValueError(f'no managed mount at {target}')
        cleanup(path, json.loads(path.read_text()))


def status():
    with locked():
        records = []
        for path in sorted(STATE.glob('*.json')):
            state = json.loads(path.read_text())
            current = mounted(state['target']) if state['target'] is not None else None
            state['mounted'] = bool(current and current['id'] == state['mount_id'])
            state['mapper'] = '/dev/mapper/' + state['name']
            state['mapper_present'] = os.path.exists('/dev/mapper/' + state['name'])
            records.append(state)
        return records
