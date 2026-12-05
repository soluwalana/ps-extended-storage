# BGFT transfer finalization

SG2/SG14 retained Magicka's BGFT task after payload removal; SG3/SG15
produced duplicate-title prompts. SH1 reproduced the prompt with only
the recovered task reintroduced (user-reported native result). A fast
SSD-to-SSD transfer racing the asynchronous cleanup worker is the
leading hypothesis, not a demonstrated scheduler mechanism.

The invariant is independent of timing: after verified completion of
a move, do not leave the completed title's obsolete transfer task on
the source SonyUFS filesystem. Keep valid tasks for other titles.
Keep original bytes as off-volume evidence.

## CLI

The default is a plan only, against an exact managed mount (root needed
for the mount manager). Explicitly name completed titles; the tool
does not infer completion from file size or elapsed time.

```sh
sudo .venv/bin/psstorage bgft-cleanup --source /mnt/ps5 CUSA02421
```

Only after the destination copy has been independently verified and
flushed, and the source payload removed, on a disposable RW image:

```sh
sudo .venv/bin/psstorage bgft-cleanup --source /mnt/ps5 CUSA02421 \
    --apply --destination-verified \
    --evidence-dir /mnt/devdrive/bgft-cleanup-magicka
```

The evidence directory must be new, with an existing parent on separate
host storage. Original PDB bytes and manifest hashes/attributes are
durably archived before mutation. The task pair must have agreeing
title/content IDs. Existing application, patch, DLC or appmeta files
block cleanup; empty directories are permitted. No packages or license
records are modified.

The only supported reference rewrite is the observed PS4 PlayGo
SG13 -> SG14 transformation: remove one exact 0xf431a field pointing
at the obsolete task from a surviving installed title's version-1 PDB,
preserving order and all other bytes and recomputing CRC32C. References
are flushed before task removal. Unknown layouts, malformed checksums,
ambiguous associations, symlinks, unexpected task files and unsupported
reference locations abort preflight. This is deliberately not a blanket
deletion of /user/bgft/task. No tasks are fabricated.

## Transfer integration

`psstorage.bgft.finalize_transfer` is the reusable postcondition for a
future move implementation. Its caller must have exclusive offline
access, durably verified the destination, and removed the source
payload. Pass a filesystem flush callback that raises on failure.
Do not call it for a copy-only backup of an installed title; preserve
valid installed-title tasks and archival bytes separately. Do not
blindly replay stale tasks during restore.

The feature branch did not yet contain title backup/restore commands
when this component was added. This commit implements the finalizer
and independent command, not the entire backup/restore handoff.
The command cannot verify a destination on the console; the flag is
an explicit operator assertion, not a license or payload check.

The existing RW mount restriction remains in effect. Any mutation
failure invalidates the disposable clone pending inspection; evidence
is retained. Standard and Sony allocation consistency remain the Rust
driver's responsibility. Native validation is still needed. In
particular, the known PDB rewrite is not a claim that every possible
shared task association is understood.
