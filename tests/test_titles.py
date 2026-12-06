import os
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from psstorage.bgft import PDB, REF_FIELD, TASK_REF
from psstorage.titles import discover, backup, verify, restore, verify_package_json

MAG='CUSA02421'
PS5='PPSA01325'
CONTENT='UP4139-CUSA02421_00-MAMA02GP40000003'
TASK='user/bgft/task/10000001'
PLAY='user/playgo/app/'+CONTENT+'/00/d1.pdb'


class TitleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base=Path(self.tmp.name)
        self.src=base/'src'
        self.src.mkdir()
        self.out=base/'archives'
        self.dst=base/'dst'
        self.dst.mkdir()
        self.put('user/app/'+MAG+'/app.pkg',b'opaque-payload')
        self.put('user/patch/'+MAG+'/patch.pkg',b'patch')
        self.put('user/addcont/'+MAG+'/DLC/addcont.pkg',b'dlc')
        self.put('system_data/priv/appmeta/'+MAG+'/disc_info.dat',b'disc')
        self.put('ps5/user/app/'+PS5+'/app.pkg',b'ps5')
        self.put('ps5/system_data/priv/appmeta/'+PS5+'/disc_info.dat',b'disc5')
        self.put(PLAY,PDB(1,((REF_FIELD,TASK_REF+b'10000001'),(1,b'opaque'))).encode())
        self.put('user/playgo/app/'+CONTENT+'/00/f0.pdb',b'')
        raw=PDB(0,((0x7c,MAG.encode()),(0x74,CONTENT.encode()),(0x69,b'Magicka'))).encode()
        self.put(TASK+'/d0.pdb',raw)
        self.put(TASK+'/d1.pdb',raw)

    def put(self,rel,raw):
        p=self.src/rel
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes(raw)

    def test_native_identity_preflight(self):
        import base64
        import struct
        from psstorage.bgft import Volume
        from psstorage.titles import identity_preflight, INODE_FREE, NATIVE_IDENTITY
        root = struct.pack('<8I', 1, 2, 26624, 425984, 8192, 16, 2, 1)
        raw = root[:24] + struct.pack('<II', 123, 456)
        entry = {'path': 'test', 'native_identity': base64.b64encode(raw).decode()}
        with patch('psstorage.titles.os.getxattr', side_effect=lambda p, name, **kw:
                   root if name == NATIVE_IDENTITY else b'\x01') as get:
            identity_preflight(Volume(self.dst), {'test': entry}, {})
            get.assert_any_call(self.dst, INODE_FREE + '123', follow_symlinks=False)
        with patch('psstorage.titles.os.getxattr', side_effect=lambda p, name, **kw:
                   root if name == NATIVE_IDENTITY else b'\x00'):
            with self.assertRaisesRegex(ValueError, 'already allocated'):
                identity_preflight(Volume(self.dst), {'test': entry}, {})
        with patch('psstorage.titles.os.getxattr', return_value=root):
            with self.assertRaisesRegex(ValueError, 'lacks native identity'):
                identity_preflight(Volume(self.dst), {'test': {'path': 'test'}}, {})

    def test_package_identity_scope_includes_hardlink_aliases_only(self):
        from psstorage.titles import package_identity_paths
        entries = [
            {'type': 'file', 'path': 'app.pkg'},
            {'type': 'file', 'path': 'patch.pkg'},
            {'type': 'file', 'path': 'alias.bin', 'hardlink_to': 'app.pkg'},
            {'type': 'file', 'path': 'app.pfs'},
            {'type': 'file', 'path': 'd0.pdb'},
            {'type': 'file', 'path': 'app.json'},
        ]
        files = {e['path']: (None, e, None) for e in entries}
        self.assertEqual(package_identity_paths(files),
                         {'app.pkg', 'patch.pkg', 'alias.bin', 'app.pfs'})

    def test_cross_volume_identity_rebind_retains_geometry_and_inode(self):
        import base64
        import struct
        from psstorage.bgft import Volume
        from psstorage.titles import (identity_preflight, rebind_identity, exact_creation,
                                     INODE_FREE, NATIVE_IDENTITY, CREATE_IDENTITY)
        root = struct.pack('<8I', 1, 2, 26624, 425984, 8192, 16, 2, 1)
        original = struct.pack('<8I', 99, 98, 26624, 425984, 8192, 16, 123, 456)
        entry = {'path': 'test', 'native_identity': base64.b64encode(original).decode()}
        rebound = rebind_identity(entry, root)
        expected = root[:8] + original[8:]
        self.assertEqual(base64.b64decode(rebound['native_identity']), expected)
        self.assertEqual(base64.b64decode(entry['native_identity']), original)
        different_geometry = struct.pack('<8I', 1, 2, 13312, 425984, 8192, 16, 2, 1)
        with self.assertRaisesRegex(ValueError, 'geometry differs'):
            rebind_identity(entry, different_geometry)
        with patch('psstorage.titles.os.getxattr', side_effect=lambda p, name, **kw:
                   root if name == NATIVE_IDENTITY else b'\x01') as get:
            with self.assertRaisesRegex(ValueError, 'identity or geometry differs'):
                identity_preflight(Volume(self.dst), {'test': entry}, {})
            identity_preflight(Volume(self.dst), {'test': rebound}, {})
            get.assert_any_call(self.dst, INODE_FREE + '123', follow_symlinks=False)
        with patch('psstorage.titles.os.getxattr', side_effect=lambda p, name, **kw:
                   root if name == NATIVE_IDENTITY else b'\x00'):
            with self.assertRaisesRegex(ValueError, 'already allocated'):
                identity_preflight(Volume(self.dst), {'test': rebound}, {})
        with patch('psstorage.titles.os.getxattr', return_value=expected), \
                patch('psstorage.titles.os.setxattr') as setxattr:
            with exact_creation(self.dst / 'test', rebound, True):
                setxattr.assert_called_once_with(self.dst, CREATE_IDENTITY,
                                                 expected + b'test', follow_symlinks=False)
            setxattr.assert_called_with(self.dst, CREATE_IDENTITY, b'', follow_symlinks=False)

    def test_ps4_support_entries_are_directory_only(self):
        from psstorage.bgft import Volume
        from psstorage.titles import support_entries, PS4_SUPPORT_DIRS
        self.put('system_data/temp/move/playgo/unrelated', b'not part of archive')
        rows = support_entries(Volume(self.src))
        self.assertEqual({e['path'] for e in rows},
                         set(PS4_SUPPORT_DIRS) | {'system_data'})
        self.assertTrue(all(e['type'] == 'directory' and e['role'] == 'parent'
                            for e in rows))
        self.assertNotIn('ps5/user', {e['path'] for e in rows})
        self.assertNotIn('system_data/temp/move/playgo/unrelated',
                         {e['path'] for e in rows})

    def test_discovery(self):
        rows=discover(self.src)['titles']
        self.assertEqual([r['title_id'] for r in rows],[MAG,PS5])
        self.assertTrue(rows[0]['dlc'])
        self.assertTrue(rows[0]['patch'])
        self.assertIn('system_data/priv/appmeta/'+MAG,rows[0]['roots'])
        self.assertEqual(rows[0]['transfer_tasks'],[TASK])

    def test_native_ps4_full_task_discovery_and_archive(self):
        from psstorage import titles
        from psstorage.bgft import require as original_require
        task = 'user/bgft/task/1000000a'
        dlc = 'UP4139-CUSA02421_01-MAMA02GP40000004'
        raw = PDB(0, ((0x7c,MAG.encode()), (0x74,dlc.encode()),
                      (0x69,b'DLC name'), (0x191,b'12345678')), ((3,4),)).encode()
        for name in ('d0.pdb','d1.pdb'):
            self.put(task+'/'+name,raw)
        self.put(task+'/f0.pdb',b'')
        self.put(task+'/delta.pkg',b'opaque delta')
        self.put(task+'/app.json',b'{"task":"opaque"}')
        self.put(task+'/pfs.pbm',b'new')
        self.put(task+'/pfs.pbm.backup',b'old')
        orphan = 'user/bgft/task/1000000b'
        orphan_raw = PDB(0, ((0x7c,b'CUSA00001'),
                            (0x74,b'UP0001-CUSA00001_00-ORPHAN0000000000'))).encode()
        for name in ('d0.pdb','d1.pdb'):
            self.put(orphan+'/'+name,orphan_raw)
        inventory = discover(self.src)
        row = inventory['titles'][0]
        self.assertEqual(row['display_name'],'Magicka')
        self.assertEqual(row['transfer_tasks'],[TASK,task])
        self.assertEqual(inventory['unresolved_tasks'],[])
        self.assertEqual([o['path'] for o in inventory['orphan_tasks']],[orphan])
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src,self.out,[MAG])
            verify(self.out,[MAG])
            restore(self.out,self.dst,[MAG],sync=lambda:None)
        for p in (self.src/task).iterdir():
            self.assertEqual((self.dst/task/p.name).read_bytes(),p.read_bytes())
        self.assertFalse((self.dst/orphan).exists())

    def test_ps5_native_title_fields(self):
        content = b'IP9100-PPSA01325_00-PREINMASTER00000'
        parent = 'ps5/user/app/'+PS5
        for file, name in (('d0.pdb', b'Old title'), ('d1.pdb', b"ASTRO's PLAYROOM")):
            self.put(parent+'/'+file,
                     PDB(1, ((0xf4241, content), (0xf424d, name))).encode())
        self.put('ps5/user/addcont/'+PS5+'/DLC/d1.pdb',
                 PDB(1, ((0xf4241, content), (0xf424d, b'DLC name'))).encode())
        row = next(r for r in discover(self.src)['titles'] if r['title_id']==PS5)
        self.assertEqual(row['display_name'], "ASTRO's PLAYROOM")
        self.assertEqual(row['content_ids'], [content.decode()])
        self.assertEqual(row['warnings'], [])

    def test_ps5_title_fallback_and_identity(self):
        parent = 'ps5/user/app/'+PS5
        self.put(parent+'/d0.pdb', PDB(1, (
            (0xf4241, b'IP9100-PPSA01325_00-PREINMASTER00000'),
            (0xf424d, b'Fallback name'))).encode())
        self.put(parent+'/d1.pdb', PDB(1, (
            (0xf4241, b'UP9000-PPSA13196_00-STELLARBLADE0000'),
            (0xf424d, b'Wrong title'))).encode())
        row = next(r for r in discover(self.src)['titles'] if r['title_id']==PS5)
        self.assertEqual(row['display_name'], 'Fallback name')
        self.assertEqual(len(row['content_ids']), 1)
        self.assertTrue(row['warnings'])

    def test_native_package_inventory(self):
        ps4='user/app/'+MAG
        data={'numberOfSplitFiles':2,'originalFileSize':20,
              'pieces':[{'fileOffset':0,'fileSize':10,'url':'https://example.invalid/a'},
                        {'fileOffset':10,'fileSize':10,'url':'https://example.invalid/b'}]}
        verify_package_json(ps4+'/app.json',data,{ps4+'/app.pkg':{'type':'file','size':20}})
        with self.assertRaises(ValueError):
            verify_package_json(ps4+'/app.json',data,{})
        ps5='ps5/user/app/'+PS5
        data['pieces'][0]['url']='app_01.pkg'
        data['pieces'][1]['url']='app_02.pkg'
        rows={ps5+'/'+p:{'type':'file','size':10} for p in ('app_01.pkg','app_02.pkg')}
        verify_package_json(ps5+'/app.json',data,rows)
        del rows[ps5+'/app_02.pkg']
        with self.assertRaises(ValueError):
            verify_package_json(ps5+'/app.json',data,rows)

    def test_sparse_ps5_package_ranges(self):
        parent='ps5/user/app/'+PS5
        ranges=[(69330403328,123338752),(0,65536),(65536,40052850688),
                (69275615232,54788096),(40052916224,1179582464),
                (41232498688,1174208512),(51510378496,65536),
                (52675411968,65536),(52675674112,65536),(52675805184,65536),
                (52675870720,65536),(52675936256,65536),
                (52676001792,15003353088),(67679354880,1596260352)]
        pieces=[{'fileOffset':o,'fileSize':n,'url':f'app_{i:02}.pkg'}
                for i,(o,n) in enumerate(ranges)]
        data={'numberOfSplitFiles':14,'originalFileSize':69453742080,'pieces':pieces}
        rows={parent+'/'+p['url']:{'type':'file','size':p['fileSize']} for p in pieces}
        verify_package_json(parent+'/app.json',data,rows)
        pieces[2]['fileOffset']=0
        with self.assertRaisesRegex(ValueError,'overlap'):
            verify_package_json(parent+'/app.json',data,rows)
        pieces[2]['fileOffset']=65536
        pieces[0]['fileOffset']+=1
        with self.assertRaisesRegex(ValueError,'exceeds'):
            verify_package_json(parent+'/app.json',data,rows)
        pieces[0]['fileOffset']-=1
        del rows[parent+'/'+pieces[0]['url']]
        with self.assertRaisesRegex(ValueError,'missing'):
            verify_package_json(parent+'/app.json',data,rows)

    def test_library_index_collision_and_legacy_resume_migration(self):
        from psstorage import titles
        parent = 'ps5/user/app/'+PS5
        self.put(parent+'/d1.pdb', PDB(1, (
            (0xf4241, b'IP9100-PPSA01325_00-PREINMASTER00000'),
            (0xf424d, b'Magicka'))).encode())
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg=='backup must be on separate host storage' else original_require(ok,msg)):
            backup(self.src,self.out)
            index = self.out/'library.json'
            expected = {'schema_version': 2, 'titles': {'Magicka': [MAG, PS5]}}
            self.assertEqual(json.loads(index.read_text()), expected)
            index.write_text(json.dumps({'schema_version':1,'titles':[MAG,PS5]}))
            original = (self.out/MAG/'manifest.json').read_bytes()
            with patch.object(titles,'copy_file',side_effect=AssertionError('unexpected copy')), \
                 patch.object(titles,'hash_file',side_effect=AssertionError('unexpected payload hash')):
                result = backup(self.src,self.out,resume=True)
            self.assertEqual(result['status'],'index-updated')
            self.assertEqual(result['verification'],'not-repeated')
            self.assertEqual(json.loads(index.read_text()),expected)
            self.assertEqual((self.out/MAG/'manifest.json').read_bytes(),original)

    def test_library_index_unknown_name_and_partial_excluded(self):
        from psstorage import titles
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg=='backup must be on separate host storage' else original_require(ok,msg)):
            backup(self.src,self.out)
        (self.out/'CUSA99999.partial').mkdir()
        index = titles.update_library(self.out)
        self.assertEqual(index['titles'], {'Magicka': [MAG], PS5: [PS5]})

    def test_resume_complete_stage_and_archive(self):
        from psstorage import titles
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg=='backup must be on separate host storage' else original_require(ok,msg)):
            backup(self.src,self.out)
            (self.out/PS5).rename(self.out/(PS5+'.partial'))
            with patch.object(titles,'copy_file',side_effect=AssertionError('unexpected copy')):
                result=backup(self.src,self.out,resume=True)
            self.assertEqual([r['status'] for r in result['titles']],
                             ['reused-verified','reused-verified'])
            self.assertFalse((self.out/(PS5+'.partial')).exists())
            self.assertEqual(verify(self.out)['status'],'verified')
            (self.out/PS5/'filesystem/ps5/user/app'/PS5/'app.pkg').write_bytes(b'bad')
            with self.assertRaises(ValueError):
                backup(self.src,self.out,resume=True)

    def test_preflight_rejects_missing_piece_before_copy(self):
        import json
        parent='ps5/user/app/'+PS5
        self.put(parent+'/app.json',json.dumps({
            'numberOfSplitFiles':1,'originalFileSize':3,
            'pieces':[{'fileOffset':0,'fileSize':3,'url':'missing.pkg'}]}).encode())
        with self.assertRaisesRegex(ValueError,'missing'):
            backup(self.src,self.out,dry_run=True)
        self.assertFalse(self.out.exists())

    def test_progress_copy_and_hash(self):
        from io import StringIO
        from psstorage.progress import Progress
        from psstorage.titles import copy_file, hash_file
        stream = StringIO()
        progress = Progress(stream=stream, verbose=True, interval=0)
        source = self.src/'user/app'/MAG/'app.pkg'
        dest = self.dst/'test.pkg'
        size = source.stat().st_size
        progress.phase('test copy', 2*size)
        digest = copy_file(source, dest, progress=progress, label='app.pkg')
        self.assertEqual(progress.phase_done, 2*size)
        progress.finish_phase()
        progress.phase('test verification', size)
        self.assertEqual(hash_file(dest, progress=progress), digest)
        self.assertEqual(progress.phase_done, size)
        log = stream.getvalue()
        for word in ('copy app.pkg', 'readback app.pkg', 'MiB/s', 'phase ETA', '100.0%', 'test copy complete'):
            self.assertIn(word, log)

    def test_backup_hashes_each_staged_file_once(self):
        from collections import Counter
        from psstorage import titles
        from io import StringIO
        from psstorage.progress import Progress
        stream = StringIO()
        progress = Progress(stream=stream)
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg=='backup must be on separate host storage' else original_require(ok,msg)), \
             patch.object(titles,'hash_file',wraps=titles.hash_file) as hashed:
            report=backup(self.src,self.out,[MAG],progress=progress)
        self.assertEqual(report['status'],'complete')
        calls=Counter(str(c.args[0]) for c in hashed.call_args_list)
        self.assertEqual(len(calls),report['titles'][0]['files'])
        self.assertTrue(all(n==1 for n in calls.values()))
        self.assertIn('CUSA02421 copy complete',stream.getvalue())
        self.assertIn('CUSA02421 archive verification complete',stream.getvalue())
        self.assertNotIn('copy + readback',stream.getvalue())

    def test_backup_final_verification_rejects_corrupt_staged_copy(self):
        from psstorage import titles
        original_copy=titles.copy_file
        def corrupt_after_copy(source,dest,*args,**kwargs):
            digest=original_copy(source,dest,*args,**kwargs)
            self.assertFalse(kwargs['readback'])
            if dest.name=='app.pkg':
                raw=dest.read_bytes()
                dest.write_bytes(bytes([raw[0]^1])+raw[1:])
            return digest
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg=='backup must be on separate host storage' else original_require(ok,msg)), \
             patch.object(titles,'copy_file',side_effect=corrupt_after_copy):
            with self.assertRaisesRegex(ValueError,'archive integrity failure'):
                backup(self.src,self.out,[MAG])
        self.assertFalse((self.out/MAG).exists())
        self.assertTrue((self.out/(MAG+'.partial')).exists())

    def test_dry_run(self):
        self.assertEqual(backup(self.src,self.out,[MAG],dry_run=True)['status'],'dry-run')
        self.assertFalse(self.out.exists())

    def test_empty_directory_not_title(self):
        (self.src/'user/app/CUSA99999').mkdir()
        self.assertEqual(len(discover(self.src)['titles']),2)

    def test_symlink_rejected(self):
        (self.src/'user/app'/MAG/'link').symlink_to('/etc/passwd')
        with self.assertRaises(ValueError):
            discover(self.src)

    def test_backup_verify_restore(self):
        # In unit tests all roots share one temporary host filesystem.
        # Emulate distinct mounts without bypassing the path/type checks.
        from psstorage import titles
        real_stat=Path.stat
        src,dst=self.src,self.dst
        def stat_with_device(path,*a,**kw):
            s=real_stat(path,*a,**kw)
            # Volume checks compare directory and file lstat st_dev, so use
            # a separate unit-test hook only at the host separation check.
            return s
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                'archive must be on separate host storage') else
                original_require(ok,msg)):
            self.assertEqual(backup(self.src,self.out)['status'],'complete')
            self.assertEqual(verify(self.out)['status'],'verified')
            result=restore(self.out,self.dst,sync=lambda:None)
        self.assertEqual(result['status'],'restored')
        self.assertEqual((self.dst/'user/app'/MAG/'app.pkg').read_bytes(),b'opaque-payload')
        self.assertEqual((self.dst/'ps5/user/app'/PS5/'app.pkg').read_bytes(),b'ps5')
        self.assertTrue((self.dst/TASK).exists())
        self.assertTrue((self.out/MAG/'filesystem'/TASK/'d0.pdb').exists())
        self.assertEqual((self.dst/PLAY).read_bytes(),(self.src/PLAY).read_bytes())
        self.assertEqual(result['detached_playgo_references'],[])

    def test_preserve_bgft_restores_original_task_and_playgo(self):
        from psstorage import titles
        with patch.object(titles, 'require', side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                 'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src, self.out, [MAG])
            report = restore(self.out, self.dst, [MAG], sync=lambda: None)
        self.assertTrue(report['preserve_bgft'])
        self.assertEqual(report['detached_playgo_references'], [])
        for rel in (PLAY, TASK+'/d0.pdb', TASK+'/d1.pdb'):
            self.assertEqual((self.dst/rel).read_bytes(), (self.src/rel).read_bytes())

    def test_sanitize_bgft_preserves_unreferenced_magicka_task(self):
        from psstorage import titles
        self.put(PLAY, PDB(1, ((REF_FIELD, TASK_REF+b'10000009'), (1,b'opaque'))).encode())
        with patch.object(titles, 'require', side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                 'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src, self.out, [MAG])
            report = restore(self.out, self.dst, [MAG], sync=lambda: None, sanitize_bgft=True)
        self.assertEqual(report['omitted_transfer_evidence'], [])
        for rel in (PLAY, TASK+'/d0.pdb', TASK+'/d1.pdb'):
            self.assertEqual((self.dst/rel).read_bytes(), (self.src/rel).read_bytes())

    def test_sanitize_bgft_excludes_only_referenced_magicka_pair(self):
        from psstorage import titles
        referenced = 'user/bgft/task/10000009'
        other_title = 'CUSA00473'
        other_content = 'UP9000-CUSA00473_00-ABCDEFGHIJKLMNOP'
        other_task = 'user/bgft/task/10000003'
        other_play = 'user/playgo/app/'+other_content+'/00/d0.pdb'
        for name in ('d0.pdb', 'd1.pdb'):
            self.put(referenced+'/'+name, (self.src/TASK/name).read_bytes())
            self.put(other_task+'/'+name, PDB(0, ((0x7c,other_title.encode()),
                                                 (0x74,other_content.encode()))).encode())
        self.put('user/app/'+other_title+'/app.pkg', b'other-payload')
        self.put(other_play, PDB(1, ((REF_FIELD,TASK_REF+b'10000003'),
                                    (REF_FIELD,TASK_REF+b'10000009'))).encode())
        self.put(PLAY, PDB(1, ((REF_FIELD,TASK_REF+b'10000009'),
                              (REF_FIELD,TASK_REF+b'10000003'), (1,b'opaque'))).encode())
        with patch.object(titles, 'require', side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                 'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src, self.out, [MAG, other_title])
            report = restore(self.out, self.dst, [MAG, other_title], sync=lambda: None,
                             sanitize_bgft=True)
        self.assertFalse((self.dst/referenced).exists())
        self.assertEqual(set(report['omitted_transfer_evidence']),
                         {referenced, referenced+'/d0.pdb', referenced+'/d1.pdb'})
        self.assertEqual(report['detached_playgo_references'], [])
        for rel in (PLAY, other_play, TASK+'/d0.pdb', TASK+'/d1.pdb',
                    other_task+'/d0.pdb', other_task+'/d1.pdb'):
            self.assertEqual((self.dst/rel).read_bytes(), (self.src/rel).read_bytes())

    def test_native_revision_versioned_metadata(self):
        from psstorage.titles import (decode_native_inode, native_inode_name,
                                      apply_native_inode, NATIVE_INODE, NATIVE_INODE_V2)
        import base64
        import struct
        raw = bytes(40) + struct.pack('<Q', 6)
        encoded = base64.b64encode(raw).decode()
        self.assertEqual(decode_native_inode(encoded), raw)
        self.assertEqual(native_inode_name(raw[:40]), NATIVE_INODE)
        with patch('psstorage.titles.os.setxattr') as setter:
            apply_native_inode(self.dst, {'native_inode': encoded})
            setter.assert_called_once_with(self.dst, NATIVE_INODE_V2, raw, follow_symlinks=False)

    def test_interrupted_backup_resumes_partial_file(self):
        from psstorage import titles
        from psstorage.transfer import Journal
        original_save = Journal.save
        def interrupt(j):
            rec = j.record('user/app/'+MAG+'/app.pkg')
            if rec and rec['offset'] == 8 and not rec['complete']:
                raise KeyboardInterrupt()
            original_save(j)
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg=='backup must be on separate host storage' else original_require(ok,msg)):
            with patch.object(Journal,'save',interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    backup(self.src,self.out,[MAG],checkpoint=4)
            jp=self.out/(MAG+'.partial.json')
            self.assertEqual(json.loads(jp.read_text())['files']['user/app/'+MAG+'/app.pkg']['offset'],4)
            stage=self.out/(MAG+'.partial')/'filesystem/user/app'/MAG/'app.pkg'
            self.assertEqual(stage.read_bytes(),b'opaque-p')
            self.assertEqual(backup(self.src,self.out,[MAG],resume=True,checkpoint=4)['status'],'complete')
            self.assertEqual(verify(self.out)['status'],'verified')
            self.assertFalse(jp.exists())

    def test_interrupted_restore_resumes_partial_file(self):
        from psstorage import titles
        from psstorage.transfer import Journal
        original_save = Journal.save
        def interrupt(j):
            rec = j.record('user/app/'+MAG+'/app.pkg')
            if rec and rec['offset']==8 and not rec['complete']:
                raise KeyboardInterrupt()
            original_save(j)
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src,self.out,[MAG])
            with patch.object(Journal,'save',interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    restore(self.out,self.dst,sync=lambda:None,checkpoint=4)
            jp=self.dst.with_name(self.dst.name+'.psstorage-restore.json')
            self.assertEqual(json.loads(jp.read_text())['files']['user/app/'+MAG+'/app.pkg']['offset'],4)
            pkg=self.dst/'user/app'/MAG/'app.pkg'
            inode=pkg.stat().st_ino
            self.assertEqual(pkg.read_bytes(),b'opaque-p')
            with self.assertRaisesRegex(ValueError,'use --resume'):
                restore(self.out,self.dst,sync=lambda:None)
            result=restore(self.out,self.dst,sync=lambda:None,resume=True,checkpoint=4)
            self.assertEqual(result['status'],'restored')
            self.assertEqual(pkg.stat().st_ino,inode)
            self.assertEqual(pkg.read_bytes(),b'opaque-payload')
            self.assertFalse(jp.exists())
            self.assertTrue(result['preserve_bgft'])
            self.assertEqual(result['omitted_transfer_evidence'], [])
            self.assertEqual(result['detached_playgo_references'], [])
            for rel in (PLAY, TASK+'/d0.pdb', TASK+'/d1.pdb'):
                self.assertEqual((self.dst/rel).read_bytes(), (self.src/rel).read_bytes())

    def test_checkpoint_rejects_corrupt_prefix_and_changed_binding(self):
        from psstorage.transfer import Journal
        source=self.src/'user/app'/MAG/'app.pkg'
        dest=self.dst/'file'
        jp=self.dst.parent/'journal.json'
        binding={'kind':'test'}
        j=Journal(jp,binding,interval=4)
        save=j.save
        def interrupt():
            rec=j.record('file')
            if rec and rec['offset']==8:
                raise KeyboardInterrupt()
            save()
        with patch.object(j,'save',interrupt):
            with self.assertRaises(KeyboardInterrupt):
                j.copy(source,dest,'file',source.stat().st_size)
        with self.assertRaisesRegex(ValueError,'another transfer'):
            Journal(jp,{'kind':'different'},resume=True)
        dest.write_bytes(b'X'+dest.read_bytes()[1:])
        with self.assertRaisesRegex(ValueError,'prefix hash mismatch'):
            Journal(jp,binding,resume=True,interval=4).copy(source,dest,'file',source.stat().st_size)

    def test_pipelined_checkpoint_resume_and_digest(self):
        import hashlib
        from psstorage.transfer import Journal
        source = self.dst.parent/'pipeline-source'
        raw = bytes(range(37))
        source.write_bytes(raw)
        dest = self.dst/'pipeline-dest'
        jp = self.dst.parent/'pipeline.json'
        binding = {'kind':'pipeline'}
        j = Journal(jp, binding, interval=10)
        save = j.save
        def interrupt():
            rec = j.record('file')
            if rec and rec['offset'] == 20:
                raise KeyboardInterrupt()
            save()
        with patch.object(j, 'save', interrupt):
            with self.assertRaises(KeyboardInterrupt):
                j.copy(source, dest, 'file', len(raw), hashlib.sha256(raw).hexdigest(), chunk=4)
        self.assertEqual(json.loads(jp.read_text())['files']['file']['offset'], 10)
        self.assertEqual(dest.read_bytes(), raw[:20])
        result = Journal(jp, binding, resume=True, interval=10).copy(
            source, dest, 'file', len(raw), hashlib.sha256(raw).hexdigest(), chunk=4)
        self.assertEqual(dest.read_bytes(), raw)
        self.assertEqual(result, hashlib.sha256(raw).hexdigest())

    def test_prepare_callback_runs_before_payload(self):
        import hashlib
        from psstorage.transfer import Journal
        source = self.dst.parent/'prepared-source'
        source.write_bytes(b'payload')
        dest = self.dst/'prepared-dest'
        seen = []
        def prepare(path):
            seen.append(path.stat().st_size)
        j = Journal(self.dst.parent/'prepared.json', {'kind':'test'}, interval=4)
        self.assertEqual(j.copy(source,dest,'file',7,chunk=4,prepare=prepare),
                         hashlib.sha256(b'payload').hexdigest())
        self.assertEqual(seen,[0])

    def test_checkpoint_completed_file_reuse(self):
        from psstorage.transfer import Journal
        source=self.src/'user/app'/MAG/'app.pkg'
        dest=self.dst/'file'
        jp=self.dst.parent/'journal.json'
        j=Journal(jp,{'kind':'test'},interval=4)
        digest=j.copy(source,dest,'file',source.stat().st_size)
        size=source.stat().st_size
        before=dest.stat()
        with patch('psstorage.transfer.os.open',side_effect=AssertionError('unexpected file read')):
            self.assertEqual(Journal(jp,{'kind':'test'},resume=True).copy(source,dest,'file',size),digest)
        self.assertEqual(dest.stat().st_ino,before.st_ino)
        self.assertEqual(dest.stat().st_mtime_ns,before.st_mtime_ns)

    def test_restore_streams_once_and_rejects_same_size_corruption(self):
        from psstorage import titles
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src,self.out,[MAG])
            with patch.object(titles,'hash_file',side_effect=AssertionError('unexpected full hash pass')):
                result=restore(self.out,self.dst,sync=lambda:None)
            self.assertEqual(result['verification'],'streaming-sha256')
            dest2=self.dst.parent/'dest2'
            dest2.mkdir()
            p=self.out/MAG/'filesystem/user/app'/MAG/'app.pkg'
            raw=p.read_bytes()
            p.write_bytes(bytes([raw[0]^1])+raw[1:])
            with patch.object(titles,'hash_file',side_effect=AssertionError('unexpected full hash pass')):
                with self.assertRaisesRegex(RuntimeError,'source hash mismatch'):
                    restore(self.out,dest2,sync=lambda:None)

    def test_restore_optional_single_destination_readback(self):
        from psstorage import titles
        from collections import Counter
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src,self.out,[MAG])
            with patch.object(titles,'hash_file',wraps=titles.hash_file) as hashed:
                result=restore(self.out,self.dst,sync=lambda:None,readback=True)
        self.assertEqual(result['verification'],'streaming-sha256+readback')
        paths=Counter(str(call.args[0]) for call in hashed.call_args_list)
        self.assertEqual(len(paths),result['files'])
        self.assertTrue(all(n==1 and p.startswith(str(self.dst)+'/') for p,n in paths.items()))

    def test_corrupt_archive(self):
        from psstorage import titles
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg=='backup must be on separate host storage' else original_require(ok,msg)):
            backup(self.src,self.out,[MAG])
        (self.out/MAG/'filesystem/user/app'/MAG/'app.pkg').write_bytes(b'corrupt')
        with self.assertRaises(ValueError):
            verify(self.out)

    def test_conflict_preflight(self):
        from psstorage import titles
        with patch.object(titles,'require',side_effect=lambda ok,msg:
                None if msg in ('backup must be on separate host storage',
                                'archive must be on separate host storage') else original_require(ok,msg)):
            backup(self.src,self.out,[MAG])
            (self.dst/'user/app'/MAG).mkdir(parents=True)
            with self.assertRaises(ValueError):
                restore(self.out,self.dst,sync=lambda:None)
        self.assertEqual(list((self.dst/'user/app'/MAG).iterdir()),[])

from psstorage.titles import require as original_require

if __name__=='__main__':
    unittest.main()


class SonyPayloadHintTests(unittest.TestCase):
    def test_large_ps5_packages_are_hinted_without_changing_inode_flags(self):
        from psstorage.titles import sony_ps5_payload, prepare_payload, PACKAGE_HINT
        from unittest.mock import patch
        from pathlib import Path
        entry = {'type': 'file', 'path': 'ps5/user/app/PPSA00001/app_02.pkg',
                 'size': 128 * 1024**2}
        self.assertTrue(sony_ps5_payload(entry))
        self.assertFalse(sony_ps5_payload({**entry, 'size': 65536}))
        self.assertFalse(sony_ps5_payload({**entry, 'path': 'user/app/CUSA00001/app.pkg'}))
        with patch('psstorage.titles.os.setxattr') as setxattr:
            prepare_payload(Path('/test/package'), entry, 'sony')
            setxattr.assert_called_once_with(Path('/test/package'), PACKAGE_HINT, b'\x05',
                                             follow_symlinks=False)
            setxattr.reset_mock()
            prepare_payload(Path('/test/package'), entry, 'default')
            setxattr.assert_not_called()

    def test_ps4_creation_hint_requires_native_flags_and_no_exact_identity(self):
        import base64
        import struct
        from psstorage.titles import sony_ps4_payload, package_creation, CREATE_PS4_PACKAGE
        from unittest.mock import call, patch
        from pathlib import Path

        native = base64.b64encode(struct.pack('<I', 0x60000000) + bytes(44)).decode('ascii')
        entry = {'type': 'file', 'path': 'user/app/CUSA00001/app.pkg',
                 'native_inode': native, 'size': 65536}
        path = Path('/test/package.pkg')
        self.assertTrue(sony_ps4_payload(entry))
        self.assertFalse(sony_ps4_payload({**entry, 'path': 'user/app/CUSA00001/app.json'}))
        self.assertFalse(sony_ps4_payload({**entry, 'native_inode':
            base64.b64encode(struct.pack('<I', 0x06000000) + bytes(44)).decode('ascii')}))
        with patch('psstorage.titles.os.path.lexists', return_value=False), \
                patch('psstorage.titles.os.setxattr') as xattr:
            with package_creation(path, entry, 'sony', False):
                xattr.assert_called_once_with(path.parent, CREATE_PS4_PACKAGE, b'package.pkg',
                                              follow_symlinks=False)
            self.assertEqual(xattr.call_args_list, [
                call(path.parent, CREATE_PS4_PACKAGE, b'package.pkg', follow_symlinks=False),
                call(path.parent, CREATE_PS4_PACKAGE, b'', follow_symlinks=False)])
            xattr.reset_mock()
            with package_creation(path, entry, 'sony', True):
                pass
            with package_creation(path, entry, 'default', False):
                pass
            xattr.assert_not_called()
        with patch('psstorage.titles.os.path.lexists', return_value=True), \
                patch('psstorage.titles.os.setxattr') as xattr:
            with package_creation(path, entry, 'sony', False):
                pass
            xattr.assert_not_called()
