# ps-storage

Experimental, read-only Linux research toolkit for PS4/PS5 USB extended storage. Goal: file-level backup without imaging the entire disk. **Not a mount driver yet.** No package decryption or license processing.

## Quick start

Python 3.10+, Linux; no runtime dependencies.

```sh
python -m unittest discover -s tests -v
lsblk -o NAME,SIZE,MODEL,RO,FSTYPE
sudo python -m psstorage.cli /dev/sdX probe --base 0 --base 0x100000
sudo python -m psstorage.cli /dev/sdX sample --offset 0 --offset 0x10000 --offset 0x20000
```

Replace sdX with the correct drive. Prefer an image or a spare test drive; the program opens sources read-only. Probe bases are exploratory, not verified Sony partition offsets. Sample output contains raw prefixes; inspect before posting publicly. High entropy does not prove encryption. A magic match is only a candidate, not proof of mountability.

## Architecture

`RawReader -> SliceReader -> future format-specific reader -> UFS probe -> future filesystem adapter`

`Reader.read_at(offset,length)` returns exactly the requested bytes or raises. Offsets are bytes relative to the reader. The CLI currently implements bounded reads, entropy sampling, and standard UFS2 magic probing in both byte orders. No write API exists.

## Research milestones

1. Capture raw header samples and device geometry from a small disposable PS4/PS5 USB extended storage disk. Record firmware, formatting console, sector sizes and whether the disk has a partition table. Preserve originals.
2. Determine volume layout and verify whether UFS2 is actually present. The PS4/PS5 cross-compatibility evidence is not proof that either uses unmodified UFS2.
3. Compare known plaintext filesystem structures and independently validate any proposed format-specific reader against real fixtures. No Sony-specific crypto/layout is implemented in this seed.
4. Validate superblock geometry, cylinder groups and directory traversal against a standard UFS2 fixture and then real storage.
5. Choose read-only FUSE if reads depend on filesystem semantics, or NBD if a consistent plaintext block view exists. Reuse existing UFS support where possible.

## References

- FreeBSD UFS layout: https://github.com/freebsd/freebsd-src/blob/main/sys/ufs/ffs/fs.h
- Linux UFS: https://github.com/torvalds/linux/tree/master/fs/ufs
- PS4 HDD Explorer (internal storage only): https://github.com/QuayeWorks/PS4-HDD-Explorer
- PS4 HDD Decryption Helper: https://psx-place.com/resources/ps4-hdd-decryption-helper.1294/

## Contribution policy

Do not commit console identifiers, keys, proprietary firmware, game content or raw personal drive images. Use synthetic fixtures. License intentionally undecided pending repository owner's choice.
