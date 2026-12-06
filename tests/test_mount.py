import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, call
from psstorage import mount

class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.json'
        self.state = {'source':'/image', 'target':'/target', 'loop':'/dev/loop7',
                      'mapped':True, 'name':'psstorage-test', 'mount_id':'99'}
        mount.save(self.path, self.state)

    def test_reverse_order(self):
        with patch.object(mount, 'mounted', side_effect=[{'id':'99'},None]), \
             patch.object(mount, 'run') as run, \
             patch.object(mount.os.path, 'exists', return_value=True), \
             patch.object(mount, 'loop_info', return_value={'back-file':'/image'}):
            mount.cleanup(self.path, self.state)
        self.assertEqual(run.call_args_list, [call('umount','--','/target'),
            call('cryptsetup','close','psstorage-test'), call('losetup','--detach','/dev/loop7')])
        self.assertFalse(self.path.exists())

    def test_foreign_mount(self):
        with patch.object(mount, 'mounted', return_value={'id':'100'}), \
             patch.object(mount, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'unrecognized mount'):
                mount.cleanup(self.path, self.state)
            run.assert_not_called()
        self.assertTrue(self.path.exists())

    def test_busy_mount(self):
        with patch.object(mount, 'mounted', return_value={'id':'99'}), \
             patch.object(mount, 'run', side_effect=RuntimeError('busy')) as run:
            with self.assertRaisesRegex(RuntimeError, 'busy'):
                mount.cleanup(self.path, self.state)
            run.assert_called_once_with('umount','--','/target')
        self.assertTrue(self.path.exists())

    def test_loop_changed(self):
        with patch.object(mount, 'mounted', return_value=None), \
             patch.object(mount, 'run') as run, \
             patch.object(mount.os.path, 'exists', return_value=False), \
             patch.object(mount, 'loop_info', return_value={'back-file':'/other'}):
            with self.assertRaisesRegex(RuntimeError, 'backing path changed'):
                mount.cleanup(self.path, self.state)
            run.assert_not_called()
        self.assertTrue(self.path.exists())

class LifecycleTests(unittest.TestCase):
    def test_mount_and_rollback(self):
        from contextlib import nullcontext, ExitStack
        from unittest.mock import MagicMock
        from psstorage.ufs import MAGIC
        for rw, fail in ((False, False), (False, True), (True, False), (True, True)):
            with self.subTest(rw=rw, fail=fail), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                source = base / 'image'
                source.touch()
                target = base / 'target'
                target.mkdir()
                state_dir = base / 'state'
                state_dir.mkdir()
                reader = MagicMock()
                reader.__enter__.return_value.read_at.return_value = MAGIC.to_bytes(4, 'little')
                child = MagicMock()
                child.poll.return_value = None
                commands = []
                def run(*args, data=None):
                    commands.append((args, data))
                    if args[0] == 'losetup' and '--find' in args:
                        return '/dev/loop7'
                    if args[:2] == ('cryptsetup', 'open') and fail:
                        raise RuntimeError('simulated mapping failure')
                    return ''
                info = {'id':'99','source':'fusefs','type':'fuse.ufs','options':['rw' if rw else 'ro']}
                with ExitStack() as stack:
                    for name, kw in {
                        'STATE': {'new':state_dir},
                        'locked': {'side_effect':lambda:nullcontext()},
                        'mount_locked': {'side_effect':lambda *a, **kw:nullcontext()},
                        'RawReader': {'return_value':reader},
                        'read_master': {'return_value':b'master'},
                        'derive': {'return_value':b'key'},
                        'inspect': {'return_value':{}},
                        'mounted': {'side_effect':[None,None] if fail else [None,info]},
                        'run': {'side_effect':run},
                        'loop_info': {'return_value':{'back-file':str(source)}},
                    }.items():
                        stack.enter_context(patch.object(mount, name, **kw))
                    stack.enter_context(patch.object(mount.shutil, 'which', side_effect=lambda x:x))
                    popen = stack.enter_context(patch.object(mount.subprocess, 'Popen', return_value=child))
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, 'simulated mapping failure'):
                            mount.mount(str(source), str(target), '/fuse', read_write=rw)
                        self.assertEqual(commands[-1][0], ('losetup','--detach','/dev/loop7'))
                        self.assertFalse(list(state_dir.glob('*.json')))
                        popen.assert_not_called()
                    else:
                        state = mount.mount(str(source), str(target), '/fuse', read_write=rw)
                        self.assertEqual(state['mount_id'], '99')
                        self.assertEqual(len(list(state_dir.glob('*.json'))), 1)
                        self.assertEqual(state['read_write'], rw)
                        loop_cmd = next(args for args, _ in commands if '--find' in args)
                        crypt_cmd, key = next((args, data) for args, data in commands if args[:2] == ('cryptsetup', 'open'))
                        self.assertEqual('--read-only' in loop_cmd, not rw)
                        self.assertEqual('--readonly' in crypt_cmd, not rw)
                        self.assertEqual(key, b'key')
                        self.assertIn(('rw' if rw else 'ro') + ',nodev,nosuid,noexec', popen.call_args.args[0])


class WriteGuardTests(unittest.TestCase):
    def test_reject_unsafe_sources(self):
        from contextlib import nullcontext
        for kind, message in [('directory', 'regular disk image'),
                              ('protected', 'no write permission'),
                              ('attached', 'already has a loop device')]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                source, target, state = (base / n for n in ('source', 'target', 'state'))
                target.mkdir()
                state.mkdir()
                if kind == 'directory':
                    source.mkdir()
                else:
                    source.touch()
                    source.chmod(0o444 if kind == 'protected' else 0o644)
                with patch.object(mount, 'STATE', state), \
                     patch.object(mount, 'locked', side_effect=lambda: nullcontext()), \
                     patch.object(mount, 'mount_locked', side_effect=lambda *a, **kw: nullcontext()), \
                     patch.object(mount, 'mounted', return_value=None), \
                     patch.object(mount.shutil, 'which', side_effect=lambda x: x), \
                     patch.object(mount, 'RawReader') as reader, \
                     patch.object(mount, 'run', return_value='/dev/loop7: image') as run:
                    with self.assertRaisesRegex((ValueError, RuntimeError), message):
                        mount.mount(source, target, '/fuse', read_write=True)
                    reader.assert_not_called()
                    if kind == 'attached':
                        run.assert_called_once_with('losetup', '-j', str(source))
                    else:
                        run.assert_not_called()
                self.assertFalse(list(state.glob('*.json')))

    def test_physical_write_guard(self):
        import json
        cases = [
            ({'name':'/dev/sdc','ro':False,'mountpoints':[None]}, None),
            ({'name':'/dev/sdc','ro':True,'mountpoints':[None]}, 'read-only'),
            ({'name':'/dev/sdc','ro':False,'mountpoints':['/mnt/other']}, 'mounted'),
            ({'name':'/dev/sdc','ro':False,'mountpoints':[None],
              'children':[{'name':'/dev/dm-0'}]}, 'dependent devices'),
        ]
        for row, error in cases:
            with self.subTest(row=row), patch.object(mount, 'run',
                    return_value=json.dumps({'blockdevices':[row]})):
                if error:
                    with self.assertRaisesRegex(RuntimeError, error):
                        mount.check_block_write('/dev/sdc')
                else:
                    mount.check_block_write('/dev/sdc')

    def test_physical_writable_backing(self):
        import stat
        from types import SimpleNamespace
        with patch.object(mount.os, 'stat',
                          return_value=SimpleNamespace(st_mode=stat.S_IFBLK)):
            self.assertTrue(mount.writable_backing({'source':'/dev/sdc','loop':None}))
            self.assertFalse(mount.writable_backing({'source':'/dev/sdc','loop':'/dev/loop7'}))

    def test_cli_flags(self):
        from psstorage.cli import management
        for flag in ([], ['--rw'], ['--read-write']):
            with self.subTest(flag=flag), patch.object(mount, 'mount', return_value={}) as m:
                management(['mount', '/image', '/target', *flag])
                m.assert_called_once_with('/image', '/target', None, False, read_write=bool(flag))

    def test_profile_timeout_cli(self):
        from psstorage.cli import management
        with patch.object(mount, 'mount', return_value={}) as m:
            management(['mount', '/image', '/target', '--profile', 'ps5', '--mount-timeout', '300'])
            m.assert_called_once_with('/image', '/target', None, False, read_write=False,
                                      profile='ps5', mount_timeout=300.0)

    def test_sony_allocator_cli(self):
        from psstorage.cli import management
        with patch.object(mount, 'mount', return_value={}) as m:
            management(['mount', '/image', '/target', '--rw', '--profile', 'ps5',
                        '--allocator', 'sony'])
            m.assert_called_once_with('/image', '/target', None, False, read_write=True,
                                      profile='ps5', allocator='sony')
        for kwargs in ({}, {'profile': 'ps5'}, {'read_write': True}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, 'requires'):
                mount.mount('/image', '/target', allocator='sony', **kwargs)


class ConcurrencyTests(unittest.TestCase):
    def test_shared_read_leases_exclude_writer(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '.lock'
            with mount.file_lock(path, shared=True):
                with mount.file_lock(path, shared=True):
                    with path.open('a') as contender:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mount.file_lock(path):
                with path.open('a') as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with path.open('a') as contender:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_backup_output_lock_canonical_and_distinct(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / 'state'
            state.mkdir()
            output = base / 'archive'
            output.mkdir()
            alias = base / 'alias'
            alias.symlink_to(output, target_is_directory=True)
            with patch.object(mount, 'STATE', state), \
                 patch.object(mount, 'check_state_dir'):
                with mount.backup_locked(output):
                    first, = state.glob('.backup-*.lock')
                    with first.open('a') as contender:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with mount.backup_locked(base / 'other'):
                        self.assertEqual(len(list(state.glob('.backup-*.lock'))), 2)
                with mount.backup_locked(alias):
                    self.assertEqual(len(list(state.glob('.backup-*.lock'))), 2)


    def test_mount_leases_independent_and_canonical(self):
        import fcntl
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state = base / 'state'
            state.mkdir()
            first = base / 'first'
            first.mkdir()
            alias = base / 'alias'
            alias.symlink_to(first, target_is_directory=True)
            second = base / 'second'
            second.mkdir()
            with patch.object(mount, 'STATE', state), patch.object(mount, 'check_state_dir'):
                with mount.mount_locked(first, shared=True):
                    with mount.mount_locked(alias, shared=True):
                        with mount.record_path(str(first)).with_suffix('.lease').open('a') as f:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with mount.mount_locked(second), mount.locked():
                        self.assertEqual(len(list(state.glob('*.lease'))), 2)
                with mount.mount_locked(first):
                    with mount.record_path(str(first)).with_suffix('.lease').open('a') as f:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
