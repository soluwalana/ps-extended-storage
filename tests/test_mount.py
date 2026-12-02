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

    def test_cli_flags(self):
        from psstorage.cli import management
        for flag in ([], ['--rw'], ['--read-write']):
            with self.subTest(flag=flag), patch.object(mount, 'mount', return_value={}) as m:
                management(['mount', '/image', '/target', *flag])
                m.assert_called_once_with('/image', '/target', None, False, read_write=bool(flag))


class StandaloneMappingTests(unittest.TestCase):
    def test_lifecycle_and_busy_close(self):
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            with patch.object(mount, 'STATE', state_dir), \
                 patch.object(mount, 'locked', side_effect=lambda: nullcontext()), \
                 patch.object(mount, 'prepare_source', return_value=(True, b'key')), \
                 patch.object(mount, 'map_source') as mapping, \
                 patch.object(mount, 'mounted') as mounted, \
                 patch.object(mount.os.path, 'lexists', return_value=False), \
                 patch.object(mount.subprocess, 'Popen') as popen:
                def create(path, state, is_image, key):
                    state.update(loop='/dev/loop7', mapped=True)
                    mount.save(path, state)
                    return state['mapper']
                mapping.side_effect = create
                result = mount.open_mapping('/image', 'ps5-bench-1', read_write=True)
                self.assertEqual(result['mapper'], '/dev/mapper/ps5-bench-1')
                self.assertIsNone(result['target'])
                path = mount.mapper_record('ps5-bench-1')
                self.assertTrue(path.exists())
                self.assertTrue(mount.prepare_source.call_args.args[1])
                self.assertNotIn('key', path.read_text())
                with self.assertRaisesRegex(RuntimeError, 'already in use'):
                    mount.open_mapping('/image', 'ps5-bench-1')
                with patch.object(mount.os.path, 'exists', return_value=True), \
                     patch.object(mount, 'run', side_effect=RuntimeError('busy')) as run:
                    with self.assertRaisesRegex(RuntimeError, 'busy'):
                        mount.close_mapping('ps5-bench-1')
                    run.assert_called_once_with('cryptsetup', 'close', 'ps5-bench-1')
                self.assertTrue(path.exists())
                with patch.object(mount.os.path, 'exists', return_value=True), \
                     patch.object(mount, 'run') as run, \
                     patch.object(mount, 'loop_info', return_value={'back-file':'/image'}):
                    mount.close_mapping('ps5-bench-1')
                    self.assertEqual(run.call_args_list, [
                        call('cryptsetup', 'close', 'ps5-bench-1'),
                        call('losetup', '--detach', '/dev/loop7')])
                self.assertFalse(path.exists())
                mounted.assert_not_called()
                popen.assert_not_called()

    def test_invalid_name(self):
        for name in ('', '../foreign', '/dev/mapper/x', '-option', 'a b'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                mount.mapper_record(name)

    def test_open_rollback(self):
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            with patch.object(mount, 'STATE', state_dir), \
                 patch.object(mount, 'locked', side_effect=lambda: nullcontext()), \
                 patch.object(mount, 'prepare_source', return_value=(True, b'key')), \
                 patch.object(mount.os.path, 'lexists', return_value=False), \
                 patch.object(mount, 'map_source') as mapping, \
                 patch.object(mount, 'run') as run, \
                 patch.object(mount, 'loop_info', return_value={'back-file':'/image'}):
                def fail(path, state, is_image, key):
                    state['loop'] = '/dev/loop7'
                    mount.save(path, state)
                    raise RuntimeError('simulated mapping failure')
                mapping.side_effect = fail
                with self.assertRaisesRegex(RuntimeError, 'simulated mapping failure'):
                    mount.open_mapping('/image', 'ps5-bench-1')
                run.assert_called_once_with('losetup', '--detach', '/dev/loop7')
                self.assertFalse(list(state_dir.glob('*.json')))

    def test_cli(self):
        from psstorage.cli import management
        with patch.object(mount, 'open_mapping', return_value={}) as opened:
            management(['open', '/image', '--name', 'ps5-bench-1', '--rw'])
            opened.assert_called_once_with('/image', 'ps5-bench-1', read_write=True)
        with patch.object(mount, 'close_mapping') as closed:
            management(['close', 'ps5-bench-1'])
            closed.assert_called_once_with('ps5-bench-1')
