# Security model and threat boundaries

HB Continuum is a local-first hobby FOSS application. This document describes
what the current encryption work protects, what it does not protect, and the
limits that remain while an archive is unlocked or the host is compromised.

It is not a security certification.

## Assets

- Email databases, full-text indexes, provenance and import history.
- Catalog records for Facebook exports and imported documents.
- Research workspaces, collections, journals, saved queries and conversations.
- Preserved message copies under `raw/` (sealed when the archive is encrypted).
- External documents referenced by path.
- Attachments and extracted document text.
- Preferences, schedules and synchronization configuration.
- Backups, exports, reports and model-related derived text.
- Archive passwords and derived keys.

## Protections implemented

- New archives can be created with SQLCipher-encrypted
  `archive.sqlite3`, `research.sqlite3` and `catalog.sqlite3`.
- Existing plaintext archives can be explicitly migrated to a separate
  encrypted destination. The original is never deleted automatically.
- Passwords are prompted for, never accepted as command-line arguments, and
  are never written to preferences, logs, Git or ordinary files.
- Passwords derive a 32-byte key with scrypt and a random salt. Only the public
  salt and KDF parameters are stored.
- Keys are held only in process memory. Explicit locking clears the in-memory
  key. The desktop lock action is refused while background jobs are active.
- Encrypted backups keep database files encrypted; restore does not silently
  create plaintext databases.
- **Preserved objects** (`objects/`) are sealed with chunked AES-256-GCM under a
  per-archive content key: header and per-record AAD bind object id, chunk order
  and completion, so tampering and truncation are detected. See
  `docs/ARCHITECTURE_OBJECT_STORE.md`.
- The content key is random per archive, wrapped under the password-derived
  database key with AES-256-GCM and domain-separated AAD. Changing the password
  rewraps it; preserved objects are never re-encrypted and no key is derived
  from a password directly.
- Complete messages and their attachments are preserved as sealed objects in
  Preserve mode.
- **The raw message store is sealed too.** An encrypted archive writes
  `raw/<hash>.eml.enc` (chunked AES-256-GCM, bound to the message hash) and no
  plaintext `.eml` at all; every reader goes through `rawstore.RawStore`, which
  refuses to return bytes until the archive is unlocked.
- **Externally referenced material stays plaintext.** Documents imported by path
  in Reference mode, exports written outside the archive, preferences,
  schedules, logs and the MCP audit log remain readable with filesystem access.
  Full-disk or encrypted-container protection is recommended for them. Archive
  encryption is therefore **comprehensive for managed content, not for files the
  user chose to leave outside the archive**.
- SQLite temporary storage for encrypted connections is memory-backed, and
  SQLCipher memory security is enabled.
- Scheduled synchronization defers instead of bypassing a locked encrypted
  archive. It does not attempt to obtain the archive password.
- No telemetry, advertising or mandatory cloud account is built in.
- Model inference is optional, local and loopback-only; evidence is treated as
  untrusted data and model output cannot modify the archive.

## What is not protected

### Plaintext files outside the databases

External documents imported by path (Reference mode), files exported from the
archive,
preferences, schedule files, configuration, exports, reports, collection
manifests, conversation JSON and plaintext backups remain readable by anyone
with filesystem access. Database encryption does not protect them, and neither
does object encryption until those files are routed through the managed store.

### The content key is not a per-object password

Objects in one archive share a wrapped content key, and each object derives its
own key from it. Anyone who can unwrap that key can read every preserved object
in that archive; there is no per-object re-authentication.

### Metadata outside the ciphertext

Preserved blobs are named by a random id, so a filename does not reveal content.
The size of a blob, the number of blobs and the modification times still reveal
that *something* was preserved and roughly how large it is. The catalog
(`catalog.sqlite3`) holds hashes, filenames and provenance, which is why it is
itself encrypted in an encrypted archive.

### Status is readable while locked

The archive manager screen answers with `archive_manager` even after the
inactivity lock, because it reports only what an attacker with the filesystem
already knows: the folder path, whether the archive is encrypted, how many
managed objects exist and their total stored size. It returns zero for every
content count while locked and never decrypts a record or an object.

### Locking is cooperative

Locking clears the in-memory keys and refuses new work; it cannot revoke copies
another process already made, close a file descriptor someone else holds, or
erase a page the operating system still has in swap. The inactivity lock is a
convenience, not a security boundary against malware already running as the user.

### Locking surfaces

- `dispatch.py` prompts for the password per command; nothing is cached between
  processes.
- The desktop IPC server honours `auto_lock_minutes`: an idle unlocked archive
  locks itself and answers `ARCHIVE_LOCKED` until it is unlocked again.
  `encryption_unlock`, `encryption_status`, `archive_status`, `ping` and
  `shutdown` are never blocked, so the UI can always offer the unlock field.
- The MCP server refuses an encrypted archive outright. It has no unlock flow
  and never decrypts, so it cannot become a way around the lock.

### What has not been audited

There has been no independent security audit. The object store, its
authentication guarantees and the content-key lifecycle are covered by the
automated tests named in `docs/ARCHITECTURE_OBJECT_STORE.md` and
`tests/test_objects_crypto.py`, which is evidence that the code behaves as
described — not evidence that the design is free of flaws.

### While the archive is unlocked

When the archive is unlocked, the derived key and opened database pages exist
in process memory. Any code or user that can read the process, inspect memory,
attach a debugger, log keystrokes or access the mounted files can read the
archive. Locking only helps after it succeeds; it cannot erase copies already
made by another process.

### Compromised host

Encryption at rest does not defend against a compromised operating system,
malware running as the user, memory scraping, keyloggers, screen capture,
malicious extensions, or an attacker who can read the unlocked process. It also
does not protect against a compromised backup, a plaintext legacy copy, or a
filesystem snapshot made while the archive was plaintext.

### Passwords

There is no password recovery, reset, key rotation or multi-user access control.
A weak password can be attacked offline against a copied encrypted database.
If the password is lost, the encrypted destination cannot be opened by the
application; the original plaintext archive and any plaintext backup are the
recovery path.

### Backups and old copies

Encrypted archive backups reuse the archive key and keep database files
encrypted. Sealed message copies inside a snapshot stay sealed; configuration,
preferences and reports in a snapshot are copied as they are and remain
plaintext. Older backups, filesystem snapshots and exported `.eml` files may
still contain plaintext data after migration. The application never deletes
them automatically.

### Local AI

Ollama inference is optional and loopback-only. Evidence sent to a local Ollama
process is outside the database encryption boundary while the request is in
memory. The project does not add transport encryption to loopback HTTP. Model
files and any provider-side data are outside this project's control.

### Logs and errors

The application does not intentionally log passwords or keys. Error messages
may include filesystem paths, record identifiers or type names. Do not enable
debugging or memory-dump tools on an unlocked archive unless you accept that
risk.

## Temporary files and staging

- Encrypted database connections use `temp_store=MEMORY`.
- Migration uses hidden staging directories; encrypted database copies and
  plaintext raw/config files exist there until publication or cleanup.
- Import and backup operations use temporary paths that are removed on normal
  completion. An abrupt process termination can leave a temporary directory
  behind; inspect and remove it deliberately.
- A plaintext backup is a deliberate copy of plaintext data.

## macOS encrypted volume guidance

For external documents, exports and other files you keep outside the archive,
prefer an independently encrypted APFS volume or disk image rather than a
custom application-level file format.

Using Disk Utility:

1. Choose **File → New Image → Blank Image**.
2. Select **APFS** and **256-bit AES encryption**.
3. Choose a sparse bundle or disk image size large enough for the archive,
   raw EML files, external documents and backups.
4. Mount the image and create/keep the HB Continuum archive inside the mounted
   volume, for example `/Volumes/HB Continuum/archive`.
5. Eject the volume when finished. The archive password and the volume password
   are separate secrets.

Command-line equivalent:

```sh
hdiutil create -type SPARSE -fs APFS -encryption AES-256 \
  -size 20g -volname "HB Continuum" ~/HB-Continuum.sparseimage
hdiutil attach ~/HB-Continuum.sparseimage
# Create and use the archive under /Volumes/HB Continuum/
hdiutil detach "/Volumes/HB Continuum"
```

The application does not create or manage this volume. APFS encryption is an
operating-system feature, not a custom HB Continuum format.

## Recommendations

- Use a long, unique archive password and an encrypted APFS volume for raw
  files and external documents.
- Keep encrypted database backups and plaintext backups separate; label
  plaintext copies clearly.
- Lock the archive when leaving the workstation and rely on full-disk
  encryption for the host.
- Treat exports, reports, manifests, conversation JSON and backups as sensitive.
- Do not use HB Continuum as the sole copy of irreplaceable evidence.
