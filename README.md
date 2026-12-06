# ps-storage

Read-only-by-default Linux toolkit for PS4/PS5 USB extended storage research and file-level backups. Uses the existing Linux dm-crypt and upstream fuse-ufs rather than a new filesystem driver. Does not decrypt packages or process licenses.

## Installation

Python 3.10+, Linux, cryptsetup, util-linux (losetup, umount), and [fuse-ufs](https://github.com/realchonk/fuse-ufs) built for Linux/FUSE3. Ubuntu example:

```sh
sudo apt install cryptsetup util-linux fuse3 libfuse3-dev pkg-config
python -m venv .venv
. .venv/bin/activate
pip install -e .
python -m unittest discover -s tests -v
```

Build fuse-ufs separately with Rust >= 1.90 and `make`, then either install it or pass the absolute path to `fuse-ufs-bin`. Mount management requires root. The CLI automatically invokes sudo when needed, using the current Python/venv and preserving only the exported PS_DRIVE_KEY and resolved FUSE driver path. Invoke psstorage directly (without an outer sudo). `info` needs only read access to the source; archive verification does not elevate. Sudo policy must permit the command and the narrow environment preservation.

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

`mount` accepts a regular disk image or a Linux block device. Mountpoints must already exist and be empty. By default the source, image loop device, dm-crypt mapping and FUSE mount are read-only. FUSE always uses nodev, nosuid and noexec. `--allow-other` does not override original file ownership or permissions. Use a development image rather than your master backup; do not modify the backing source while mounted. The utility does not globally set physical devices read-only, so other programs must not write to the source.

The tool manages only mounts it creates. It keeps root-only, key-free state and FUSE logs under `/run/psstorage`. Failed operations attempt reverse-order cleanup; if cleanup fails, `status` and `umount` can be retried after resolving the error (e.g. close open files). Do not manually alter managed loop devices or mappings while in use. A hard kill or crash during resource allocation may require manual recovery using `findmnt`, `cryptsetup status` and `losetup -l`. State is local to the current boot/mount namespace. Never blindly close or detach a device from another application.

## Standalone decrypted mappings

For offline metadata inspection or controlled raw experiments, open the decrypted block device without starting FUSE:

```sh
psstorage open /path/to/image-or-device
psstorage status
psstorage close /path/to/image-or-device
```

The JSON output contains the decrypted device path in `mapper`. The default is read-only; explicitly pass `--rw` for writes to disposable offline storage. `unlock` and `lock` are aliases for `open` and `close`. Close by the original source path, not the mapper path. The manager reserves the backing source against other managed mounts, flushes writable standalone mappings before closing, and detaches image loop devices. No FUSE driver is required. Standalone close does not synchronize Sony plaintext capacity accounting; raw experiments are responsible for preserving it if they change allocation metadata.

## Experimental exact package placement

For a controlled restore on a disposable original-volume baseline, pass a native placement plan to restore:

```sh
psstorage restore --source /path/to/backups --output /mnt/ps5-rw \
    --preserve-inode-identity --readback --exact-placement /path/to/placement.json CUSA00473
```

Use the Sony allocator and PS5 profile. The plan binds the original filesystem
ID, inode geometry, inode and generation, package size, ordered full-block
data runs and indirect table addresses. The driver checks free bitmaps before
claiming the specified blocks through ordinary allocation accounting. It
zero-initializes the entire package before publishing its exact map, then
restore writes and verifies the payload normally. Expect additional I/O.
The first version is limited to dense, full-block PS4 packages with at most
double indirect addressing and 1,048,576 data blocks; resume is rejected.
An experimental cross-volume replay is allowed only with
`--package-identity-only --allow-cross-volume-identity` and matching inode
geometry. The original plan is validated against the unmodified source archive,
then only the filesystem ID in the destination-bound request is rebound.
Native package inode number, generation, data and indirect-table addresses
remain unchanged; directory and nonpackage inode identities are not preserved.
The destination filesystem ID itself is not modified. A conflicting address fails instead of
falling back. Use a fresh disposable baseline after any incomplete attempt.
Capture the restored device independently to verify the physical map before
console attachment. No placement plan is used without the explicit flag.

## Experimental read/write mounting

Use only a disposable writable clone; upstream fuse-ufs write support is experimental and can corrupt filesystem structures. Never test on the original drive or sole backup. The `--rw` (alias `--read-write`) flag enables writes through the loop, dm-crypt and FUSE layers. It accepts writable image files and offline Linux block devices (physical writes require `--profile ps5`). It rejects images with no write permission bits or existing loop attachments, and block devices that are read-only, mounted or have dependent devices. Physical restore journals live in root-only `/var/lib/psstorage`; image journals remain beside the image. Keep a verified backup before writing a real drive. Do not attach or modify an image concurrently with a writable mount.

```sh
cp --reflink=always --no-clobber /mnt/devdrive/ps5-dev.img /mnt/devdrive/ps5-restore.img
chmod 644 /mnt/devdrive/ps5-restore.img
sudo mkdir -p /mnt/ps5-restore
sudo .venv/bin/psstorage mount /mnt/devdrive/ps5-restore.img /mnt/ps5-restore \
    --rw --fuse-bin "$HOME/other/fuse-ufs/fuse-ufs-bin"
sudo .venv/bin/psstorage status
sudo .venv/bin/psstorage umount /mnt/ps5-restore
```

Remount without `--rw` to verify persistence. Matching file checksums alone do not prove filesystem consistency or PS5 acceptance. Writable mounting is not a validated restoration workflow.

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

A PS5-formatted 4 TB USB extended storage image was successfully mounted manually through this stack. Its little-endian UFS2 superblock specifies 64 KiB blocks, 8 KiB fragments, 425,984 fragments/group and 26,624 inodes/group, matching the observed 3.25 GiB group stride. Nested directory traversal, readable JSON/XML, recognizable package headers and random access in an 81 GB file were demonstrated. Full-file integrity against a console-side reference, other firmware/device variants, and file-level restoration remain unverified. The new automation requires real-system integration testing; unit tests use synthetic fixtures and mocked Linux commands. Experimental image and physical-device write mounting is provided; physical-device writes require explicit opt-in and remain experimental.

## References

- Extended storage format: https://www.psdevwiki.com/ps4/Keys#PS4-PS5_USB_Extended_Storage_Key
- Berion's prior research: https://psx-place.com/resources/ps4-hdd-decryption-helper.1294/
- FreeBSD UFS layout: https://github.com/freebsd/freebsd-src/blob/main/sys/ufs/ffs/fs.h
- Upstream FUSE driver (BSD-2-Clause): https://github.com/realchonk/fuse-ufs

## Contribution policy

Do not commit keys, console identifiers, proprietary firmware, game content or raw personal drive images. Use synthetic fixtures. This project does not redistribute the helper scripts or upstream FUSE code. Project license remains undecided pending the owner's choice.

### Experimental original-lineage PS4 volume templates

See [volume-template prototype](docs/volume-template.md) for capture, verification, sparse instantiation and one-command image restoration. Requires a native empty image from the original lineage; no re-encryption or physical-device writes.

Managed PS4 backup now automatically captures or verifies the original-lineage template and embeds native placement evidence in the title manifest. PS5-only backup remains portable. See the [experimental workflow and limitations](docs/volume-template.md).
