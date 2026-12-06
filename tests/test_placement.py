import base64
import struct
import unittest
from psstorage.placement import pack_entry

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
