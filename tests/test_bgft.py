import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from psstorage.bgft import (PDB, crc32c, plan_cleanup, finalize_transfer,
                            TASK_REF, REF_FIELD, Volume)

MAG = 'CUSA02421'
LBP = 'CUSA00473'
MC = 'UP4139-CUSA02421_00-MAMA02GP40000003'
LC = 'UP9000-CUSA00473_00-LBP3GAME00000001'
TASK = 'user/bgft/task/10000001'
OTHER = 'user/bgft/task/10000002'
PLAY = 'user/playgo/app/' + LC + '/00/d1.pdb'


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'volume'
        self.root.mkdir()
        self.task(TASK, MAG, MC)

    def put(self, rel, raw):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        return p

    def task(self, rel, title, content):
        raw = PDB(0, ((0x7c, title.encode()), (0x74, content.encode()))).encode()
        for name in ('d0.pdb', 'd1.pdb'):
            self.put(rel + '/' + name, raw)

    def test_crc_and_roundtrip(self):
        self.assertEqual(crc32c(b'123456789'), 0xe3069283)
        p = PDB(1, ((2, b'abc'), (2, b'abc'), (REF_FIELD, b'x')))
        self.assertEqual(PDB.parse(p.encode()), p)
        self.assertEqual(PDB.parse(p.without_reference(b'x')).fields, p.fields[:2])
        with self.assertRaises(ValueError):
            PDB.parse(p.encode()[:-1] + b'\0')

    def test_unequal_lengths_roundtrip(self):
        for version in (0,1):
            p = PDB(version, ((0x191,b'12345678'),(REF_FIELD,b'x'),
                             (0x13b0,b'{}'+b'\xaf'*31)), ((0,4),(2,2)))
            parsed = PDB.parse(p.encode())
            self.assertEqual(parsed,p)
            self.assertEqual(parsed.encode(),p.encode())
            self.assertEqual(parsed.meaningful_values(0x191),[b'1234'])
            if version == 1:
                detached = PDB.parse(parsed.without_reference(b'x'))
                self.assertEqual(detached.fields,(p.fields[0],p.fields[2]))
                self.assertEqual(detached.secondary_lengths,((0,4),(1,2)))
        with self.assertRaises(ValueError):
            PDB.parse(struct.pack('<IIII',0,0x191,8,9)+b'12345678')

    def test_only_completed_title(self):
        self.task(OTHER, LBP, LC)
        self.put('user/app/' + LBP + '/app.pkg', b'opaque')
        p = plan_cleanup(self.root, [MAG])
        self.assertEqual(p.tasks, (TASK,))
        self.assertEqual(len(p.originals), 2)
        self.assertTrue((self.root / OTHER).is_dir())

    def test_installed_title_blocks_cleanup(self):
        self.put('user/app/' + MAG + '/app.pkg', b'opaque')
        with self.assertRaises(ValueError):
            plan_cleanup(self.root, [MAG])

    def test_empty_application_directory_allowed(self):
        (self.root / 'user/app' / MAG).mkdir(parents=True)
        self.assertEqual(plan_cleanup(self.root, [MAG]).tasks, (TASK,))

    def test_native_cross_title_detach(self):
        self.put('user/app/' + LBP + '/app.pkg', b'opaque')
        ref = TASK_REF + b'10000001'
        p = PDB(1, ((0x69, b'LBP'), (REF_FIELD, ref), (0x84, b'1.0')))
        self.put(PLAY, p.encode())
        plan = plan_cleanup(self.root, [MAG])
        self.assertEqual(len(plan.rewrites), 1)
        self.assertEqual(len(p.encode()) - len(plan.rewrites[0][1]), 45)
        self.assertEqual(PDB.parse(plan.rewrites[0][1]).fields,
                         ((0x69, b'LBP'), (0x84, b'1.0')))
        self.assertEqual((self.root / PLAY).read_bytes(), p.encode())

    def test_ambiguous_ref_blocks(self):
        self.put('user/app/' + LBP + '/app.pkg', b'opaque')
        self.put(PLAY, PDB(1, ((REF_FIELD, TASK_REF + b'10000001'),
                                (REF_FIELD, TASK_REF + b'10000002'))).encode())
        with self.assertRaises(ValueError):
            plan_cleanup(self.root, [MAG])

    def test_unknown_task_file_blocks(self):
        self.put(TASK + '/unexpected', b'x')
        with self.assertRaises(ValueError):
            plan_cleanup(self.root, [MAG])

    def test_corrupt_pdb_blocks(self):
        self.put(TASK + '/d0.pdb', b'bad')
        with self.assertRaises(ValueError):
            plan_cleanup(self.root, [MAG])

    def test_symlink_blocks(self):
        (self.root / TASK / 'd0.pdb').unlink()
        (self.root / TASK / 'd0.pdb').symlink_to('/etc/passwd')
        with self.assertRaises(ValueError):
            plan_cleanup(self.root, [MAG])

    def test_requires_verification(self):
        with self.assertRaises(ValueError):
            finalize_transfer(self.root, [MAG], destination_verified=False,
                              evidence_dir='unused', sync=lambda: None)
        self.assertTrue((self.root / TASK).exists())

    def test_evidence_failure_no_mutation(self):
        with patch('psstorage.bgft.write_evidence', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                finalize_transfer(self.root, [MAG], destination_verified=True,
                                  evidence_dir='unused', sync=lambda: None)
        self.assertTrue((self.root / TASK).exists())

    def test_finalize_order_and_idempotence(self):
        self.task(OTHER, LBP, LC)
        self.put('user/app/' + LBP + '/app.pkg', b'opaque')
        self.put(PLAY, PDB(1, ((0x69, b'LBP'), (REF_FIELD, TASK_REF+b'10000001'))).encode())
        calls = []
        def flush():
            calls.append(((self.root/TASK).exists(),
                          PDB.parse((self.root/PLAY).read_bytes()).values(REF_FIELD)))
        with patch('psstorage.bgft.write_evidence', return_value=Path('/host/evidence')):
            result = finalize_transfer(self.root, [MAG], destination_verified=True,
                                       evidence_dir='unused', sync=flush)
        self.assertEqual(result['status'], 'cleaned')
        self.assertEqual(calls, [(True, []), (False, [])])
        self.assertTrue((self.root/OTHER).exists())
        self.assertEqual(finalize_transfer(self.root, [MAG], destination_verified=True,
                                          evidence_dir='unused', sync=flush)['status'], 'already-clean')

    def test_flush_failure_retains_task(self):
        def fail():
            raise OSError('flush failed')
        with patch('psstorage.bgft.write_evidence', return_value=Path('/host/evidence')):
            with self.assertRaises(OSError):
                finalize_transfer(self.root, [MAG], destination_verified=True,
                                  evidence_dir='unused', sync=fail)
        self.assertTrue((self.root/TASK).exists())


if __name__ == '__main__':
    unittest.main()
