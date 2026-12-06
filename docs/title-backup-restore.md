# Title backup and restore (experimental)

Implemented file-level title discovery and directory archives. Commands use
exact managed mounts, and require root when accessing those mounts. Verify
works independently on host archives without root or console access.

```sh
sudo .venv/bin/psstorage list --source /mnt/ps5
sudo .venv/bin/psstorage backup --source /mnt/ps5 --output /mnt/devdrive/ps5-backups --all
sudo .venv/bin/psstorage backup --source /mnt/ps5 --output /mnt/devdrive/ps5-backups CUSA02421
.venv/bin/psstorage verify --source /mnt/devdrive/ps5-backups
.venv/bin/psstorage verify --source /mnt/devdrive/ps5-backups/CUSA02421
```

Backup is copy-only. Source should be mounted read-only; if a writable
source is used it must be offline and exclusive. Do not use the console
or another writer during operations. Archives are published from
TITLE.partial only after full archive readback and manifest verification.
Backup hashes source bytes while copying, fsyncs each staged file, then
hashes each destination file once during mandatory archive verification.
There is no redundant immediate destination readback on backup. Existing
archives are never overwritten. Journaled incomplete staging directories can
be continued with `--resume`; unjournaled partial stages must be moved aside.
All output is JSON; restore progress is on stderr.

SF1 confirms both PS4 and PS5 application paths, PS4 PlayGo content-ID
directories, system-side PlayGo and system_data/priv/appmeta disc
metadata. Include observed title-scoped application, patch, DLC,
appmeta and PlayGo trees in both namespaces. Unassociated entries are
reported, not silently associated. The DLC layout is supported when
title IDs/content IDs appear directly under the known roots, not
claimed exhaustive for all titles. Human-readable names may be absent.
File bytes, original relative paths, ownership, permissions, timestamps,
xattrs when available, and intra-title hardlink relationships are in the
manifest. Directory staging does not require host ownership to match the
Sony volume. Unsupported xattr reads are recorded as null. Cross-title
hardlinks are not reconstructed. Package authenticity is not verified.

## Restore

Use a separate disposable writable image, explicitly selecting the
PS5 profile with the research driver:

```sh
sudo --preserve-env=PS_DRIVE_KEY .venv/bin/psstorage mount \
    /mnt/devdrive/ps5-restore.img /mnt/ps5 --rw --profile ps5 \
    --fuse-bin /path/to/fuse-ufs-bin
sudo .venv/bin/psstorage restore --source /mnt/devdrive/ps5-backups \
    --output /mnt/ps5 CUSA02421 --dry-run
sudo .venv/bin/psstorage restore --source /mnt/devdrive/ps5-backups \
    --output /mnt/ps5 CUSA02421
sudo .venv/bin/psstorage umount /mnt/ps5
```

Omit title IDs to restore all archives. A direct TITLE archive path
also works. Preflight validates manifest structure, inventory, file sizes,
small parsed metadata hashes and semantics, destination conflicts and
conservative space/inode requirements. Large payloads are not hashed in
preflight. Each copied file is streamed once, compared against its archived
SHA-256, and fsynced. PDBs are never rewritten by restore.
Writes use exclusive file creation and
package-first ordering. By default no destination payload readback is done;
use `restore --readback` for one additional post-flush destination hash pass.
Streaming verification detects corrupt source bytes during copying but does
not independently prove destination contents. Use `verify` to audit the
complete archive, including evidence and redundant hardlink copies not used
by restore. A dry-run is structural preflight, not a full hash verification.
On failure discard or inspect the clone; no automatic rollback.
Do not restore onto physical media directly. Run independent raw
metadata verification after unmount before any native testing.

### BGFT policy

Archive and restore original BGFT task PDBs and PlayGo files without
alteration by default. `--preserve-bgft` is an explicit alias for the
default. `--sanitize-bgft` reads field 0xf431a in Magicka
(CUSA02421) PlayGo d0/d1 PDBs and resolves each canonical
/mnt/ext0/user/bgft/task/<id> reference to its archived task.
It omits only complete referenced d0/d1 pairs whose records both identify
Magicka, plus the corresponding now-empty task directory. Task IDs
and byte hashes are not hard-coded; all archive hashes still undergo
integrity checks. Unreferenced tasks and other titles' tasks are preserved.
No PlayGo references are stripped, no CRCs recomputed, and no unrelated
task is removed. Existing destination task conflicts still block restore.
The policy is bound to the restore journal; old blanket-sanitization
journals cannot be resumed with the new policy. The separate
bgft-cleanup finalizer remains for completed moves, not copy-only backup.
Native recognition remains an experimental validation requirement.

Sony allocation accounting and durable unmount are the Rust driver's
responsibility. This Python implementation does not write raw inode 3
or superblocks. Native acceptance is not established by file-level
verification. Automated physical restore and exhaustive DLC association are deferred. Do not claim successful native compatibility
until the driver and console validation are completed.

## Sparse split ranges and recovery

PS5 package JSON may describe disjoint logical ranges within the original
package, as observed in PPSA03208 (14 pieces, 10,268,901,376 bytes of gaps).
Validate nonoverlap, bounds, unique local filenames and actual piece sizes;
never synthesize omitted bytes. PS4 consolidated package checks remain strict.
Package inventory checks run in preflight for every selected title.

`backup --resume` verifies existing published archives and complete staging
manifests against the source inventory and every source/archive SHA-256,
then publishes verified complete stages and copies missing titles. This avoids
recopying a completed stage rejected by an earlier validator. Incomplete
stages without a manifest still require manual recovery or relocation;
journaled stages without a manifest now support partial-file resume. Dry-run
reports reuse candidates without hashing their full payloads.

## Transfer progress

Backup, resume, verify and restore emit timestamped progress lines to stderr
by default. Stdout remains the final machine-readable JSON. Progress identifies
preflight, title number, filename, copy, readback, verification, flush and
publication phases. Long file transfers report bytes, percent, average MiB/s
and approximate phase ETA every two seconds while chunks are advancing. Phase
bytes count actual logical I/O passes (copy + readback counts twice), whereas
published library bytes count each title once. Use `--verbose` for every small
file, or `--quiet` for no progress. A stalled read or fsync cannot produce a
chunk update; the preceding phase/file message identifies the operation.

## Concurrent operations

List, backup and dry-run BGFT inspection acquire shared leases on their
canonical mountpoints. Restore, applied BGFT cleanup, mount and unmount
take exclusive leases on the affected mountpoint. Unrelated mounts may
operate independently. The global registry lock is used briefly to check
source conflicts and reserve a record, allocate loop devices, or snapshot
status. Reservations are published before device inspection and startup;
an in-progress record blocks conflicting writable aliases. Status may
observe an in-progress mount or teardown. Backup additionally serializes
writers to the same canonical output directory.

Lock ordering: mountpoint lease before registry or archive-output lock.
Never unlink lock files. Mountpoint leases survive unmount/remount.
These are cooperative locks for managed commands, not protection against
external raw writes, manual unmounts or older psstorage processes.
Before switching to this lock protocol, finish or stop all running
psstorage commands using older code; existing idle managed mounts do
not need remounting. Do not mix old and new command versions.

### Library index schema 2

`library.json` now maps display names to sorted lists of title IDs,
sorted case-insensitively by name. Duplicate names retain all IDs;
missing/blank display names use the ID as fallback. Individual title
manifests retain schema 1. Published manifests are the authoritative
source for the advisory index; partial directories are excluded.

On `backup --resume`, if a schema-1 list index exists and every selected
title is already published, compare the current source inventory with
the existing manifests and atomically migrate only the index. This
one-time migration returns `index-updated` and `not-repeated`; it does
not copy or hash package payloads or claim fresh verification. Normal
resume on schema-2 libraries, new copies, or complete partial stages
still verifies hashes. Use `verify` for a fresh archival integrity check.


## Durable transfer checkpoints

New backup and restore operations automatically journal progress. Default
interval is 256 MiB; change with `--checkpoint-mib N`. Resume using the same
command with `--resume`. Backup journals live beside TITLE.partial as
TITLE.partial.json. Restore journals live beside the raw backing image
as IMAGE.psstorage-restore.json, not on SonyUFS or in /run. The journal
is bound to the source inventory/manifests and backing identity.
A checkpoint is saved atomically only after file fsync and directory or
managed-volume synchronization. A durable creation intent precedes
creation of each file. Completed files reuse the recorded SHA-256 and
inode/size under the exclusive offline storage assumption; optional
destination readback remains available. A resumed partial file rehashes
both source and destination prefixes, compares the saved prefix digest,
discards any uncommitted suffix, then writes only the remaining bytes.
The journal is retained on interruption and removed only after successful
archive publication or restore final flush/attribute checks.

Restore must use the same disposable image, not a replacement clone. A
clean remount must pass the driver's existing mount audit; a dirty image
is not repaired or made writable by resume. Do not attach a partially
restored image to the console. No adoption of old unjournaled partial
files. A failed stream hash leaves a resumable journal but the source
must be corrected before retrying; mismatched durable prefixes are rejected
rather than silently rewritten. Completed backup archives continue to
receive full verification on ordinary resume. Backup publication still
performs the mandatory archive hash pass.


### Experimental allocator comparison

Use `psstorage mount SOURCE TARGET --rw --profile ps5 --allocator sony` for the experimental PS4/PS5 package placement policy. Omitting the allocator or selecting `--allocator default` retains the existing policy. Both preserve native inode and directory metadata. Sony mode prefers entirely free, aligned 128 MiB payload regions, continues from the preceding logical payload block, and prefers the first indirect root's cylinder group for tables. It falls back when the preferred space is exhausted. No whole-region preallocation or reservation is made. For PS5 payloads of at least 128 MiB, restore sends a session-only allocation hint before copying. The experimental traversal prefers the same region index across CGs, with stride 4 for 74 CGs, stride 10 for 144 CGs, and sequential CG traversal for other geometries. All CGs remain reachable; the observed strides are not a decoded general formula. Small PS5 split-package descriptors keep ordinary placement. Indirect-table locality is also preferred for hinted files, as an experiment. Compare identical verified archives on separate copies of the same clean baseline; measure native transfer speed and extent maps after restore. This is an experimental policy, not a guarantee of native compatibility.


### Managed shutdown

Writable mounts require the updated foreground FUSE3 driver. The manager records the driver's PID and Linux start identity, unmounts normally, waits up to 300 seconds for the original process to exit, and requires the driver's per-mount clean shutdown acknowledgement before closing dm-crypt. A missing acknowledgement or timeout leaves the recovery record and mapping intact; inspect the driver log. Read-only mounts wait for process exit without requiring the acknowledgement. Existing records made by older managers lack this handshake and retain legacy cleanup behavior.


### Native modification revision and optional BGFT preservation

New managed backups use `user.psstorage.inode-v2`, which appends the native 64-bit `modrev` to the original 40-byte metadata. PS4 package restores require v2; re-extract from the original Sony-written source, or use verified `backup --resume` enrichment if the original inventory and bytes match. Generation numbers and block pointers are not copied. Restore preserves BGFT task pairs and original PlayGo PDB bytes by default. `--sanitize-bgft` is limited to Magicka's referenced, Magicka-owned task pairs as described above. Task ID conflicts are rejected, not remapped or overwritten. The option is bound to the resume journal. It does not synthesize missing task data or copy tasks absent from the selected archives. Native validation is required.
