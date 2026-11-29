# Managed object storage

Phase 1 of the v2.5 *Continuum Singularity* line. This document describes the
storage layer that everything else in v2.5 builds on: how an archive keeps its
own copy of the material it is responsible for, and what it guarantees.

## Two storage modes

An archive chooses one mode. It is a preference (`storage_mode`), recorded per
archive, and the wizard and CLI expose it.

| Mode | What happens | Consequence |
| --- | --- | --- |
| **Reference** | The file is indexed where it lives; only its path is recorded. | The archive breaks if the source moves, is renamed, or is deleted. This was the only behaviour before v2.5. |
| **Preserve** | The bytes are copied into the archive first, then indexed. | Retrieval depends only on the archive. The original file is never modified and never needed again. **Recommended**, and the default. |

Preserve mode is the default for new archives. Switching an existing archive to
Preserve does not retroactively copy old references; they keep working exactly
as before, and new imports are preserved. `dispatch.py objects estimate` shows
what a backfill would cost.

## What is stored, and where

```
<archive>/
  catalog.sqlite3          objects + object_sources tables, plus the record catalog
  objects/
    .staging/              in-progress writes; never referenced by any row
    ab/cd/<object-id>      one published blob per distinct content
```

The catalogue lives in `catalog.sqlite3` — the existing source-independent
metadata database — rather than in a new database, because objects and records
are queried together and SQLite already gives transactional publication.

### `objects` — one row per physical blob

| Column | Meaning |
| --- | --- |
| `object_id` | 64-hex archive-local identifier. Random for new objects, so the physical name reveals nothing about the content or the source path. |
| `content_hash` | SHA-256 of the plaintext. `UNIQUE`, which is what makes physical deduplication sound. |
| `size` / `stored_size` | Plaintext bytes and bytes on disk (they differ once encryption is on). |
| `mime`, `codec` | Detected MIME type and the storage codec that wrote the blob. |
| `nonce_prefix`, `salt` | Public encryption parameters for the sealed codec. |
| `created_at`, `last_verified_at` | When it was preserved, and the last *explicit* verification. |

### `object_sources` — one row per logical association

| Column | Meaning |
| --- | --- |
| `object_id` | The blob this association points at. |
| `original_name`, `original_path` | The filename and the path *as observed*. Neither is ever used to read the object back. |
| `mime`, `kind` | MIME type and category (`email`, `attachment`, `document`, `media`, `export`, `calendar`, `contacts`, `log`, `other`). |
| `origin`, `source_type`, `record_id` | Which importer created it and, optionally, the catalog record it belongs to. |
| `metadata_json`, `preserved_at` | Free-form source metadata (account, folder, revision key…) and the timestamp. |

Separating the two tables is what lets identical bytes be stored once while
every historical association survives: one photograph attached to a dozen
messages is one blob and a dozen rows.

## Ingestion

```
validate source ─▶ stream: hash + write to .staging/.part-* ─▶ fsync
      ─▶ publish: os.replace into ab/cd/<id> ─▶ fsync directory
      ─▶ INSERT objects ─▶ INSERT object_sources
```

1. **Validation.** Symbolic links, non-regular files, `..` components, the
   managed store itself, and the archive's own databases and metadata files are
   refused. A per-object byte limit and a free-space pre-check run before any
   bytes are written.
2. **Streaming.** The file is read and written in `chunk_size` blocks (1 MiB by
   default). Memory use is bounded by the chunk size, not the file size: a 40 GB
   video costs the same as a 1 MB note.
3. **Atomic publication.** The staged file is `fsync`ed, then `os.replace`d into
   place on the same filesystem, then the directory is `fsync`ed. A blob name is
   either absent or complete; there is no state in which a reader can observe a
   half-written object.
4. **Deduplication.** The content hash decides. If the archive already holds
   those bytes, the staged copy is deleted and only an association row is added.
   The check happens after hashing because the hash *is* the identity; the cost
   is reading a duplicate once, and the alternative (trusting a filename) is not
   worth the risk.
5. **Crash safety.** Every step is idempotent. A crash before publication
   leaves a staging file; after publication but before the row insert it leaves
   an unreferenced blob. Both are found by `audit` and removed by `recover`.

## Retrieval

`ObjectStore.open(object_id)` returns a file-like reader that streams plaintext
in chunks. Nothing is materialised in full, and nothing is written to a
temporary file. `export(object_id, destination)` streams to a caller-chosen path
and verifies the digest before returning.

Retrieval never consults `original_path`. That is the whole point of Preserve
mode: the original can be deleted, the drive unmounted, or the archive moved to
another machine, and the object still resolves.

## Integrity

| Operation | Writes? | What it does |
| --- | --- | --- |
| `verify(object_id)` | No | Recomputes the plaintext digest, compares it to the recorded hash, the recorded size and the stored size. |
| `audit(deep=True)` | No | Every object: missing, corrupt, and additionally every blob on disk with no row (orphaned) and every staging leftover. |
| `recover()` | Yes, explicit | Deletes staging leftovers. |
| `recover(prune_orphans=True)` | Yes, explicit | Also deletes unreferenced blobs. |
| `mark_verified` via `verify(record=True)` | Yes, explicit | Writes `last_verified_at`. |

Acceptance at v2.5: identical files are stored once per archive; several records
can point at one object; files are imported with bounded memory; moving the
archive invalidates nothing; interrupted ingestion is recoverable; original
sources are never modified. Each of these has a test in
`tests/test_objects.py`.

## Encryption

The same ingestion and retrieval code runs for plaintext and encrypted archives;
only the codec differs. `codec_for(root)` returns the copy codec for a plaintext
archive and the sealed codec for an encrypted one, and raises `ObjectLocked`
when an encrypted archive is locked — before any database is opened, so
ciphertext is never handed to SQLite.

The sealed codec (`objects_crypto.py`) is chunked AES-256-GCM:

```
header:  "HBCO1" | version | chunk size | nonce prefix (8) | salt (16)
record*: u32 length | AES-256-GCM(plaintext chunk) + 16-byte tag
last:    terminal record whose plaintext is {size, chunks, sha256}
```

- **Keys.** Each object gets its own key: HKDF-SHA256(archive content key, random
  16-byte salt, info `hb-continuum/object/v1`).
- **Nonces.** 8 random bytes per object plus the 4-byte record index. No nonce is
  reused within an object, and two objects never share a key, so a repeat across
  objects is not a repeat under one key.
- **Authenticated data.** The header, the object id, the record index and the
  terminal flag are all in the AAD. Chunk reordering, removal, duplication,
  substitution from another object, header edits and truncation all fail
  authentication.
- **No determinism.** Identical plaintext seals to different ciphertext every
  time, so the store leaks nothing by comparison and supports no cross-archive
  deduplication. Deduplication by content hash happens *inside* the encrypted
  catalog, not on disk.

The archive content key itself is wrapped with AES-256-GCM under the
password-derived database key (see `docs/SECURITY_MODEL.md`), which is what makes
a password change a rekey plus a rewrap instead of a re-encryption of every
object.

## Estimation and reporting

`estimate(paths)` walks the inputs without following symlinks and reports files,
total bytes, duplicates already in the archive, additional bytes, free space and
whether the import fits. `--shallow` skips hashing and reports the worst case.
`status()` reports object count, plaintext and stored bytes, association count
and a breakdown by kind — which is how "preserved" and "indexed" are kept
distinct: an object can exist with no record (preserved, not indexed) and a
record can exist with no object (Reference mode, or a preservation failure that
is reported in the import result).

## Limits and what is not done yet

- Preserve mode is wired into document import, email ingestion (complete
  message plus every decoded attachment, including MBOX imports), static export
  trees (Facebook and anything else the user points at, including media and
  unsupported files) and the `objects` CLI.
- A plaintext archive keeps `raw/<hash>.eml`; an encrypted archive keeps
  `raw/<hash>.eml.enc` sealed with the same chunked AEAD and bound to the
  message hash, and never writes a plaintext copy. All readers go through
  `hb_engine/rawstore.py`. See `docs/SECURITY_MODEL.md` for what remains
  outside the boundary (externally referenced files, exports, logs).
- Deduplication is per archive by design. There is no cross-archive index and no
  convergent encryption.
- No garbage collection of superseded *associations*: pruning is limited to
  orphaned blobs and requires an explicit request.
