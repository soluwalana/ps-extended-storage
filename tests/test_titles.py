import os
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

    def test_discovery(self):
        rows=discover(self.src)['titles']
        self.assertEqual([r['title_id'] for r in rows],[MAG,PS5])
        self.assertTrue(rows[0]['dlc'])
        self.assertTrue(rows[0]['patch'])
        self.assertIn('system_data/priv/appmeta/'+MAG,rows[0]['roots'])
        self.assertEqual(rows[0]['transfer_tasks'],[TASK])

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
        self.assertFalse((self.dst/TASK).exists())
        self.assertTrue((self.out/MAG/'filesystem'/TASK/'d0.pdb').exists())
        self.assertEqual(PDB.parse((self.dst/PLAY).read_bytes()).fields,((1,b'opaque'),))
        self.assertEqual(len(result['detached_playgo_references']),1)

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
