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
import sys
import time
import uuid
from .block import RawReader
from .extended import derive, inspect, read_master, prepare_capacity_update, apply_capacity_update
from .ufs import MAGIC_OFFSET, SB_OFFSET, MAGIC

STATE = Path('/run/psstorage')
JOURNALS = Path('/var/lib/psstorage')


def run(*args, data=None):
    result = subprocess.run(args, input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=False)
    if result.returncode:
        error = result.stderr.decode(errors='replace').strip()
        raise RuntimeError(f'{args[0]} failed ({result.returncode}): {error}')
    return result.stdout.decode(errors='replace').strip()


def check_state_dir():
    if os.geteuid() != 0:
        raise PermissionError('mount management requires root; use sudo with the venv Python')
    STATE.mkdir(mode=0o700, exist_ok=True)
    s = STATE.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o077:
        raise RuntimeError(f'unsafe state directory: {STATE}')


@contextlib.contextmanager
def file_lock(path, *, shared=False):
    # Keep lock files permanently: unlinking a held lock can split its identity.
    with path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def locked(*, shared=False):
    """Short registry/resource-allocation lock, not an operation lease."""
    check_state_dir()
    with file_lock(STATE / '.lock', shared=shared):
        yield


@contextlib.contextmanager
def backup_locked(output):
    """Serialize archive publication to one canonical output directory."""
    check_state_dir()
    key = hashlib.sha256(os.fsencode(os.path.realpath(output))).hexdigest()
    with file_lock(STATE / ('.backup-' + key + '.lock')):
        yield


def record_path(target):
    return STATE / (hashlib.sha256(os.fsencode(target)).hexdigest() + '.json')


@contextlib.contextmanager
def mount_locked(target, *, shared=False):
    """Protect one canonical mountpoint for the entire operation.

    Acquire before the registry lock; never wait for a mount lease while
    holding the registry lock. Retain lock files across unmount/remount.
    """
    check_state_dir()
    path = record_path(os.path.realpath(target)).with_suffix('.lease')
    with file_lock(path, shared=shared):
        yield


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


def process_start(pid):
    """Linux process start identity; None if exited or zombie."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except FileNotFoundError:
        return None
    if fields[0] in ('Z', 'X', 'x'):
        return None
    return fields[19]


def shutdown_status_path(path, state):
    return path.with_name(state['name'] + '.shutdown')


def wait_for_fuse(path, state, timeout=300):
    """Wait for the original driver to exit, then verify its clean ack."""
    pid, start = state.get('fuse_pid'), state.get('fuse_start')
    if pid is not None and start is not None:
        deadline = time.monotonic() + timeout
        announced = False
        while process_start(pid) == start:
            if not announced:
                print('Waiting for FUSE final synchronization and shutdown...', file=sys.stderr)
                announced = True
            if time.monotonic() >= deadline:
                raise RuntimeError(f'FUSE process {pid} has not exited; retry unmount after shutdown')
            time.sleep(0.25)
    if state.get('shutdown_required') and not state.get('shutdown_confirmed'):
        marker = shutdown_status_path(path, state)
        try:
            clean = marker.read_bytes() == b'clean\n'
        except FileNotFoundError:
            clean = False
        if not clean:
            raise RuntimeError('FUSE exited without clean shutdown acknowledgement; '
                               f'mapping and recovery record retained; inspect {path.with_suffix(".log")}')
        state['shutdown_confirmed'] = True
        save(path, state)


def cleanup(path, state):
    """Release in reverse order. Retain recovery state on any error."""
    target = state['target']
    current = None if state.get('mapper_only') else mounted(target)
    if current:
        if current['id'] != state.get('mount_id'):
            raise RuntimeError(f'unrecognized mount at {target}; refusing to unmount')
        run('umount', '--', target)
        if mounted(target):
            raise RuntimeError(f'{target} is still mounted')
    state['mount_id'] = None
    save(path, state)
    if not state.get('mapper_only'):
        wait_for_fuse(path, state)
    # Only a successfully mounted, cleanly shut down Sony writer may publish
    # plaintext capacity accounting. Save the plan before closing the mapper
    # so a failed detach or raw update is retryable.
    if (state.get('read_write') and state.get('profile') == 'ps5' and
            state.get('shutdown_confirmed') and state['mapped'] and
            'capacity_update' not in state):
        mapper = '/dev/mapper/' + state['name']
        with RawReader(state['source']) as raw, RawReader(mapper) as mapped:
            state['capacity_update'] = prepare_capacity_update(raw, mapped)
        save(path, state)
        if state['capacity_update'] is None:
            print('Sony plaintext capacity record not recognized; leaving it unchanged.', file=sys.stderr)
    if state['mapped']:
        mapper = '/dev/mapper/' + state['name']
        if os.path.exists(mapper):
            if state.get('mapper_only') and state.get('read_write'):
                # Refuse dependent mounts before flushing/closing a raw writer.
                check_block_write(mapper)
                run('blockdev', '--flushbufs', mapper)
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
    if state.get('capacity_update') is not None:
        if stat.S_ISBLK(os.stat(state['source']).st_mode):
            check_block_write(state['source'])
        else:
            if run('losetup', '-j', state['source']):
                raise RuntimeError('loop attachment remains; retry capacity synchronization after detach')
        apply_capacity_update(state['source'], state['capacity_update'])
        print('Sony plaintext capacity accounting synchronized and verified.', file=sys.stderr)
    path.unlink()
    path.with_suffix('.log').unlink(missing_ok=True)
    shutdown_status_path(path, state).unlink(missing_ok=True)


def check_block_write(source):
    """Reject mounted, read-only or layered block devices before opening a writer."""
    rows = json.loads(run('lsblk', '--json', '--paths', '--output',
                          'NAME,RO,MOUNTPOINTS', '--', source))['blockdevices']
    if len(rows) != 1:
        raise RuntimeError('cannot establish exclusive block device access')
    row = rows[0]
    if row.get('ro') not in (False, 0, '0'):
        raise RuntimeError('block device is read-only')
    if any(row.get('mountpoints') or []) or row.get('children'):
        raise RuntimeError('block device is mounted or has dependent devices; release them first')


def writable_backing(state):
    """A managed writer must still point at the expected backing type."""
    s = os.stat(state['source'])
    return ((stat.S_ISREG(s.st_mode) and bool(state['loop'])) or
            (stat.S_ISBLK(s.st_mode) and not state['loop']))


def restore_journal(backing, binding):
    if backing.is_file():
        return backing.with_name(backing.name + '.psstorage-restore.json')
    # A physical disk has no ordinary host directory beside it. Keep durable
    # checkpoints outside /dev and outside the filesystem being restored.
    JOURNALS.mkdir(mode=0o700, exist_ok=True)
    s = JOURNALS.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != 0 or s.st_mode & 0o077:
        raise RuntimeError('unsafe restore journal directory: ' + str(JOURNALS))
    key = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    return JOURNALS / ('restore-' + key + '.json')


def mount(source, target, fuse_bin=None, allow_other=False, *, read_write=False, profile=None, mount_timeout=None, allocator='default', writeback_mib=None, sync_writeback=False, mapper_only=False):
    if profile not in (None, 'ps5'):
        raise ValueError('unsupported filesystem profile')
    if allocator not in ('default', 'sony'):
        raise ValueError('unsupported allocator')
    if allocator == 'sony' and (profile != 'ps5' or not read_write):
        raise ValueError('--allocator sony requires --rw --profile ps5')
    if writeback_mib is not None and (type(writeback_mib) is not int or not 0 <= writeback_mib <= 4096):
        raise ValueError('writeback epoch must be between 0 and 4096 MiB')
    if not read_write and (writeback_mib is not None or sync_writeback):
        raise ValueError('writeback options require --rw')
    if mount_timeout is None:
        mount_timeout = 180 if profile == 'ps5' else 15
    if not isinstance(mount_timeout, (int, float)) or not 0 < mount_timeout <= 3600:
        raise ValueError('mount timeout must be between 0 and 3600 seconds')
    source = os.path.realpath(source)
    target = os.path.realpath(target)
    with mount_locked(target):
        path = record_path(target)
        if path.exists() or (not mapper_only and mounted(target)):
            raise RuntimeError('mountpoint already managed or mounted; inspect status first')
        if not mapper_only:
            if not os.path.isdir(target) or os.listdir(target):
                raise ValueError('mountpoint must be an existing empty directory')
            from .privilege import fallback_driver
            fuse = shutil.which(fuse_bin) if fuse_bin else fallback_driver()
            if not fuse:
                raise RuntimeError('fuse-ufs not found; specify --fuse-bin /path/to/fuse-ufs-bin')
        dependencies = ('losetup', 'cryptsetup', 'lsblk', 'blockdev') if mapper_only else ('losetup', 'cryptsetup', 'umount')
        for command in dependencies:
            if not shutil.which(command):
                raise RuntimeError(f'missing dependency: {command}')
        source_stat = os.stat(source)
        is_image = stat.S_ISREG(source_stat.st_mode)
        is_block = stat.S_ISBLK(source_stat.st_mode)
        if not (is_image or is_block):
            raise ValueError('expected regular disk image or Linux block device')
        # Reserve the source before slow probe or FUSE startup.
        with locked():
            if read_write:
                if is_image:
                    if not source_stat.st_mode & 0o222:
                        raise ValueError('image has no write permission bits; use a disposable writable clone')
                    if run('losetup', '-j', source):
                        raise RuntimeError('image already has a loop device; release it before --rw')
                else:
                    if profile != 'ps5':
                        raise ValueError('physical --rw requires --profile ps5')
                    check_block_write(source)
            # Prevent a second managed mount while a writer exists (including hardlink aliases).
            for existing in STATE.glob('*.json'):
                try:
                    other = json.loads(existing.read_text())
                except FileNotFoundError:
                    # Another mount may have completed teardown.
                    continue
                if mapper_only or other.get('mapper_only') or read_write or other.get('read_write', False):
                    try:
                        same = os.path.samefile(source, other['source'])
                        if is_block and not same:
                            other_stat = os.stat(other['source'])
                            same = (stat.S_ISBLK(other_stat.st_mode) and
                                    source_stat.st_rdev == other_stat.st_rdev)
                    except FileNotFoundError:
                        same = False
                    if same:
                        raise RuntimeError('source already managed; unmount it before sharing a writable backing')
            state = {'source': source, 'target': target, 'name': 'psstorage-' + uuid.uuid4().hex,
                     'loop': None, 'mapped': False, 'mount_id': None, 'read_write': read_write, 'profile': profile, 'allocator': allocator, 'writeback_mib': writeback_mib, 'sync_writeback': sync_writeback}
            if mapper_only:
                state['mapper_only'] = True
            else:
                state['fuse_bin'] = fuse
            save(path, state)
        try:
            with RawReader(source) as reader:
                key = derive(reader, read_master())
                inspect(reader, key)
            device = source
            if is_image:
                loop_opts = [] if read_write else ['--read-only']
                # losetup --find is not atomic across processes.
                with locked():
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
            if mapper_only:
                state['mapper'] = mapper
                save(path, state)
                return state
            mode = 'rw' if read_write else 'ro'
            opts = mode + ',nodev,nosuid,noexec' + (',allow_other' if allow_other else '')
            # Upstream uses FSName("fusefs"), Subtype("ufs"). Its daemon mode
            # exits before mounting, so keep the foreground child and poll.
            log = path.with_suffix('.log')
            child = None
            try:
                with log.open('ab') as output:
                    child = subprocess.Popen([fuse, *(['--profile', profile] if profile else []),
                                              *(['--allocator', allocator] if allocator != 'default' else []),
                                              *(['--writeback-mib', str(writeback_mib)] if writeback_mib is not None else []),
                                              *(['--sync-writeback'] if sync_writeback else []),
                                              *(['--shutdown-status', str(shutdown_status_path(path, state))]
                                                if read_write else []),
                                              '-f', '-o', opts, mapper, target],
                                             stdin=subprocess.DEVNULL, stdout=output,
                                             stderr=output, start_new_session=True)
                state['fuse_pid'] = child.pid
                state['fuse_start'] = process_start(child.pid)
                save(path, state)
                deadline = time.monotonic() + mount_timeout
                while time.monotonic() < deadline:
                    current = mounted(target)
                    if current:
                        if current['source'] != 'fusefs' or current['type'] != 'fuse.ufs':
                            raise RuntimeError('unexpected filesystem at mountpoint')
                        state['mount_id'] = current['id']
                        state['shutdown_required'] = read_write
                        save(path, state)
                        if mode not in current['options']:
                            raise RuntimeError(f'FUSE mount did not use requested {mode} mode')
                        break
                    if child.poll() is not None:
                        raise RuntimeError(f'fuse-ufs exited ({child.returncode}): '
                                           + log.read_text(errors='replace')[-4096:])
                    time.sleep(0.1)
                else:
                    raise RuntimeError(f'timed out waiting for FUSE mount after {mount_timeout:g}s; '
                                       'last driver log:\n' + log.read_text(errors='replace')[-8192:])
            except BaseException:
                current = mounted(target)
                if current and current['source'] == 'fusefs' and current['type'] == 'fuse.ufs':
                    # Let cleanup request a normal unmount and wait for DESTROY.
                    state['mount_id'] = current['id']
                    state['shutdown_required'] = read_write
                    save(path, state)
                    raise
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
                    state['shutdown_required'] = read_write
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
    with mount_locked(target):
        path = record_path(target)
        if not path.exists():
            raise ValueError(f'no managed mount at {target}')
        state = json.loads(path.read_text())
        if state.get('mapper_only'):
            raise ValueError('use psstorage close for standalone mappings')
        cleanup(path, state)


def raw_target(source):
    # A synthetic registry key, not a mountpoint or a real directory.
    source = os.path.realpath(source)
    return str(STATE / ('.raw-' + hashlib.sha256(os.fsencode(source)).hexdigest()))


def open_mapping(source, *, read_write=False):
    source = os.path.realpath(source)
    return mount(source, raw_target(source), read_write=read_write,
                 profile='ps5', mapper_only=True)


def close_mapping(source):
    source = os.path.realpath(source)
    target = raw_target(source)
    with mount_locked(target):
        path = record_path(target)
        if not path.exists():
            raise ValueError(f'no managed standalone mapping for {source}')
        state = json.loads(path.read_text())
        if not state.get('mapper_only') or state['source'] != source:
            raise ValueError('not the requested standalone mapping')
        cleanup(path, state)


def status():
    with locked(shared=True):
        records = []
        for path in sorted(STATE.glob('*.json')):
            try:
                state = json.loads(path.read_text())
            except FileNotFoundError:
                continue
            current = None if state.get('mapper_only') else mounted(state['target'])
            state['mounted'] = bool(current and current['id'] == state['mount_id'])
            state['mapper_present'] = os.path.exists('/dev/mapper/' + state['name'])
            records.append(state)
        return records
