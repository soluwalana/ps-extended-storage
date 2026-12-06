# Experimental original-lineage PS4 volume templates

QZ1 and QZ4 establish successful original-lineage LBP restoration, including
coexistence with ordinary PS5 restores. Cross-lineage QZ2 failed despite
package inode and block placement replay. The minimal identity requirements
remain unknown. Preserve the entire native empty raw volume rather than
trying to synthesize undocumented metadata or re-encrypt a target filesystem.

## Scope

This prototype accepts an existing **offline native empty image** (S100, Z0,
etc.), not a populated image or physical device. It keeps every logical raw
byte at its original address, including both encrypted headers, raw capacity
record, all CGs, inode tables, hidden inode 3, initial directories and unused
bytes. No secret key is stored in the manifest. The encrypted image itself
is sensitive evidence and must be kept private. The same console-compatible
master key is still required. The actual native provenance and exclusive
offline ownership are operator prerequisites.

Capture validates master header magic/version/checksum, duplicate header,
mapped UFS geometry, clean superblock, capacity record, and the observed
empty counts (12 allocated inodes / 8 directories). These counts alone are
not a full structural audit. Other empty layouts are rejected deliberately.

A template directory contains volume.img and manifest.json. The image is
read-only by permission; instantiate creates an independent writable image.
A versioned SHA-256 fingerprint covers logical image length and ordered
offset/hash pairs of all nonzero 1 MiB chunks. This is NOT the conventional
whole-file sha256sum; dense zero chunks and holes are treated identically.
SEEK_DATA skips holes when supported; otherwise the tool scans the file.
Copy preserves raw bytes and offsets, not necessarily the host extent layout.
Readback verifies each copy. Output paths must not already exist.

## QZ6 prototype

Run from the updated ps-extended-storage installation (or use
python3 -m psstorage.cli with the checkout on PYTHONPATH). Retain the key
locally; if it is already exported, sudo --preserve-env=PS_DRIVE_KEY avoids
an additional prompt.

    sudo --preserve-env=PS_DRIVE_KEY psstorage template capture \
        --source /mnt/ramdisk/s100-ps5.img \
        --output /mnt/devdrive/volume-templates/S100

    sudo --preserve-env=PS_DRIVE_KEY psstorage template verify \
        --source /mnt/devdrive/volume-templates/S100

    sudo mkdir -p /mnt/ps5-template
    sudo --preserve-env=PS_DRIVE_KEY psstorage template restore \
        --template /mnt/devdrive/volume-templates/S100 \
        --source /mnt/devdrive/fuse-backups \
        --output /mnt/devdrive/qz6-ps5.img \
        --mountpoint /mnt/ps5-template \
        --fuse-bin "$HOME/other/fuse-ufs/fuse-ufs-bin" \
        --placement /mnt/devdrive/lbp-placement.json CUSA00473

Optional: append --ps5 followed by one or more actual backed-up PPSA IDs.
Exact PS4 restoration runs first, preserving full identities as in QZ1/QZ4.
Portable PS5 restoration then uses the ordinary restore path. A failed image
is retained for diagnostics; never deploy it. The final report is emitted
only after clean managed unmount, capacity synchronization, header/geometry
recheck and payload readback via the existing restore implementation.
Native console testing is still required. A key prompt may occur twice
because the existing mount manager independently reads the master key.

Alternatively instantiate alone, then manually mount and restore with the
existing commands:

    sudo --preserve-env=PS_DRIVE_KEY psstorage template instantiate \
        --source /mnt/devdrive/volume-templates/S100 \
        --output /mnt/devdrive/manual-ps5.img

Do not mount the template itself writable. No physical-device deployment
is performed by the tool. For a subsequent operator-controlled raw image
copy, require an offline disposable target of exactly the same byte size;
verify its identity and capacity before writing. Use a complete copy
including zero regions unless zero-read behavior of discarded sectors has
been independently verified. Do not attach multiple clones of the same
lineage to the console simultaneously.

## Limitations / next phase

- Capture from populated source is intentionally not implemented. A later
  extraction tool should operate on a disposable clone, remove title-owned
  objects with the validated Sony writer, verify allocation/accounting and
  preserve original system identities. Its equivalence to native empty
  S100 is an experimental question, not a current guarantee.
- Template selection checks archive identities against the filesystem ID
  and geometry. The legacy title manifest does not bind the raw encryption
  header fingerprint; use the known original lineage. Future backups should
  record this fingerprint and placement evidence automatically.
- One exact PS4 title per combined restore for now (the existing placement
  format describes one title). Multi-title conflict planning, automatic
  placement export, other capacities and actual device portability remain
  separate work.
- Existing restore semantics and clean-shutdown acknowledgement are unchanged.
  No rekeying, synthetic format, external registration edits or console-side
  changes are attempted.
