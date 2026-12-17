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

def mount_access(parser, write_help):
    access = parser.add_mutually_exclusive_group()
    access.add_argument('--ro', '--read-only', dest='read_write', action='store_false',
                        help='open read-only (default)')
    access.add_argument('--rw', '--read-write', dest='read_write', action='store_true',
                        help=write_help)
    parser.set_defaults(read_write=False)


def management(argv):
    from . import mount as manager
    from .extended import derive, inspect, read_master
    p = argparse.ArgumentParser(description='PlayStation extended storage (read-only by default)')
    sub = p.add_subparsers(dest='command', required=True)
    from . import volume_template
    volume_template.add_parser(sub)
    a = sub.add_parser('info', help='validate encrypted header and show UFS2 geometry')
    a.add_argument('source')
    a = sub.add_parser('mount', help='mount an image or block device (read-only by default)')
    a.add_argument('source'); a.add_argument('target')
    a.add_argument('--fuse-bin', help='path to upstream fuse-ufs binary')
    a.add_argument('--profile', choices=['ps5'], help='select the SonyUFS filesystem profile')
    a.add_argument('--allocator', choices=['default', 'sony'], default='default',
                   help='Sony PS4/PS5 region allocation (requires --rw --profile ps5)')
    a.add_argument('--writeback-mib', type=int, help='ordered writeback epoch size in MiB (0 disables; driver default 128)')
    a.add_argument('--sync-writeback', action='store_true', help='disable asynchronous epoch submission for comparison')
    a.add_argument('--mount-timeout', type=float, help='FUSE startup timeout in seconds (PS5: 180, ordinary UFS: 15)')
    mount_access(a, 'mount an image or offline PS5 block device read/write')
    a.add_argument('--allow-other', action='store_true', help='allow other users subject to original permissions')
    a = sub.add_parser('open', aliases=['unlock'], help='open a decrypted block mapping without FUSE')
    a.add_argument('source')
    mount_access(a, 'permit raw writes to offline backing storage')
    a = sub.add_parser('close', aliases=['lock'], help='close a standalone mapping by its original source')
    a.add_argument('source')
    sub.add_parser('status', help='list managed mounts and standalone mappings')
    a = sub.add_parser('umount', aliases=['unmount'], help='release managed mount and backing devices')
    a.add_argument('target')
    a = sub.add_parser('bgft-cleanup', help='inspect or finalize completed title transfer tasks')
    a.add_argument('--source', required=True, help='managed SonyUFS mountpoint')
    a.add_argument('titles', nargs='+', help='explicit completed title IDs')
    a.add_argument('--apply', action='store_true', help='write changes to disposable image')
    a.add_argument('--destination-verified', action='store_true', help='confirm destination was independently verified and flushed')
    a.add_argument('--evidence-dir', help='new host directory for original PDB evidence')
    a = sub.add_parser('deploy-image', help='redeploy a completed raw image to an offline whole disk')
    a.add_argument('--source', required=True, help='completed offline raw image')
    a.add_argument('--output', required=True, help='offline whole block device of matching capacity')
    a.add_argument('--force', action='store_true', help='authorize complete replacement of target contents')
    a.add_argument('--yes', action='store_true', help='skip interactive confirmation; requires --force')
    a.add_argument('--dry-run', action='store_true', help='check source and destination without writing')
    a.add_argument('--sparse-after-trim', action='store_true',
                   help='skip holes and all-zero chunks on an already discarded target')
    a.add_argument('--verify-data-only', action='store_true',
                   help='verify only written chunks; requires --sparse-after-trim; skipped bytes are unverified')
    for op in ('list', 'backup', 'verify', 'restore'):
        a = sub.add_parser(op, help=op + ' title archives')
        a.add_argument('--source', required=True)
        if op != 'list':
            a.add_argument('titles', nargs='*')
            verbosity = a.add_mutually_exclusive_group()
            verbosity.add_argument('--quiet', action='store_true', help='suppress progress logs')
            verbosity.add_argument('--verbose', action='store_true', help='show every file, including small metadata')
        if op in ('backup', 'restore'):
            a.add_argument('--output', required=True)
            a.add_argument('--dry-run', action='store_true')
            a.add_argument('--checkpoint-mib', type=int, default=256, help='durable transfer checkpoint interval in MiB (default: 256)')
            # Retain historical research switches for compatibility, but keep
            # them out of the normal archive-driven CLI.
            a.add_argument('--preserve-inode-identity', action='store_true',
                           help=argparse.SUPPRESS)
        if op == 'restore':
            a.add_argument('--force', action='store_true',
                           help='BLOCK DEVICE ONLY: replace an incompatible drive with the original verified PS4 template; destroys existing contents')
            a.add_argument('--yes', action='store_true',
                           help='BLOCK DEVICE ONLY: skip final interactive replacement confirmation; requires --force')
            a.add_argument('--sparse-after-trim', action='store_true',
                           help='BLOCK DEVICE REPLACEMENT ONLY: skip holes and zero chunks on an already discarded target; requires --force')
            a.add_argument('--verify-data-only', action='store_true',
                           help='verify only written chunks; requires --sparse-after-trim; skipped bytes are unverified')
            a.add_argument('--experiment-modulo-placement', action='store_true',
                           help=argparse.SUPPRESS)
            a.add_argument('--work-dir', help='host staging directory for forced block-device replacement')
            a.add_argument('--fuse-bin', help='driver executable for direct block-device restore')
            a.add_argument('--exact-placement', metavar='PLAN',
                           help=argparse.SUPPRESS)
            a.add_argument('--package-identity-only', action='store_true',
                           help=argparse.SUPPRESS)
            a.add_argument('--allow-cross-volume-identity', action='store_true',
                           help=argparse.SUPPRESS)
            a.add_argument('--support-source', help=argparse.SUPPRESS)
            a.add_argument('--resume', action='store_true', help='continue a journaled restore on the same backing storage')
            a.add_argument('--readback', action='store_true', help='also hash destination files once after flushing')
            bgft = a.add_mutually_exclusive_group()
            bgft.add_argument('--preserve-bgft', dest='sanitize_bgft', action='store_false',
                              help='restore original BGFT and PlayGo files (default)')
            bgft.add_argument('--sanitize-bgft', action='store_true',
                              help='omit only Magicka-owned BGFT pairs referenced by its PlayGo PDBs; never rewrite PlayGo')
            a.set_defaults(sanitize_bgft=False)
        if op == 'backup':
            a.add_argument('--fuse-bin', help='driver executable for automatic PS4 template extraction; default: source mount executable or PATH')
            a.add_argument('--all', action='store_true')
            a.add_argument('--resume', action='store_true', help='resume durable partial files, verify completed archives, or migrate a legacy library index')
        a.add_argument('--json', action='store_true', help='machine-readable output (default)')
    args = p.parse_args(argv)
    try:
        if args.command == 'template':
            result = volume_template.command(args)
        elif args.command == 'info':
            with RawReader(args.source) as r:
                result = inspect(r, derive(r, read_master()))
        elif args.command in ('open', 'unlock'):
            if args.read_write:
                print('WARNING: raw metadata writes can corrupt backing storage; keep a verified backup.',
                      file=sys.stderr)
            result = manager.open_mapping(args.source, read_write=args.read_write)
        elif args.command in ('close', 'lock'):
            manager.close_mapping(args.source)
            result = {'closed': args.source}
        elif args.command == 'mount':
            if args.read_write:
                print('WARNING: writable mount; keep a verified backup and do not modify the backing storage concurrently.',
                      file=sys.stderr)
            result = manager.mount(args.source, args.target, args.fuse_bin, args.allow_other,
                                   read_write=args.read_write, **({'profile': args.profile} if args.profile else {}),
                                   **({'mount_timeout': args.mount_timeout} if args.mount_timeout is not None else {}),
                                   **({'allocator': args.allocator} if args.allocator != 'default' else {}),
                                   **({'writeback_mib': args.writeback_mib} if args.writeback_mib is not None else {}),
                                   **({'sync_writeback': True} if args.sync_writeback else {}))
        elif args.command in ('list', 'backup', 'verify', 'restore'):
            from .titles import command
            result = command(args)
        elif args.command == 'deploy-image':
            from .device_restore import deploy_image
            result = deploy_image(args)
        elif args.command == 'bgft-cleanup':
            from .bgft import managed_cleanup
            result = managed_cleanup(args.source, args.titles, apply=args.apply,
                                     destination_verified=args.destination_verified,
                                     evidence_dir=args.evidence_dir)
        elif args.command == 'status':
            result = manager.status()
        else:
            manager.unmount(args.target)
            result = {'unmounted': args.target}
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, EOFError, RuntimeError, ImportError, KeyError, TypeError) as e:
        p.exit(1, f'error: {e}\n')
    except KeyboardInterrupt:
        p.exit(130, 'interrupted\n')


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ('info', 'mount', 'status', 'umount', 'unmount', 'open', 'unlock', 'close', 'lock', 'bgft-cleanup', 'list', 'backup', 'verify', 'restore', 'template', 'deploy-image'):
        from .privilege import elevate_if_needed
        try:
            elevate_if_needed(sys.argv[1:])
        except (OSError, RuntimeError) as e:
            sys.exit(f'error: {e}')
        return management(sys.argv[1:])
    if len(sys.argv) == 1 or sys.argv[1] in ('-h', '--help'):
        print('Management: psstorage {info,mount,status,umount,open,close,bgft-cleanup,list,backup,verify,restore,template,deploy-image} --help')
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
