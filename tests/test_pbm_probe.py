"""Synthetic checks for the PBM relocation experiment; no real images needed."""
import hashlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from psstorage.pbm_probe import inode_layout, pbm_info, compare


class Reader:
    size = 64*1024*1024
    def __init__(self, records):
        self.records=records
    def read_at(self, offset, length):
        raw=self.records[offset]
        assert len(raw)==length
        return raw


class PbmProbeTests(unittest.TestCase):
    def test_inode_and_indirect_layout(self):
        fs=dict(ipg=256,fpg=8192,fsize=8192,iblkno=32,ncg=1,bsize=65536,frag=8)
        sb=bytearray(8192)
        struct.pack_into('<2I',sb,144,10,11)
        struct.pack_into('<q',sb,1080,8192)
        identity=struct.pack('<8I',10,11,256,8192,8192,32,8,42)
        size=13*65536
        offset=32*8192+8*256
        def fixture(first,indirect):
            ino=bytearray(256)
            struct.pack_into('<H',ino,0,0o100644)
            struct.pack_into('<Q',ino,16,size)
            struct.pack_into('<I',ino,80,42)
            struct.pack_into('<12q',ino,112,*(first+i*8 for i in range(12)))
            struct.pack_into('<q',ino,208,indirect)
            pointers=bytearray(65536)
            struct.pack_into('<q',pointers,0,first+12*8)
            return Reader({offset:ino,indirect*8192:pointers})
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'app.pkg'
            with path.open('wb') as f:
                f.truncate(size)
            with patch('psstorage.pbm_probe.read_identity',return_value=identity):
                a=inode_layout(fixture(128,512),sb,fs,path)
                b=inode_layout(fixture(256,520),sb,fs,path)
            self.assertEqual(a['inode'],8)
            self.assertEqual(a['data_blocks'],13)
            self.assertEqual(a['runs'],1)
            self.assertEqual(a['hole_blocks'],0)
            self.assertEqual(a['indirect_blocks'],1)
            self.assertNotEqual(a['data_layout_sha256'],b['data_layout_sha256'])
            self.assertNotEqual(a['indirect_layout_sha256'],b['indirect_layout_sha256'])

    def test_pbm_and_pair(self):
        body=b'pdbm'+bytes(252)+b'\xff'
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'app.pbm'
            p.write_bytes(body+hashlib.sha256(body).digest())
            info=pbm_info(p)
        self.assertTrue(info['footer_valid'])
        info.update(title='CUSA00001',backup_matches=True)
        fs=dict(ncg=1,ipg=256,fpg=8192,fsize=8192,bsize=65536)
        pkg=dict(title='CUSA00001',size=65536,fingerprint='same',inode=8,
                 generation=42,inode_byte_offset=1000,first_data_byte=1048576,
                 last_data_byte=1048576,runs=1,data_layout_sha256='a',
                 indirect_layout_sha256='same')
        def report(label, p):
            return dict(schema=1,label=label,kind='native',geometry=fs,
                        fingerprint_mode='full-sha256',packages={'app.pkg':p},
                        pbms={'app.pbm':info})
        a,b=report('a',pkg),report('b',dict(pkg,first_data_byte=2097152,
                 last_data_byte=2097152,data_layout_sha256='b'))
        row=compare([a,b])['pairs'][0]
        self.assertTrue(row['native_pair'])
        self.assertTrue(row['same_title_payload_inventory'])
        self.assertTrue(row['data_layout_changed'])
        self.assertTrue(row['pbms'][0]['same_sha256'])
        self.assertEqual(row['pbms'][0]['address_field_candidates'],[])


if __name__=='__main__':
    unittest.main()
