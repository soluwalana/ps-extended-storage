import argparse
import json
import math
import sys
from collections import Counter
from .block import RawReader, SliceReader
from .ufs import probe

def number(s):
    n = int(s, 0)
    if n < 0: raise argparse.ArgumentTypeError('must be nonnegative')
    return n

def management(argv):
    from . import mount as manager
    from .extended import derive, inspect, read_master
    p = argparse.ArgumentParser(description='PlayStation extended storage (read-only by default)')
    sub = p.add_subparsers(dest='command', required=True)
    a = sub.add_parser('info', help='validate encrypted header and show UFS2 geometry')
    a.add_argument('source')
    a = sub.add_parser('mount', help='mount an image or block device (read-only by default)')
    a.add_argument('source'); a.add_argument('target')
    a.add_argument('--fuse-bin', help='path to upstream fuse-ufs binary')
    a.add_argument('--rw', '--read-write', dest='read_write', action='store_true',
                   help='EXPERIMENTAL: permit writes to a disposable image only')
    a.add_argument('--allow-other', action='store_true', help='allow other users subject to original permissions')
    a = sub.add_parser('open', help='open a decoded device without mounting FUSE')
    a.add_argument('source')
    a.add_argument('--name', required=True, help='device mapper name')
    a.add_argument('--rw', '--read-write', dest='read_write', action='store_true',
                   help='EXPERIMENTAL: permit writes to a disposable image only')
    a = sub.add_parser('close', help='close a standalone managed device')
    a.add_argument('name')
    sub.add_parser('status', help='list managed mounts and standalone mappings')
    a = sub.add_parser('umount', aliases=['unmount'], help='release managed mount and backing devices')
    a.add_argument('target')
    args = p.parse_args(argv)
    try:
        if args.command == 'info':
            with RawReader(args.source) as r:
                result = inspect(r, derive(r, read_master()))
        elif args.command == 'mount':
            if args.read_write:
                print('WARNING: experimental UFS writes can corrupt the image; use a disposable clone.',
                      file=sys.stderr)
            result = manager.mount(args.source, args.target, args.fuse_bin, args.allow_other,
                                   read_write=args.read_write)
        elif args.command == 'open':
            if args.read_write:
                print('WARNING: use a disposable writable clone only.', file=sys.stderr)
            result = manager.open_mapping(args.source, args.name, read_write=args.read_write)
        elif args.command == 'close':
            manager.close_mapping(args.name)
            result = {'closed': args.name}
        elif args.command == 'status':
            result = manager.status()
        else:
            manager.unmount(args.target)
            result = {'unmounted': args.target}
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, EOFError, RuntimeError, ImportError) as e:
        p.exit(1, f'error: {e}\n')
    except KeyboardInterrupt:
        p.exit(130, 'interrupted\n')


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ('info', 'mount', 'open', 'close', 'status', 'umount', 'unmount'):
        return management(sys.argv[1:])
    if len(sys.argv) == 1 or sys.argv[1] in ('-h', '--help'):
        print('Management: psstorage {info,mount,open,close,status,umount} --help')
        print('Diagnostics: psstorage SOURCE {probe,sample} --help')
        if len(sys.argv) == 1:
            return
    p = argparse.ArgumentParser(description='Read-only PlayStation storage research tools')
    p.add_argument('source')
    sub = p.add_subparsers(dest='command', required=True)
    a = sub.add_parser('probe'); a.add_argument('--base', type=number, action='append')
    a = sub.add_parser('sample'); a.add_argument('--offset', type=number, action='append', required=True); a.add_argument('--length', type=number, default=4096)
    args = p.parse_args()
    try:
        with RawReader(args.source) as r:
            out = {'size_bytes': r.size, 'results': []}
            if args.command == 'probe':
                for base in args.base or [0, 1048576]:
                    if base <= r.size:
                        out['results'].append({'base': base, 'ufs': probe(SliceReader(r, base))})
            else:
                if not 0 < args.length <= 1048576: p.error('length must be 1..1048576')
                for off in args.offset:
                    b = r.read_at(off, args.length)
                    counts = Counter(b)
                    h = -sum((n/len(b))*math.log2(n/len(b)) for n in counts.values())
                    out['results'].append({'offset': off, 'length': len(b), 'entropy_bits_per_byte': round(h, 4), 'zero_fraction': counts[0]/len(b), 'prefix_hex': b[:64].hex()})
            print(json.dumps(out, indent=2))
    except (OSError, ValueError, EOFError) as e:
        p.exit(1, f'error: {e}\n')

if __name__ == '__main__': main()
