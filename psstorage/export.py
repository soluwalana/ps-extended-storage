"""Portable read-only export of a decrypted Sony storage image."""
import os
from .block import RawReader
from .extended import derive, inspect, read_aligned, read_master

CHUNK = 4 * 1024 * 1024


def export_image(source, output, *, master=None):
    # Verify before creating an output. Never open the source for writing.
    with RawReader(source) as reader:
        key = derive(reader, read_master() if master is None else master)
        geometry = inspect(reader, key)
        # Exclusive creation also rejects source aliases and existing output.
        with open(output, 'xb', opener=lambda path, flags: os.open(path, flags, 0o600)) as target:
            for offset in range(0, reader.size, CHUNK):
                data = read_aligned(reader, key, offset, min(CHUNK, reader.size-offset))
                if not any(data):
                    target.seek(len(data), os.SEEK_CUR)
                else:
                    target.write(data)
            target.truncate(reader.size)
            target.flush()
            os.fsync(target.fileno())
    return {'output': os.fspath(output), 'size_bytes': geometry['size_bytes']}
