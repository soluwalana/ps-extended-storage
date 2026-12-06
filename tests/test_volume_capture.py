import struct
import unittest
from unittest.mock import patch
from psstorage.volume_capture import mark_range, set_runs, append_run, resolve_fuse_bin
from psstorage.placement import load_plan

class VolumeCaptureTests(unittest.TestCase):
    def test_fragment_claims_and_duplicate_rejection(self):
        owner=bytearray(3)
        mark_range(owner,1,10)
        mark_range(owner,12,19)
        self.assertEqual(list(set_runs(bytes(x^255 for x in owner),21)),[(1,9),(12,7)])
        with self.assertRaisesRegex(ValueError,'overlapping'):
            mark_range(owner,8,9)
    def test_runs_merge_only_contiguous(self):
        runs=[]
        append_run(runs,8,8)
        append_run(runs,16,8)
        append_run(runs,32,8)
        self.assertEqual(runs,[[8,16],[32,8]])
    def test_explicit_driver_and_missing_override(self):
        with patch('psstorage.volume_capture.shutil.which', side_effect=lambda p: p if p == '/opt/fuse-ufs-bin' else None):
            self.assertEqual(resolve_fuse_bin('/opt/fuse-ufs-bin', '/old'), '/opt/fuse-ufs-bin')
            with self.assertRaisesRegex(ValueError,'not executable'):
                resolve_fuse_bin('/bad', '/opt/fuse-ufs-bin')

    def test_rebuilt_driver_and_path_fallback(self):
        with patch('psstorage.volume_capture.shutil.which', side_effect=lambda p: p if p == '/opt/fuse-ufs-bin' else None):
            self.assertEqual(resolve_fuse_bin(None, '/opt/fuse-ufs-bin (deleted)'), '/opt/fuse-ufs-bin')
        with patch('psstorage.volume_capture.shutil.which', side_effect=lambda p: '/usr/bin/fuse-ufs-bin' if p == 'fuse-ufs-bin' else None):
            self.assertEqual(resolve_fuse_bin(None, '/old'), '/usr/bin/fuse-ufs-bin')
        with patch('psstorage.volume_capture.shutil.which', return_value=None):
            with self.assertRaisesRegex(ValueError,'backup --fuse-bin'):
                resolve_fuse_bin(None, None)

    def test_invalid_embedded_plan(self):
        with self.assertRaises(ValueError):
            load_plan(dict(schema=1,title='CUSA00000'),{},set())

if __name__=='__main__':
    unittest.main()
