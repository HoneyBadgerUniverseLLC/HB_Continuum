# v2.5 release-readiness report

**Codename:** The Continuum Singularity
**Status:** foundations in place, release **not** ready, nothing tagged or published.
**Scope of this report:** what was actually built and verified in this change, and
what the remaining v2.5 phases still require.

This report exists because the phase directives asked for honesty about status.
Nothing here should be read as a claim that v2.5 is complete.

## What was delivered in this change

Two slices are described as delivered here: the managed-storage and security
foundations (Phases 1–2, plus parts of 3 and 4), and the workstation/consolidation
work that followed — multi-archive consolidation including execution into a new
archive, the desktop archive manager, opt-in OS credential-store unlock, the
idle-lock countdown, corrected Facebook file classification, and measured
managed-store benchmarks. Every row below names the test file that proves it.

### Managed object storage (Phase 1) — complete

`hb_engine/objects.py` and `hb_engine/objects_crypto.py`, with catalog schema 6
(`objects`, `object_sources`). Architecture in
[ARCHITECTURE_OBJECT_STORE.md](../ARCHITECTURE_OBJECT_STORE.md).

| Acceptance criterion | Evidence |
| --- | --- |
| Identical files stored once per archive | `test_identical_files_are_stored_once_and_both_associations_kept` |
| Several records can reference one object | same test (two associations, one blob) |
| Large files import with bounded memory | `test_large_file_streams_in_bounded_chunks` (3 MiB in 64 KiB chunks, progress monotonic) |
| Moving the archive invalidates nothing | `test_moving_the_archive_preserves_every_reference` (archive renamed, source deleted, object still readable) |
| Interrupted ingestion is recoverable | `test_cancelled_ingestion_leaves_nothing_behind`, `test_interrupted_write_is_recovered` |
| Original sources never altered | `test_put_path_stores_an_exact_copy`, `test_notes_stay_out_of_the_source_records` |
| Traversal / symlink / self-import refused | `test_symlinks_are_refused`, `test_traversal_names_are_refused`, `test_the_managed_store_cannot_preserve_itself`, `test_archive_databases_are_never_preserved_as_objects` |
| Missing / corrupted / orphaned detected | `test_audit_reports_missing_corrupt_and_orphaned` |
| Read-only inspection | `test_audit_and_verify_are_read_only` |
| Disk-space estimation | `test_estimate_counts_files_bytes_and_duplicates` and friends |
| Reference vs Preserve modes | `test_preserve_mode_copies_the_original_before_indexing`, `test_reference_mode_keeps_only_the_external_path` |

### Object encryption and key separation (Phase 2, partial) — complete for objects

| Requirement | Status |
| --- | --- |
| AES-256-GCM authenticated encryption | Implemented, chunked, 1 MiB plaintext records |
| Chunk ordering, object identity, completion authenticated | AAD binds header + object id + record index + terminal flag; `test_reordered_records_are_rejected`, `test_object_identity_is_bound_to_the_ciphertext`, `test_dropping_the_terminal_record_is_detected` |
| No nonce reuse | Random 8-byte prefix per object plus record index; per-object HKDF key |
| No deterministic encryption, no cross-archive dedupe | `test_identical_plaintext_seals_differently_each_time`; dedupe is by hash *inside* the encrypted catalog |
| Password never used as a key directly | scrypt → database key; random content key wrapped with AES-GCM; `test_create_wraps_a_content_key_and_lock_forgets_it` |
| Fail closed on authentication failure | `test_wrong_key_fails_authentication`, `test_altered_tag_fails_authentication`, `test_tampered_wrapped_key_is_rejected` |
| Locked archive refuses object access | `test_locked_encrypted_archive_refuses_to_open_objects` (fails before opening any database) |

End-to-end drill performed locally with a real SQLCipher build: create encrypted
archive → preserve a file → confirm the blob contains no plaintext → `verify`
with the correct password → wrong password refused → `export` restores
byte-identical content.

### Not delivered, and therefore not claimed

| Phase scope | Status |
| --- | --- |
| Preserve mode for EML, attachments and MBOX | Implemented: `Archive.ingest` preserves the complete message and every decoded attachment; MBOX import goes through the same path (`EmailPreservationTests`). |
| Preserve mode for Facebook and other static export trees | Implemented: the whole tree the user names is preserved (JSON, media, opaque files), while indexing still covers only what the importer understands; `preserve.coverage()` reports both numbers (`SocialExportPreservationTests`). |
| Raw `.eml` encrypted | Implemented: encrypted archives write only `raw/<hash>.eml.enc`, bound to the message hash, and every reader goes through `RawStore` (`tests/test_rawstore.py`). |
| Externally referenced files encrypted | **Not implemented**: Reference-mode documents, exports and logs stay outside the boundary. |
| Password change (rekey + rewrap) | Implemented: `dispatch.py change-password` rekeys every SQLCipher database and rewraps the content key; a failure rekeys back to the old key and leaves the descriptor untouched (`PasswordRotationTests`). Preserved objects are never re-encrypted. |
| Inactivity auto-lock (IPC) | Implemented: an unlocked encrypted archive locks itself after `auto_lock_minutes` idle and answers `ARCHIVE_LOCKED` until unlocked; unlock/status/ping are never blocked (`AutoLockTests`). |
| Keyring-consented unlock, desktop lock UI | Implemented: opt-in OS credential-store unlock (`keychain remember|forget|status`, consent required in the API and the UI), opaque account names, plaintext keyring backends refused, remembered password updated on rotation, plus the desktop lock/unlock panel (`tests/test_keyring_unlock.py`). The desktop shows the idle-lock countdown in its status bar, and status polls are passive so polling cannot hold an idle archive open. |
| Archive consolidation: inspection and preview | Implemented: read-only inspection of every source (schema versions, encryption, counts, missing copies, verification) and a plan with cross-source dedupe accounting, name collisions, space estimate and overlap refusal (`tests/test_consolidate.py`). |
| Archive consolidation: execution into a new archive | Implemented: writes a new archive from several sources, re-ingests preserved message copies, re-seals objects under the destination key, copies research material with an explicit id map, keeps same-named dossiers apart, rebuilds both indexes, resumes after interruption, and refuses to switch the active archive (`tests/test_consolidate.py`). |
| Archive-creation wizard | Implemented: the wizard explains Preserve (default) versus Reference and what each encryption option actually covers, and the chosen storage mode is written into the archive so later Preferences shows the real setting (`tests/test_ipc.py`). |
| Unified intake | Implemented in the engine and the desktop Import view: one survey of a mixed selection (files, folders, email, mbox, Facebook export, documents, structured files) reporting source size, additional storage, supported and unsupported formats, preservation versus index coverage, then an import that reports preserved objects, indexed records, duplicates, unindexed-but-preserved entries and errors as **separate** counts (`tests/test_intake.py`, `intake_survey`/`intake_run` IPC). |
| Unified workstation | Partial: a desktop **archive manager** screen reports location, schema versions, lock state, managed versus externally referenced storage by kind, preservation versus index coverage, object integrity and activity, with a cancellable deep re-hash (`tests/test_ipc.py`). The unified import centre, creation wizard and archive manager exist; the desktop migration workflow also exists (`desktop-migration`). |
| Historical-intelligence workflows | Partial: retrieval, citation-checked answers and conversation history already existed; this adds **saved derived research** (question, provider, model, generation time, retrieval scope, records consulted, citations, user corrections kept beside the generated text) and a **deterministic chronology** of dated records with identifiers to cite. Thematic exploration now exists (`thematic-scan`); period comparison, hierarchical synthesis and rediscovery of abandoned projects are still **not implemented**. |
| Packaged v2.5 desktop artefacts | Linux (x86_64/arm64) and Windows x86_64 built in CI; macOS **arm64** CLI and dmg built and smoke-tested locally on macOS 27.3 (not in CI — this account cannot run macOS Actions runners). macOS **x86_64 is not built**. |

Because of these gaps, **no comprehensive-archive-encryption claim is made**.
`docs/SECURITY_MODEL.md` says plainly that external references, exports and
preferences remain outside the boundary.

## Verification performed

- 706 Python tests pass on 3.12 with `cryptography` and `sqlcipher3` present
  (1 skipped); previously 24 skipped without the optional bindings.
- `mypy` clean over 47 files.
- `scripts/check_doc_fidelity.py`: 30/30 release-note claims.
- Local CLI drill on a real encrypted archive (above), plus plaintext
  Reference/Preserve behaviour.

## Unresolved issues and risks

1. **Preserve coverage is partial.** The UI must not imply that Preserve mode
   protects material the importers do not yet route through the store.
2. **Encryption coverage is partial.** Databases, preserved objects and the
   `raw/` message store are encrypted; exports, staging, preferences and
   Reference-mode external files are not.
3. **No independent audit.** The crypto is standard-library-plus-`cryptography`
   AES-GCM used conventionally, with tests for the failure modes, but it has not
   been reviewed by anyone else.
4. **Metadata exposure.** Blob sizes, counts and timing are visible on disk even
   when content is sealed.
5. **Benchmarks cover two shapes, not the whole product.** `docs/BENCHMARKS.md`
   records measured ingest, search and timeline figures at 10k and 100k
   messages, and measured managed-store figures at 512 MiB plaintext and sealed.
   1,000,000-record runs, multi-gigabyte payloads, network volumes and encrypted
   APFS volumes have **not** been measured, and no numbers are claimed for them.

## Recommended next actions, in order

1. The remaining historical-intelligence workflows: period comparison, evolution of
   ideas, rediscovery of abandoned projects and hierarchical synthesis over the
   chronology and thematic scan that now exist.
2. Separate authored posts from shared material and system-generated records in
   the Facebook importer. The over-broad filename and shape heuristics are fixed
   (`facebook-classification`); the authored-versus-shared distinction is still
   **not implemented**, so a reshared link and an original status both arrive as
   `post`.
3. Benchmarks beyond what `docs/BENCHMARKS.md` already records (1M records,
   multi-gigabyte payloads, network and encrypted volumes), plus a macOS
   x86_64 build and a clean-machine qualification pass on every platform.
