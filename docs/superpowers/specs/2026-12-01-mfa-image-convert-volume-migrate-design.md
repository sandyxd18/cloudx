# Image conversion on upload, TOTP login, online migration of attached volumes: design

Date: 2026-12-01. Approved by Sandy in the conversation of the same day (all three, the limits of D, and "the TOTP secret must be kept in key-manager").
One branch, three items, one commit series each: F, then E, then D (the most risky last).

## F. Convert an image to raw at upload (Image)

**Why.** An image is stored as uploaded and only checked with `qemu-img info`. Ceph and LVM boot volumes are converted to raw
(`qemu-img convert -O raw`) every time a server boots from it. Converting once, at upload, removes that work from each boot.

**Design.**
- `POST /images` and `POST /images/import-path` take an optional `convert_to` (only `raw` is accepted, anything else is 400).
- After the file is saved and inspected (file backend only, like `_inspect`), `qemu-img convert -f <disk_format> -O raw` writes
  the raw file next to it, the original is removed, and the row gets `disk_format=raw`, the new `size`, `checksum`,
  `os_hash_value` and the same `virtual_size`. A failed conversion removes the upload and answers 502 (like a failed upload).
- An image that is already raw is left alone. With the MinIO backend (`_inspect` does not run there) `convert_to` is a 400, not
  a silent skip.
- CLI: `cloudx image create ... --convert-to raw`. Dashboard: not in this change.

**Not.** Always converting, converting in the background (a `converting` status), other target formats.

## E. TOTP second factor (Identity)

**Why.** Login is a password only.

**Design.**
- A user opts in. `POST /auth/mfa/totp` (a logged-in user, for themself) creates a pending secret: 256 random bits as a
  key-manager secret (`/internal/secrets`), the TOTP key is its first 20 bytes. The answer has the base32 secret and an `otpauth://` URI.
  The id of the key-manager secret is stored on the user row (`mfa_secret_id`, `mfa_enabled` false).
- `POST /auth/mfa/totp/confirm {code}` checks one code, sets `mfa_enabled`, and returns 10 recovery codes once (only their
  SHA-256 hashes are stored, one JSON column).
- `DELETE /auth/mfa/totp` (the user, with a current code or a recovery code, or an admin for any user in the admin's domain
  scope) turns it off and deletes the key-manager secret. A password change is not required.
- Login `/auth/tokens`: if the user has `mfa_enabled` and the request has no `totp`, the answer is 401 with
  `{"detail": "mfa_required"}` and a header `X-Cloudx-MFA: required`, and no token. `totp` is a 6-digit code (a window of one
  step each side) or a recovery code (used up). The same step cannot be used twice (`mfa_last_step`). 5 wrong codes in a
  row lock MFA login of that user for 5 minutes (429).
- Not covered by MFA: access keys and application credentials (as in OpenStack). `scope` logins work as before once MFA passed.
- TOTP is RFC 6238: HMAC-SHA1, 30 s, 6 digits, with the standard library only (no new dependency in the packages).
- CLI: `cloudx auth mfa enable|confirm|disable`, and `cloudx` login asks for the code when the answer is `mfa_required`
  (`--totp CODE` skips the prompt). Dashboard: the login page shows a code field after `mfa_required`.

**Not.** A per-domain "MFA required" policy, WebAuthn, SMS.

## D. Online migration of an attached volume (Block Storage + Compute)

**Why.** Migration is cold: the volume must be `available`.

**Design (first slice).**
- `os-migrate_volume` accepts a volume that is `in-use` when it is a data volume (not the server's root), the server is
  `ACTIVE`, and the volume is not encrypted (409 with the reason otherwise). Backends: LVM and Ceph, either way (a different
  backend than the source).
- block-store creates the destination volume (a hidden `<name>-mig` row is not made: the data stays one volume, the worker
  creates the target LV/RBD under a new path) and asks the compute-worker of the server's node to run libvirt `blockCopy`
  (`VIR_DOMAIN_BLOCK_COPY_REUSE_EXT`/`SHALLOW` off, destination described as a raw block or rbd network disk), poll the job
  until it mirrors (`info.cur == info.end`), then pivot (`blockJobAbort(PIVOT)`). When it is done the domain XML points at the
  new disk, block-store moves the `path` and `backend` of the volume and deletes the source LV/RBD.
- Status (as built): the volume is `migrating` while it copies, still attached (`attached_to_server_id` kept), so detach, delete and extend refuse it; it is `in-use` again when done, with `error_message` set when the migration failed. (Planned first as `in-use` plus a `migration_status` field; a status of its own needed no new column and keeps the other actions out.) A failure before the pivot
  aborts the job, deletes the destination and leaves the volume as it was. A failure to delete the source after the pivot is a warning.
- The volume's I/O path to the node must exist for the destination (LVM over iSCSI like live migration, Ceph direct).

**Not.** Root volumes, NFS, encrypted volumes, a stopped server (the cold path covers a detached volume), cancelling a running migration.

## Approaches considered

F: opt-in conversion at upload (chosen) vs always converting vs converting in the image-worker.
E: stdlib TOTP with the secret in key-manager (chosen) vs `pyotp` (a new dependency in every deb) vs the secret in the auth DB (Sandy: key-manager).
D: libvirt `blockCopy` + pivot on the running guest (chosen) vs detach/copy/attach (a downtime the guest sees) vs a QEMU-level mirror outside libvirt.
