# Original-lineage PS4 volume templates

QZ1 and QZ4 establish successful original-lineage LBP restoration, including
coexistence with ordinary PS5 restores. Cross-lineage QZ2 failed despite
package inode and block placement replay. The minimal identity requirements
remain unknown. Preserve the entire native empty raw volume rather than
trying to synthesize undocumented metadata or re-encrypt a target filesystem.

## Historical empty-image capture prototype

The original manual capture prototype accepts an existing **offline native empty image** (S100, Z0,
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

## Historical QZ6 prototype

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

## Historical prototype limitations (superseded in part by automatic capture)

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


## Automatic template capture during managed backup

QZ4 repeated the successful original-lineage PS4 restoration alongside PS5
titles backed up from an entirely different volume. PS5 archives remain
portable; only PS4 title archives acquire an automatic template association.

A managed read-only backup containing CUSA titles now:

1. Reads and verifies the source raw header, clean capacity record and mapped
   geometry. Uses SHA-256 of the original encrypted header as the lineage key.
2. Verifies an existing volume-templates/<header SHA-256>/ template or
   builds one before copying any title payload. No source writes.
3. Scans all allocated inodes and indirect trees and checks exact fragment
   ownership against all CG allocation bitmaps. Retains the original raw
   structural and allocated non-payload bytes. Omits only exclusively owned
   package payload extents of recognized titles on the temporary clone.
4. Mounts the clone writable with the Sony allocator and removes only known
   title-owned directory trees and their associated BGFT tasks. Retains shared
   parent directories, system objects, inode 3 and original identities.
   Requires clean unmount and a second ownership audit and verifies all
   omitted extents are free. Publishes a fingerprinted stripped template only
   after verification. Unlike a native empty baseline, it can retain extra
   support directories; the LBP stripped-template restore has since passed
   native validation.
5. Captures full native identity and dense package placement for each selected
   PS4 title from the source inode and indirect tables. Stores the template
   header/content fingerprints and placement plan inside manifest.json.
   PS5-only backup is unchanged. A legacy completed backup may be enriched
   with --resume after full source and archive verification; old unfinished
   journals may need a fresh backup.

    sudo --preserve-env=PS_DRIVE_KEY psstorage backup \
        --source /mnt/ps5-ro-orig \
        --output /mnt/devdrive/fuse-backups CUSA00473

    sudo --preserve-env=PS_DRIVE_KEY psstorage template restore \
        --source /mnt/devdrive/fuse-backups \
        --output /mnt/devdrive/qz6-ps5.img \
        --mountpoint /mnt/ps5-template CUSA00473

The template and placement arguments are inferred for new archives. Explicit
arguments remain supported for older archives. The template directory must
travel with its associated archive (the association is relative to the title
library). One template per raw header fingerprint per library; verify on reuse.
Unsupported geometry, unsupported package placement, unowned or overlapping
allocations, inconsistent capacity, shared title inodes that cannot be removed,
and incomplete clone teardown cause failure, not a best-effort image. Failed
extractions retain an unpublished .capture-* directory for diagnosis. Inspect
mount status before deleting it. The source must be offline from the console
and mounted read-only through psstorage. No full raw package copy is made in
the common exclusively owned case; shared payloads may require temporary
copying and are not silently omitted. The encrypted template may contain
non-payload metadata or residual non-package bytes; keep it private.

The extractor is limited to the sampled 64 KiB / 8 KiB Sony geometry and
current dense PS4 placement replay. The automatically associated stripped
LBP template has now passed native restoration to a smaller device; see the
native validation section below. General title and geometry coverage is not
established.


## Direct drive restore and explicit replacement

For automatically associated archives, the ordinary restore command now
accepts an offline whole block device as --output, as well as the existing
managed mountpoint. Use a stable /dev/disk/by-id path.

    sudo --preserve-env=PS_DRIVE_KEY psstorage restore \
        --source /mnt/devdrive/fuse-backups \
        --output "$DEVICE" --dry-run CUSA00473

The dry-run reads the header, clean capacity record and geometry, and checks
the selected archive's identity and placement bounds. It does not mount or
write the target and is not a complete allocation-conflict preflight.

A compatible target is mounted and restored in place with automatic full PS4
identity and placement, then optional PS5 titles normally, with readback and
clean unmount. A wrong header, fs_id, incompatible geometry or invalid format
fails without writes. For an intentionally disposable target:

    sudo --preserve-env=PS_DRIVE_KEY psstorage restore \
        --source /mnt/devdrive/fuse-backups \
        --output "$DEVICE" --force \
        --work-dir /mnt/devdrive CUSA00473

**--force authorizes complete destruction of existing target contents when
replacement is required.** It does not overwrite a compatible drive merely
because force was supplied, bypass mount/partition/dependency checks, or
bypass allocation conflicts. The tool first builds a complete restored image
on host storage and verifies it using the normal image workflow. Only then
does it ask for final affirmative confirmation (unless --yes was explicitly
supplied with --force), revalidate device identity/capacity, open the target
exclusively, write the entire image including zero regions by default, flush, and read
back its SHA-256. A failed stage is retained for
diagnosis. The device must be a whole disk without dependent devices; the
operator must select the correct physical disk. A write interrupted after
deployment begins can leave the target unusable.

For an already discarded offline whole disk, use
`--force --sparse-after-trim` to omit holes and all-zero 1 MiB chunks from deployment.
This does not invoke TRIM or change the confirmation, staging, or exclusive
device checks. The raw image SHA-256 still covers every logical byte, and
the entire target is read back. If discarded regions return nonzero data,
only the affected skipped chunks are explicitly zeroed, then the entire
target is flushed and verified again. A remaining mismatch fails the
restore and retains the staging image. The flag is not accepted for a
compatible in-place restore or a managed mount. Dense deployment is the
default; no discard capability is needed for it.

Sparse deployment uses SEEK_DATA/SEEK_HOLE on the staging image when
supported. With `--verify-data-only`, only written chunks are hashed and
read back; unchecked holes may retain stale data. The full-device digest
and zero repair are omitted, and the reported written_data_sha256 is
a fingerprint of the written chunks rather than the entire image.

Forced replacement supports smaller raw capacities. Growth is not implemented.
The verified staging image is shrunk before title restoration; eligible empty
support directories and package extents may be relocated. Archived PS4 inode
identities remain fixed. All allocation bounds and ownership must pass. See the
smaller-drive section below. PS5-only direct restores require an already formatted
valid volume and do not use a PS4 template. One PS4 title per direct restore
is supported. Managed-mount resume remains available. Historical research
overrides are not part of the normal public restore workflow.

If the source mount predates driver-path recording, or its executable was rebuilt, pass `--fuse-bin /absolute/path/to/fuse-ufs-bin` to `psstorage backup`. Driver resolution occurs before building the temporary extraction image; existing verified templates do not require a second FUSE instance.

The CLI now escalates privileged commands internally when invoked as a normal user. Export PS_DRIVE_KEY once and invoke `psstorage backup` or `psstorage restore` directly. The internal sudo preserves the key variable, resolves the FUSE executable from the caller's PATH before escalation, and keeps the privileged system PATH unchanged. Explicit driver arguments and the source mount's recorded executable retain priority. An outer sudo that already discarded the key cannot be repaired by psstorage. Restrictive sudo policies may disallow the requested preservation.

## Native PS4 BGFT compatibility

Native PS4 tasks use hexadecimal identifiers and flat regular-file inventories. PDB storage and secondary lengths are preserved separately, including padding. Owned task directories are archived in full; task-local JSON and PBM snapshots are opaque evidence rather than installed package descriptors. Exact package placement excludes task-local delta files. Display names require matching base content identity. Known orphan tasks remain in the stripped template and are recorded in its manifest; unresolved tasks still block extraction. The explicit post-transfer cleanup and Magicka sanitizer remain restricted to pair-only tasks. Older archives missing newly discovered task files require fresh backup rather than resume enrichment.


## Smaller-drive replacement and collision-aware modulo placement

Use the ordinary restore command with --force on an incompatible target.
Its actual byte capacity is read from the block device. A smaller target
causes the template to be cloned and shrunk on host storage before the
ordinary restore; the physical target is untouched until staged restore,
clean-unmount verification and final interactive confirmation succeed.

    psstorage restore --source /mnt/devdrive/fuse-backups \
        --output "$DEVICE" --force CUSA00473

--yes with --force skips the final interactive confirmation. --dry-run
never writes the target; when support relocation is required it verifies
the support inventory and archive inode bounds but defers the complete
truncation and placement audit until staging cleanup.

For the observed 500 GB -> 256 GB geometry, 144 CGs become 74, with 231488
fragments in the final group. Dropped groups must have no live inodes or
allocations apart from their reserved structures after permitted cleanup.
An entirely out-of-range, directory-only ps5 support tree can be removed
from the disposable clone and recreated after exact PS4 restoration. Its
metadata is retained and old/new inode numbers are reported. Other retained
objects, file-bearing trees, mixed in-range/out-of-range trees, and trees
referenced by the selected PS4 archive are not eligible for relocation.

The original volume encryption header and fs_id are unchanged. The final
CG fragment and cluster maps, global summary, geometry and checksums of
primary and alternate SBs, and raw capacity record are updated. Only changed
metadata sectors are encrypted with the original key/tweak. The inode-3
record array is shortened, vacated slots zeroed, opaque old tail preserved
at its absolute offsets, and changed records rebuilt using the existing
eager allocator policy. This is not an independently established general
native resize algorithm.

Smaller targets automatically enable collision-aware package placement,
including compatible previously downsized volumes. All usable original
package data and indirect-table addresses are reserved first. Each remaining
extent tries its source CG modulo target_ncg, then successive CGs cyclically.
Candidates that overlap retained or planned allocation, land at address zero,
or cross the shortened final group are skipped. Intra-CG offsets, run lengths
and logical positions remain unchanged; larger blocked runs are assigned first.
If no candidate exists, restore fails. This is a bounded greedy placement
policy, not a general packing solver. The final writer still checks exact
allocation and fails on any newly introduced conflict. Archived PS4 inode
numbers/generations are never wrapped; out-of-range archive identities fail.
The archived placement plan remains unchanged.

Downsizing requires no placement options. Same-size restoration continues
to demand original package placement by default. Growth is not implemented.

Native evidence (2026-12-06): the original-lineage LBP restoration on the
256.64 GB Samsung target was recognized, transferred back to internal storage,
and launched successfully, including relocation of six empty PS5 support
directories. The operator confirmed that actual modulo package extent
relocation occurred from source CG134; with 74 groups the implemented
policy maps this to CG60. The exact extent type, length, addresses and total
remap count have not been independently recovered. Collision-driven CG
advancement, added subsequently, still requires separate native validation.
Native acceptance must not be inferred from Linux readback.

## Native validation and interpretation (2026-12-06)

| Scenario | Native result |
|---|---|
| QZ1: original lineage, exact PS4 identity and placement | LBP recognized, transferred, launched; existing save/gameplay reported |
| QZ2/QZ3: independent lineage, exact package identity and placement | No games recognized |
| Mixed PS4/PS5 original-lineage restoration | Successful |
| 500,107,862,016 → 256,641,603,584 byte original-lineage LBP restore | Recognized, transferred to internal storage and launched |

The last test used a 74-CG destination in place of the original 144-CG
template. The out-of-range CG136 contained six directory inodes belonging
to the empty ps5 support hierarchy. Those directories were recreated inside
the destination; archived PS4 inode identities were preserved, and the
operator reported modulo relocation from CG134. This is evidence that raw
capacity, total CG count, the original identities of these support directories,
and at least the relocated package extent's original absolute address are
not required for acceptance of this installation. It is not evidence that
arbitrary package extent placement is accepted.

### Failed manual PS4 cross-volume experiment

The historical combination `--package-identity-only --allow-cross-volume-identity`
permits a manual research replay of package inode identity requests against
a different filesystem ID, with matching inode geometry. This does not
reconstruct the original volume lineage. QZ2/QZ3 demonstrated that the
resulting PS4 installation was not recognized by the console, even with
exact native package data and indirect-table placement. These flags are
retained as hidden research/compatibility controls, not as a supported PS4
restoration procedure. Use automatic original-lineage template restoration.
The experiment does not independently establish whether package-only
identity replay would succeed within the original lineage.

The independent-lineage failure despite matching package inode records
and physical placement supports an association with volume lineage or
other metadata/state that varies with formatting. The exact binding,
including whether it is inside an encrypted package, accompanying
metadata, or console-side state, has not been determined. No package
checksum or authentication field has been identified or modified.
The separate [on-disk research record](https://github.com/soluwalana/fuse-ufs/blob/research/lbp-restore/docs/ps5-on-disk-research.md)
contains the detailed observations and caveats.

Modulo placement has an operator-reported native success with a genuinely
changed address. The subsequent collision-aware CG advancement policy has
not separately been validated on the console. Preserve original verified archives and treat new
titles, device geometries and firmware combinations as further validation
cases. Full regression execution on the final branch and independent
post-restore capture of the downsized volume have not been established
by the reported console test.
