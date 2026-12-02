# ps-storage

Read-only Linux toolkit for PS4/PS5 USB extended storage research and file-level backups. Uses the existing Linux dm-crypt and upstream fuse-ufs rather than a new filesystem driver. Does not decrypt packages or process licenses.

## Installation

Python 3.10+, Linux, cryptsetup, util-linux (losetup, umount), and [fuse-ufs](https://github.com/realchonk/fuse-ufs) built for Linux/FUSE3. Ubuntu example:

```sh
sudo apt install cryptsetup util-linux fuse3 libfuse3-dev pkg-config
python -m venv .venv
. .venv/bin/activate
pip install -e .
python -m unittest discover -s tests -v
```

Build fuse-ufs separately with Rust >= 1.90 and `make`, then either install it or pass the absolute path to `fuse-ufs-bin`. Mount management requires root; use the virtual environment executable explicitly with sudo. `info` needs only read access to the source.

## Usage

```sh
psstorage info /mnt/devdrive/ps5-dev.img
sudo mkdir -p /mnt/ps5
sudo .venv/bin/psstorage mount /mnt/devdrive/ps5-dev.img /mnt/ps5 \
    --fuse-bin "$HOME/other/fuse-ufs/fuse-ufs-bin" --allow-other
sudo .venv/bin/psstorage status
sudo ls -lah /mnt/ps5
sudo .venv/bin/psstorage umount /mnt/ps5
```

`info` and `mount` prompt for the externally supplied extended storage master key (32 bytes in hexadecimal, data key followed by tweak key). No keys are bundled, printed, passed as command-line arguments, or saved to state files. The key is sent to cryptsetup via stdin. The kernel retains the derived key while the mapping is active.

`mount` accepts a regular disk image or a Linux block device. Mountpoints must already exist and be empty. The source is opened read-only; image loop devices and dm-crypt mappings are explicitly read-only, and FUSE is mounted read-only with nodev, nosuid and noexec. `--allow-other` does not override original file ownership or permissions. Use a development image rather than your master backup; do not modify the backing source while mounted. The utility does not globally set physical devices read-only, so other programs must not write to the source.

The tool manages only mounts it creates. It keeps root-only, key-free state and FUSE logs under `/run/psstorage`. Failed operations attempt reverse-order cleanup; if cleanup fails, `status` and `umount` can be retried after resolving the error (e.g. close open files). Do not manually alter managed loop devices or mappings while in use. A hard kill or crash during resource allocation may require manual recovery using `findmnt`, `cryptsetup status` and `losetup -l`. State is local to the current boot/mount namespace. Never blindly close or detach a device from another application.

## Existing research commands

The original source-first syntax remains supported:

```sh
psstorage /dev/sdX probe --base 0 --base 0x100000
psstorage /dev/sdX sample --offset 0 --offset 0x10000 --offset 0x20000
```

These diagnostics inspect raw bytes, not decoded filesystem data. Sample output contains raw prefixes; inspect before posting publicly. A magic match is not proof of mountability.

## Architecture

`source -> optional read-only loop -> dm-crypt (AES-XTS) -> fuse-ufs -> mountpoint`

Python validates the header and primary superblock before allocating system resources, then verifies the mapped superblock independently. The FUSE process runs in its foreground mode in a separate session; the CLI waits for a read-only mount to appear before returning. Existing raw block and UFS probe modules remain available.

## Research results and limitations

A PS5-formatted 4 TB USB extended storage image was successfully mounted manually through this stack. Its little-endian UFS2 superblock specifies 64 KiB blocks, 8 KiB fragments, 425,984 fragments/group and 26,624 inodes/group, matching the observed 3.25 GiB group stride. Nested directory traversal, readable JSON/XML, recognizable package headers and random access in an 81 GB file were demonstrated. Full-file integrity against a console-side reference, other firmware/device variants, and file-level restoration remain unverified. The new automation requires real-system integration testing; unit tests use synthetic fixtures and mocked Linux commands. No write support is provided.

## References

- Extended storage format: https://www.psdevwiki.com/ps4/Keys#PS4-PS5_USB_Extended_Storage_Key
- Berion's prior research: https://psx-place.com/resources/ps4-hdd-decryption-helper.1294/
- FreeBSD UFS layout: https://github.com/freebsd/freebsd-src/blob/main/sys/ufs/ffs/fs.h
- Upstream FUSE driver (BSD-2-Clause): https://github.com/realchonk/fuse-ufs

## Contribution policy

Do not commit keys, console identifiers, proprietary firmware, game content or raw personal drive images. Use synthetic fixtures. This project does not redistribute the helper scripts or upstream FUSE code. Project license remains undecided pending the owner's choice.
