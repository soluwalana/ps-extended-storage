"""Read-only extended storage header and UFS2 geometry inspection."""
import hmac
import os
import struct
from getpass import getpass
from .ufs import MAGIC, SB_OFFSET, MAGIC_OFFSET

SECTOR = 512
HEADER_MAGIC = b'ExtHDD::MetaData'


def decrypt_sector(key, ciphertext, sector):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    if len(ciphertext) != SECTOR:
        raise ValueError('expected a complete 512-byte sector')
    ctx = Cipher(algorithms.AES(key), modes.XTS(sector.to_bytes(16, 'little'))).decryptor()
    return ctx.update(ciphertext) + ctx.finalize()


def read_master():

    try:
        if os.getenv("PS_DRIVE_KEY"):
            key = bytes.fromhex(os.environ["PS_DRIVE_KEY"])
        else:
            key = bytes.fromhex(getpass('Extended storage master key (data then tweak, hex): '))
    except ValueError:
        raise ValueError('expected a 32-byte hexadecimal key') from None

    if len(key) != 32:
        raise ValueError('expected a 32-byte hexadecimal key')
    return key


def derive(reader, master):
    if len(master) != 32:
        raise ValueError('expected a 32-byte master key')
    header = decrypt_sector(master, reader.read_at(0, SECTOR), 0)
    if header[:16] != HEADER_MAGIC:
        raise ValueError('extended storage header mismatch (wrong key or unsupported format)')
    digest = hmac.digest(master[16:] + master[:16], header[32:64], 'sha256')
    return digest[16:] + digest[:16]


def read_aligned(reader, key, offset, length):
    if offset < 0 or length < 0 or offset % SECTOR or length % SECTOR:
        raise ValueError('read must be sector-aligned')
    raw = reader.read_at(offset, length)
    return b''.join(decrypt_sector(key, raw[i:i+SECTOR], (offset+i)//SECTOR)
                    for i in range(0, length, SECTOR))


def geometry(sb, size):
    if len(sb) < MAGIC_OFFSET + 4 or struct.unpack_from('<I', sb, MAGIC_OFFSET)[0] != MAGIC:
        raise ValueError('decrypted primary UFS2 superblock magic mismatch')
    fields = {'sblkno': 8, 'cblkno': 12, 'iblkno': 16, 'dblkno': 20,
              'ncg': 44, 'bsize': 48, 'fsize': 52, 'frag': 56,
              'ipg': 184, 'fpg': 188}
    fs = {name: struct.unpack_from('<I', sb, off)[0] for name, off in fields.items()}
    b, f = fs['bsize'], fs['fsize']
    if not (512 <= f <= b <= 65536 and b & (b-1) == 0 and f & (f-1) == 0
            and b == f * fs['frag'] and fs['frag'] in (1, 2, 4, 8)
            and fs['ncg'] and fs['ipg'] and fs['fpg']):
        raise ValueError('implausible UFS2 geometry')
    stride = fs['fpg'] * f
    if not (0 < fs['sblkno'] < fs['cblkno'] < fs['iblkno'] < fs['dblkno'] < fs['fpg']
            and (fs['ncg']-1)*stride < size
            and (fs['ncg']-1)*stride + fs['dblkno']*f <= size):
        raise ValueError('UFS2 geometry outside source')
    return {'type': 'ufs2', 'byte_order': 'little', 'size_bytes': size,
            'group_stride_bytes': stride, **fs}


def inspect(reader, key):
    if reader.size % SECTOR:
        raise ValueError('source size is not a multiple of 512 bytes')
    return geometry(read_aligned(reader, key, SB_OFFSET, 8192), reader.size)


# Experimental replay of a single opaque field in the decrypted Sony prefix.
RESERVED_SECTOR = 0x6000
RESERVED_FIELD_START = 0x20
RESERVED_FIELD_END = 0x40
RESERVED_LABEL = b'PS4 External Storage Metadata'


def reserved_sector(path):
    with open(path, 'rb', buffering=0) as f:
        if os.pread(f.fileno(), len(RESERVED_LABEL), 0x5000) != RESERVED_LABEL:
            raise ValueError('unexpected Sony reserved metadata header')
        sector = os.pread(f.fileno(), SECTOR, RESERVED_SECTOR)
        if len(sector) != SECTOR:
            raise ValueError('short Sony reserved metadata sector')
        return sector


def reserved_replacement(source, destination):
    if len(source) != SECTOR or len(destination) != SECTOR:
        raise ValueError('invalid reserved metadata sector length')
    a, b = RESERVED_FIELD_START, RESERVED_FIELD_END
    if source[:a] != destination[:a] or source[b:] != destination[b:]:
        raise ValueError('reserved sector differs outside the experimental field')
    return destination[:a] + source[a:b] + destination[b:]


def replay_reserved_sector(path, original, replacement):
    # Caller must have confirmed clean FUSE shutdown and retained the mapping.
    if reserved_sector(path) != original:
        raise ValueError('destination reserved sector changed since preflight')
    if reserved_replacement(replacement, original) != replacement:
        raise ValueError('invalid reserved field replacement')
    with open(path, 'r+b', buffering=0) as f:
        if os.pread(f.fileno(), SECTOR, RESERVED_SECTOR) != original:
            raise ValueError('destination reserved sector changed before write')
        if original != replacement:
            if os.pwrite(f.fileno(), replacement, RESERVED_SECTOR) != SECTOR:
                raise OSError('short reserved sector write')
            os.fsync(f.fileno())
        if os.pread(f.fileno(), SECTOR, RESERVED_SECTOR) != replacement:
            raise OSError('reserved sector readback mismatch')
