import unittest
import struct
from psstorage.volume_resize import (target_geometry, placement_for_target,
                                    frag_counts, sony_record, change_group, crc32c)
from psstorage.volume_capture import F,B

class ResizeTests(unittest.TestCase):
    def test_native_geometry(self):
        old=dict(size_bytes=500107862016,fpg=425984,fsize=8192,frag=8,dblkno=864,ncg=144)
        new,frags=target_geometry(old,256641603584)
        self.assertEqual(new['ncg'],74)
        self.assertEqual(frags,31328320)
        self.assertEqual(frags-73*new['fpg'],231488)

    def test_modulo_only_wraps_group_and_preserves_archive(self):
        g=dict(fpg=1000,ncg=3,frag=8)
        plan={'packages':{'x':{'runs':[[4056,2]],'tables':[[1,12,4080]]}}}
        with self.assertRaisesRegex(ValueError,'outside destination'):
            placement_for_target(plan,g,2700)
        mapped,count=placement_for_target(plan,g,2700,True)
        self.assertEqual(mapped['packages']['x']['runs'],[[1056,2]])
        self.assertEqual(mapped['packages']['x']['tables'],[[1,12,1080]])
        self.assertEqual(count,2)
        self.assertEqual(plan['packages']['x']['runs'],[[4056,2]])

    def test_modulo_rejects_overlap_and_partial_tail(self):
        g=dict(fpg=1000,ncg=3,frag=8)
        for runs,pattern in (([[4056,2],[1056,1]],'overlapping'),
                             ([[2696,2]],'cannot fit')):
            with self.assertRaisesRegex(ValueError,pattern):
                placement_for_target({'packages':{'x':{'runs':runs,'tables':[]}}},g,2700,True)

    def test_fragment_and_sony_counts(self):
        bitmap=bytes([255,0,0b01101100,7])
        nb,nf,hist=frag_counts(bitmap,27)
        self.assertEqual((nb,nf),(1,7))
        self.assertEqual((hist[2],hist[3]),(2,1))
        rec=bytearray(52)
        for off in (4,44,48):
            struct.pack_into('<I',rec,off,0x80000000)
        updated=sony_record(rec,bitmap,27)
        self.assertEqual(struct.unpack_from('<III',updated,4),(0x80000001,7,1))
        self.assertEqual(struct.unpack_from('<I',updated,44)[0],0x80000000)

    def test_cg_partial_bitmap_and_cluster_histogram(self):
        cg=bytearray(65536)
        # fragment map 200..215 (128 fragments), slot zero aliases end.
        struct.pack_into('<6I',cg,92,168,200,244,212,232,16)
        raw,counts=change_group(cg,bytes([255,0,255,7]),27,4,128,False)
        self.assertEqual(counts,(0,2,0,3))
        self.assertEqual(struct.unpack_from('<I',raw,112)[0],3)
        self.assertEqual(raw[232],5)
        self.assertEqual(struct.unpack_from('<4I',raw,216),(2,0,0,0))
        self.assertEqual(raw[204:216],bytes(12))

if __name__=='__main__':
    unittest.main()
