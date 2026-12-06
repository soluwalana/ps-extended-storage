"""Extended storage header inspection and guarded plaintext capacity synchronization."""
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



# This sector is plaintext on the backing device, NOT in the AES-XTS
# mapping. Only the three verified little-endian byte counts are updated.
CAPACITY_OFFSET = 0x6000
CAPACITY_LABEL = b'PS4 External Storage Metadata R\0'


def capacity_counts(sb, size):
    fs = geometry(sb, size)
    if sb[209] != 1:
        raise ValueError('capacity synchronization requires a clean UFS superblock')
    minfree = struct.unpack_from('<i', sb, 60)[0]
    nbfree = struct.unpack_from('<q', sb, 0x3f8)[0]
    nffree = struct.unpack_from('<q', sb, 0x408)[0]
    dsize = struct.unpack_from('<q', sb, 0x440)[0]
    fsize, frag = fs['fsize'], fs['frag']
    free = nbfree * frag + nffree
    if not (0 <= minfree <= 99 and nbfree >= 0 and nffree >= 0 and
            0 < dsize <= size // fsize and 0 <= free <= dsize):
        raise ValueError('implausible clean UFS capacity accounting')
    available = max(0, free - dsize * minfree // 100)
    return available * fsize, dsize * fsize, free * fsize


def capacity_replacement(raw, counts):
    if len(raw) != SECTOR or not raw.startswith(CAPACITY_LABEL):
        raise ValueError('unrecognized plaintext Sony capacity sector')
    # The 0/3 words are not decoded yet. Restrict writes to the observed layout.
    if struct.unpack_from('<II', raw, 0x20) != (0, 3):
        raise ValueError('unsupported Sony capacity sector layout')
    if struct.unpack_from('<Q', raw, 0x30)[0] != counts[1]:
        raise ValueError('Sony capacity sector total differs from UFS geometry')
    updated = bytearray(raw)
    struct.pack_into('<QQQ', updated, 0x28, *counts)
    return bytes(updated)


def prepare_capacity_update(raw_reader, mapped_reader):
    import hashlib
    raw = raw_reader.read_at(CAPACITY_OFFSET, SECTOR)
    if not raw.startswith(CAPACITY_LABEL):
        return None
    if raw_reader.size != mapped_reader.size:
        raise ValueError('raw and mapped capacities differ')
    counts = capacity_counts(mapped_reader.read_at(SB_OFFSET, 8192), mapped_reader.size)
    replacement = capacity_replacement(raw, counts)
    return {'header_sha256': hashlib.sha256(raw_reader.read_at(0, SECTOR)).hexdigest(),
            'size': raw_reader.size, 'before': raw.hex(), 'after': replacement.hex()}


def apply_capacity_update(path, plan):
    """Apply after the encrypted mapping and loop device have been released."""
    import hashlib
    from .block import RawReader
    original = bytes.fromhex(plan['before'])
    replacement = bytes.fromhex(plan['after'])
    if capacity_replacement(original, struct.unpack_from('<QQQ', replacement, 0x28)) != replacement:
        raise ValueError('invalid pending Sony capacity update')
    with RawReader(path) as reader:
        if (reader.size != plan['size'] or
                hashlib.sha256(reader.read_at(0, SECTOR)).hexdigest() != plan['header_sha256']):
            raise ValueError('Sony backing identity changed before capacity synchronization')
        current = reader.read_at(CAPACITY_OFFSET, SECTOR)
    if current not in (original, replacement):
        raise ValueError('Sony capacity sector changed before synchronization')
    with open(path, 'r+b', buffering=0) as f:
        fd = f.fileno()
        if hashlib.sha256(os.pread(fd, SECTOR, 0)).hexdigest() != plan['header_sha256']:
            raise ValueError('Sony backing identity changed before write')
        current = os.pread(fd, SECTOR, CAPACITY_OFFSET)
        if current not in (original, replacement):
            raise ValueError('Sony capacity sector changed before write')
        if current != replacement:
            if os.pwrite(fd, replacement, CAPACITY_OFFSET) != SECTOR:
                raise OSError('short Sony capacity sector write')
        os.fsync(fd)
        if os.pread(fd, SECTOR, CAPACITY_OFFSET) != replacement:
            raise OSError('Sony capacity sector readback mismatch')
