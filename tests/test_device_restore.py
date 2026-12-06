import unittest
from psstorage.device_restore import decide, compatible, check_bounds
import base64
import struct

def volume(header='a',size=1000,ncg=1):
    return dict(header_sha256=header,fs_id=[1,1],geometry=dict(
        type='ufs2',byte_order='little',bsize=65536,fsize=8192,frag=8,
        ipg=26624,fpg=425984,iblkno=32,sblkno=16,cblkno=24,dblkno=864,
        ncg=ncg,size_bytes=size))

class DeviceRestoreTests(unittest.TestCase):
    def test_same_lineage_in_place_even_with_force(self):
        self.assertEqual(decide(volume(),volume(),1000,False),'in-place')
        self.assertEqual(decide(volume(),volume(),1000,True),'in-place')
    def test_wrong_lineage_requires_force_and_rejects_growth(self):
        with self.assertRaisesRegex(ValueError,'use --force'):
            decide(volume('b'),volume(),1000,False)
        self.assertEqual(decide(volume('b'),volume(),1000,True),'replace')
        self.assertEqual(decide(None,volume(),1000,True),'replace')
        self.assertEqual(decide(None,volume(),500,True),'replace')
        with self.assertRaisesRegex(ValueError,'larger-capacity'):
            decide(None,volume(),1500,True)
    def test_ps5_portable(self):
        self.assertEqual(decide(volume('b'),None,1000,False),'in-place')
        with self.assertRaises(ValueError):
            decide(None,None,1000,True)
    def test_existing_resized_lineage(self):
        self.assertTrue(compatible(volume(size=500,ncg=2),volume()))
    def test_extent_and_inode_bounds(self):
        identity=base64.b64encode(struct.pack('<8I',1,1,26624,425984,8192,32,10,1)).decode()
        archive={'entries':[{'path':'pkg','native_identity':identity}]}
        plan={'packages':{'pkg':{'runs':[[80,2]],'tables':[[1,12,96]]}}}
        check_bounds(archive,plan,volume()['geometry'],104)
        with self.assertRaisesRegex(ValueError,'extent outside'):
            check_bounds(archive,plan,volume()['geometry'],103)
        with self.assertRaisesRegex(ValueError,'inode outside'):
            check_bounds(archive,plan,{**volume()['geometry'],'ncg':0},104)

if __name__=='__main__':
    unittest.main()
