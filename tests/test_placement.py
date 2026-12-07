import base64
import struct
import unittest
from psstorage.placement import pack_entry, rebind_wire

class PlacementTests(unittest.TestCase):
    def test_dense_double_indirect(self):
        identity = base64.b64encode(struct.pack('<8I',1,1,32,4096,8,4,40,3)).decode()
        # Real UFS block size is at least 512; use 65 + 12 logical blocks to
        # cross the single-indirect boundary for a 512-byte test block.
        size = 77*512
        entry = {'path':'user/app/CUSA00473/app.pkg','size':size,'native_identity':identity}
        plan = {'identity':identity,'size':size,'runs':[[64,63],[4096,14]],
                'tables':[[1,12,8192],[2,76,8256],[1,76,8320]]}
        # Fragment size 8 is a small synthetic wire-protocol fixture.
        raw = pack_entry(plan,entry,512,8)
        self.assertEqual(raw[:32],base64.b64decode(identity))
        self.assertEqual(struct.unpack_from('<QII',raw,32),(size,2,3))
        bad = {**plan,'tables':plan['tables'][:-1]}
        with self.assertRaisesRegex(ValueError,'incomplete indirect'):
            pack_entry(bad,entry,512,8)

    def test_cross_volume_rebind_changes_only_filesystem_id(self):
        original = struct.pack('<8I', 1, 2, 26624, 425984, 8192, 32, 745485, 14352)
        dest = struct.pack('<8I', 3, 4, 26624, 425984, 8192, 32, 2, 1)
        wire = original + struct.pack('<QII', 65536*12, 1, 0) + struct.pack('<QQ', 16384, 12)
        expected = dest[:8] + original[8:]
        rebound = rebind_wire(wire, dest, expected)
        self.assertEqual(rebound[:32], expected)
        self.assertEqual(rebound[8:], wire[8:])
        self.assertEqual(wire[:32], original)
        incompatible = dest[:8] + struct.pack('<I', 13312) + dest[12:]
        with self.assertRaisesRegex(ValueError, 'geometry differs'):
            rebind_wire(wire, incompatible, expected)
        with self.assertRaisesRegex(ValueError, 'identity differs'):
            rebind_wire(wire, dest, dest)
