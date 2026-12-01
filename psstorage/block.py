"""Read-only random-access interface; offsets and lengths are bytes."""
import os
import stat
import struct
import fcntl
from typing import Protocol

class Reader(Protocol):
    size: int
    def read_at(self, offset: int, length: int) -> bytes: ...

class RawReader:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            s = os.fstat(self.fd)
            if stat.S_ISBLK(s.st_mode):
                self.size = struct.unpack('=Q', fcntl.ioctl(self.fd, 0x80081272, bytes(8)))[0]
            elif stat.S_ISREG(s.st_mode):
                self.size = s.st_size
            else:
                raise ValueError('expected regular file or Linux block device')
        except BaseException:
            os.close(self.fd)
            raise
    def read_at(self, offset, length):
        if offset < 0 or length < 0 or offset + length > self.size:
            raise ValueError('read outside source')
        result = bytearray()
        while len(result) < length:
            chunk = os.pread(self.fd, length - len(result), offset + len(result))
            if not chunk:
                raise EOFError('short source read')
            result.extend(chunk)
        return bytes(result)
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
