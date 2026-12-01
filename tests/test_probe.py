import tempfile
import unittest
import struct
from psstorage.block import RawReader, SliceReader
from psstorage.ufs import probe, MAGIC

class Tests(unittest.TestCase):
    def test_probe(self):
        for endian, name in [('<','little'), ('>','big')]:
            with self.subTest(endian=endian), tempfile.NamedTemporaryFile() as f:
                base = 4096
                data = bytearray(base + 65536 + 8192)
                struct.pack_into(endian+'I', data, base+65536+1372, MAGIC)
                f.write(data); f.flush()
                with RawReader(f.name) as r:
                    self.assertIsNone(probe(r))
                    self.assertEqual(probe(SliceReader(r,base))['byte_order'], name)
                    with self.assertRaises(ValueError): r.read_at(-1,1)
                    with self.assertRaises(ValueError): r.read_at(r.size,1)
                    with self.assertRaises(ValueError): SliceReader(r,base).read_at(-1,1)
    def test_short(self):
        with tempfile.NamedTemporaryFile() as f, RawReader(f.name) as r:
            self.assertIsNone(probe(r))
