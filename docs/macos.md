# macOS port: initial read-only image path

The existing Linux manager uses dm-crypt, loop devices, /proc and Linux
mount IDs. Do not emulate them with unverified shell substitutions.
The initial Darwin branch supports raw disk geometry/read access and
portable export of the decrypted image, reusing the existing validated
header and sector decoder. Managed mounts remain disabled on Darwin.

Install the Python package and build fuse-ufs from its feature/macos-fuse
branch on a Mac with macFUSE installed. Start with a captured image:

```sh
psstorage info encrypted.img
psstorage export-image encrypted.img decrypted.img
mkdir -p "$HOME/sony-ufs"
fuse-ufs --profile ps5 -f -o ro,nodev,nosuid,noexec decrypted.img "$HOME/sony-ufs"
```

The export is a full logical image, may consume the entire disk capacity,
and contains decrypted data. Choose a private directory with sufficient
space. An interrupted export leaves a partial output; remove it before
retrying. For a physical device use an offline disk identified by diskutil
list, with appropriate permissions; raw disk access still needs hardware
validation. Do not use the export as a replacement encrypted Sony disk.

## Next steps

- Replace dm-crypt with a random-access encrypted backing provider shared
  with the Rust driver; avoid full-volume staging.
- Keep the Linux manager unchanged; implement Darwin mount identity,
  exclusive disk ownership, lifecycle and durable flush separately.
- Preserve Sony accounting and clean-shutdown acknowledgement before
  any physical writable mount. Validate using disposable clones first.
- Verify title archive parity and PS5 acceptance after native macOS
  read/write operations. FSKit is a separate validation target.

This branch is not yet a direct encrypted macFUSE mount implementation.
