import base64
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from psstorage.support_relocation import validate_entries, inventory
from psstorage.volume_resize import RetainedInodesOutsideTarget


def identity(ino):
    return base64.b64encode(struct.pack('<8I',1,1,26624,425984,8192,32,ino,1)).decode()


def row(path,ino,typ='directory'):
    return dict(path=path,type=typ,native_identity=identity(ino))


class SupportRelocationTests(unittest.TestCase):
    def setUp(self):
        self.g=dict(ncg=74,ipg=26624)
        self.root=136*self.g['ipg']
        self.rows=[row('ps5',self.root),row('ps5/user',self.root+1),
                   row('ps5/user/app',self.root+2)]
        self.ids={self.root,self.root+1,self.root+2}
        self.archive={'entries':[row('user/app/CUSA00473',745484)]}

    def test_exact_inventory(self):
        self.assertEqual(validate_entries(self.rows,self.archive,self.g,self.ids),
                         {e['path']:e['native_identity'] for e in self.rows})

    def test_reject_unrelated_out_of_range_inode(self):
        with self.assertRaisesRegex(ValueError,'not exclusively'):
            validate_entries(self.rows,self.archive,self.g,self.ids|{self.root+3})

    def test_reject_in_range_directory(self):
        self.rows[-1]=row('ps5/user/app',4)
        with self.assertRaisesRegex(ValueError,'in-range'):
            validate_entries(self.rows,self.archive,self.g,self.ids)

    def test_reject_selected_archive_identity_or_path(self):
        for entry in (row('ps5/user',10),row('other',self.root)):
            with self.assertRaisesRegex(ValueError,'conflicts'):
                validate_entries(self.rows,{'entries':[entry]},self.g,self.ids)

    def test_reject_file_or_symlink_before_native_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'ps5').mkdir()
            (root/'ps5/file').write_bytes(b'x')
            with patch('psstorage.support_relocation.entries') as scan:
                with self.assertRaisesRegex(ValueError,'directories only'):
                    inventory(root,self.archive,self.g,self.ids)
                scan.assert_not_called()
                (root/'ps5/file').unlink()
                (root/'ps5/link').symlink_to(root,target_is_directory=True)
                with self.assertRaisesRegex(ValueError,'directories only'):
                    inventory(root,self.archive,self.g,self.ids)
                scan.assert_not_called()

    def test_error_preserves_all_outside_inodes(self):
        exc=RetainedInodesOutsideTarget([self.root+2,self.root],self.g['ipg'])
        self.assertEqual(exc.inodes,(self.root,self.root+2))
        self.assertIn('CG range: 136',str(exc))


if __name__=='__main__':
    unittest.main()
