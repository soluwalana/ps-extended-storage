import argparse
import json
import math
from collections import Counter
from .block import RawReader, SliceReader
from .ufs import probe

def number(s):
    n = int(s, 0)
    if n < 0: raise argparse.ArgumentTypeError('must be nonnegative')
    return n

def main():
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
