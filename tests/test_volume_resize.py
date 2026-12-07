import unittest
import struct
from psstorage.volume_resize import (target_geometry, placement_for_target,
                                    frag_counts, sony_record, change_group, crc32c,
                                    validate_truncation, validate_write_plan, verify_resize_writes,
                                    use_modulo_placement)
from types import SimpleNamespace
from psstorage.extended import CAPACITY_OFFSET
from psstorage.volume_capture import F,B

class ResizeTests(unittest.TestCase):
    def test_modulo_policy_is_automatic_only_for_smaller_targets(self):
        self.assertTrue(use_modulo_placement(500107862016,256641603584))
        self.assertFalse(use_modulo_placement(500107862016,500107862016))
        self.assertFalse(use_modulo_placement(500107862016,1000000000000))
        self.assertTrue(use_modulo_placement(500107862016,500107862016,True))

    def test_automatic_shrink_policy_wraps_only_out_of_range_extents(self):
        g=dict(fpg=1000,ncg=3,frag=8)
        plan={'packages':{'x':{'runs':[[56,2],[4056,2]],'tables':[[1,12,4080]]}}}
        mapped,count=placement_for_target(plan,g,2700,use_modulo_placement(5000,3000))
        self.assertEqual(mapped['packages']['x']['runs'],[[56,2],[1056,2]])
        self.assertEqual(mapped['packages']['x']['tables'],[[1,12,1080]])
        self.assertEqual(count,2)
        self.assertEqual(plan['packages']['x']['runs'],[[56,2],[4056,2]])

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

    def test_modulo_bumps_conflict_without_displacing_original(self):
        g=dict(fpg=1000,ncg=3,frag=8)
        plan={'packages':{'x':{'runs':[[4056,2],[1056,1]],'tables':[]}}}
        mapped,count=placement_for_target(plan,g,2700,True)
        self.assertEqual(mapped['packages']['x']['runs'],[[2056,2],[1056,1]])
        self.assertEqual(count,1)
        self.assertEqual(plan['packages']['x']['runs'],[[4056,2],[1056,1]])

    def test_modulo_bumps_past_partial_tail(self):
        g=dict(fpg=1000,ncg=3,frag=8)
        plan={'packages':{'x':{'runs':[[2696,2]],'tables':[]}}}
        mapped,count=placement_for_target(plan,g,2700,True)
        self.assertEqual(mapped['packages']['x']['runs'],[[696,2]])
        self.assertEqual(count,1)

    def test_bump_skips_retained_allocations_and_planned_tables(self):
        g=dict(fpg=128,ncg=4,frag=8)
        # CG1 has retained allocation at local fragments 32..39.
        maps={cg:(128,bytearray([255]*16)) for cg in range(4)}
        maps[1][1][4]=0
        # Existing in-range table occupies the same offset in CG2.
        plan={'packages':{'x':{'runs':[[672,2]],'tables':[[1,12,288]]}}}
        mapped,count=placement_for_target(plan,g,512,True,free_maps=maps)
        self.assertEqual(mapped['packages']['x']['runs'],[[416,2]])
        self.assertEqual(mapped['packages']['x']['tables'],[[1,12,288]])
        self.assertEqual(count,1)
        self.assertEqual(maps[1][1][4],0)
        self.assertEqual(maps[3][1][4],255)

    def test_bump_can_move_in_range_extent_if_occupied(self):
        g=dict(fpg=128,ncg=3,frag=8)
        maps={cg:(128,bytearray([255]*16)) for cg in range(3)}
        maps[1][1][4]=0
        plan={'packages':{'x':{'runs':[[160,1]],'tables':[]}}}
        with self.assertRaisesRegex(ValueError,'retained allocation'):
            placement_for_target(plan,g,384,False,free_maps=maps)
        mapped,count=placement_for_target(plan,g,384,True,free_maps=maps)
        self.assertEqual(mapped['packages']['x']['runs'],[[288,1]])
        self.assertEqual(count,1)

    def test_bump_fails_when_all_candidates_occupied(self):
        g=dict(fpg=128,ncg=3,frag=8)
        maps={cg:(128,bytes(16)) for cg in range(3)}
        plan={'packages':{'x':{'runs':[[416,1]],'tables':[]}}}
        with self.assertRaisesRegex(ValueError,'no collision-free CG'):
            placement_for_target(plan,g,384,True,free_maps=maps)

    def test_bump_preserves_original_indirect_and_avoids_zero_address(self):
        g=dict(fpg=128,ncg=3,frag=8)
        plan={'packages':{'x':{'runs':[[384,1]],'tables':[[1,12,128]]}}}
        mapped,count=placement_for_target(plan,g,384,True)
        self.assertEqual(mapped['packages']['x']['runs'],[[256,1]])
        self.assertEqual(mapped['packages']['x']['tables'],[[1,12,128]])
        self.assertEqual(count,1)

    def test_exact_placement_is_unchanged(self):
        g=dict(fpg=1000,ncg=3,frag=8)
        plan={'packages':{'x':{'runs':[[1056,2]],'tables':[[1,12,1080]]}}}
        self.assertEqual(placement_for_target(plan,g,2700),(plan,0))
        self.assertEqual(placement_for_target(plan,g,2700,True),(plan,0))

    def test_truncation_rejects_live_dropped_inode_or_extent(self):
        # 32 fragments per CG, reserved fragments [8,16).
        empty=(32,bytes([255,0,255,255]),bytes(1),None)
        layout=SimpleNamespace(ncg=3,fpg=32,g=dict(sblkno=8,dblkno=16),
                               maps=[empty,empty,empty])
        validate_truncation(layout,2,56)
        layout.maps[2]=(32,empty[1],bytes([1]),None)
        with self.assertRaisesRegex(ValueError,'retained inode'):
            validate_truncation(layout,2,56)
        layout.maps[2]=(32,bytes([255,0,254,255]),bytes(1),None)
        with self.assertRaisesRegex(ValueError,'retained allocation'):
            validate_truncation(layout,2,56)
        layout.maps[2]=empty
        layout.maps[1]=(32,bytes([255,0,255,254]),bytes(1),None)
        with self.assertRaisesRegex(ValueError,'final CG boundary'):
            validate_truncation(layout,2,56)

    def test_metadata_write_bounds_and_overlap(self):
        data=bytes(512)
        validate_write_plan([(0x10000,data),(0x10200,data)],0x10400)
        for writes in ([(0x10001,data)],[(0x10000,b'x')],
                       [(0x10400,data)],[(0x10000,data),(0x10000,data)],
                       [(CAPACITY_OFFSET,data)]):
            with self.assertRaises(ValueError):
                validate_write_plan(writes,0x10400)

    def test_metadata_readback_rejects_corruption(self):
        data=b'a'*512
        capacity=b'b'*512
        raw=SimpleNamespace(size=0x10400,read_at=lambda off,n:capacity)
        mapped=SimpleNamespace(read_at=lambda off,n:data)
        verify_resize_writes(raw,mapped,0x10400,[(0x10000,data)],capacity)
        mapped.read_at=lambda off,n:bytes(n)
        with self.assertRaisesRegex(ValueError,'metadata readback mismatch'):
            verify_resize_writes(raw,mapped,0x10400,[(0x10000,data)],capacity)
        with self.assertRaisesRegex(ValueError,'capacity sector readback mismatch'):
            verify_resize_writes(raw,mapped,0x10400,[],bytes(512))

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
