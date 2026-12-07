"""Read-only random-access interface; offsets and lengths are bytes."""
import os
import stat
import struct
import fcntl
import sys
from typing import Protocol

class Reader(Protocol):
    size: int
    def read_at(self, offset: int, length: int) -> bytes: ...

class RawReader:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            s = os.fstat(self.fd)
            self.alignment = 1
            if sys.platform == 'darwin' and (stat.S_ISBLK(s.st_mode) or stat.S_ISCHR(s.st_mode)):
                # XNU sys/disk.h: DKIOCGETBLOCKSIZE, DKIOCGETBLOCKCOUNT.
                self.alignment = struct.unpack('=I', fcntl.ioctl(self.fd, 0x40046418, bytes(4)))[0]
                count = struct.unpack('=Q', fcntl.ioctl(self.fd, 0x40086419, bytes(8)))[0]
                if not self.alignment or not count:
                    raise ValueError('invalid Darwin disk geometry')
                self.size = self.alignment * count
            elif stat.S_ISBLK(s.st_mode) and sys.platform.startswith('linux'):
                self.size = struct.unpack('=Q', fcntl.ioctl(self.fd, 0x80081272, bytes(8)))[0]
            elif stat.S_ISREG(s.st_mode):
                self.size = s.st_size
            else:
                raise ValueError('expected regular file or supported disk device')
        except BaseException:
            os.close(self.fd)
            raise
    def read_at(self, offset, length):
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError('read outside source')
        if not length:
            return b''
        start = offset - offset % self.alignment
        end = ((offset + length + self.alignment - 1) // self.alignment) * self.alignment
        result = bytearray()
        while len(result) < end - start:
            chunk = os.pread(self.fd, end - start - len(result), start + len(result))
            if not chunk:
                raise EOFError('short source read')
            result.extend(chunk)
        return bytes(result[offset-start:offset-start+length])
    def __enter__(self): return self
    def __exit__(self, *args): os.close(self.fd)

class SliceReader:
    def __init__(self, source: Reader, base: int, size: int | None = None):
        self.source, self.base = source, base
        self.size = source.size - base if size is None else size
        if base < 0 or self.size < 0 or base + self.size > source.size:
            raise ValueError('invalid slice')
    def read_at(self, offset, length):
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError('read outside slice')
        return self.source.read_at(self.base + offset, length)
