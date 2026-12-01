"""Probe canonical FreeBSD UFS2 superblock, not a Sony layout assertion."""
import struct
from .block import Reader

MAGIC = 0x19540119
SB_OFFSET = 65536
MAGIC_OFFSET = 1372

def probe(reader: Reader):
    if reader.size < SB_OFFSET + MAGIC_OFFSET + 4:
        return None
    data = reader.read_at(SB_OFFSET, MAGIC_OFFSET + 4)
    for endian, name in [('<', 'little'), ('>', 'big')]:
        if struct.unpack_from(endian+'I', data, MAGIC_OFFSET)[0] == MAGIC:
            return {'type': 'ufs2', 'byte_order': name, 'superblock_offset': SB_OFFSET,
                    'validation': 'magic only; geometry not validated'}
    return None
