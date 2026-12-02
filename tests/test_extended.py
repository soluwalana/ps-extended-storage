import hmac
import struct
import unittest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from psstorage.extended import derive, inspect, read_aligned, HEADER_MAGIC
from psstorage.ufs import MAGIC, SB_OFFSET, MAGIC_OFFSET

class Reader:
    size = 0xD0000000 * 2
    def __init__(self):
        self.sectors = {}
    def read_at(self, offset, length):
        return b''.join(self.sectors.get(i, bytes(512))
                        for i in range(offset, offset+length, 512))


def encrypt(key, data, sector):
    ctx = Cipher(algorithms.AES(key), modes.XTS(sector.to_bytes(16, 'little'))).encryptor()
    return ctx.update(data) + ctx.finalize()


class ExtendedTests(unittest.TestCase):
    def setUp(self):
        self.master = bytes(range(32))
        self.r = Reader()
        header = bytearray(512)
        header[:16] = HEADER_MAGIC
        header[32:64] = bytes(range(32, 64))
        self.r.sectors[0] = encrypt(self.master, bytes(header), 0)
        digest = hmac.digest(self.master[16:] + self.master[:16], header[32:64], 'sha256')
        self.key = digest[16:] + digest[:16]
        self.sb = bytearray(8192)
        for off, val in {8:16, 12:24, 16:32, 20:864, 44:2, 48:65536,
                         52:8192, 56:8, 184:26624, 188:425984, MAGIC_OFFSET:MAGIC}.items():
            struct.pack_into('<I', self.sb, off, val)
        for i in range(0, len(self.sb), 512):
            off = SB_OFFSET + i
            self.r.sectors[off] = encrypt(self.key, bytes(self.sb[i:i+512]), off//512)

    def test_valid(self):
        self.assertEqual(derive(self.r, self.master), self.key)
        self.assertEqual(read_aligned(self.r, self.key, SB_OFFSET, 8192), self.sb)
        info = inspect(self.r, self.key)
        self.assertEqual(info['group_stride_bytes'], 0xD0000000)
        self.assertEqual(info['bsize'], 65536)

    def test_wrong_key(self):
        with self.assertRaisesRegex(ValueError, 'header mismatch'):
            derive(self.r, self.master[::-1])

    def test_invalid_superblock(self):
        self.r.sectors[SB_OFFSET + 1024] = bytes(512)
        with self.assertRaisesRegex(ValueError, 'magic mismatch'):
            inspect(self.r, self.key)

    def test_alignment(self):
        with self.assertRaises(ValueError):
            read_aligned(self.r, self.key, 1, 512)
