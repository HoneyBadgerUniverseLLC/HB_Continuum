# Implementation status — HB Continuum

This file is the single source of truth for what exists in the released source.
It is verified against the `v2.0.0` tag and is checked in CI by
`scripts/check_doc_fidelity.py`, which fails when a release note claims a
capability that is not recorded here.

Exactly three states are used:

- **Implemented** — code and automated tests are in the tagged source.
- **Experimental (flag-gated)** — code is in the tagged source but depends on an
  optional package, an explicit setting, or has no automated coverage. The gate
  is named.
- **Not yet committed** — not present in the tagged source. These are proposals,
  not capabilities.

The historical qualification record, including earlier test runs and review
notes, is kept in [QUALIFICATION_LOG.md](QUALIFICATION_LOG.md). It describes how
the release was qualified, not what it contains.

## Inventory

| Feature | Key | State | Evidence |
| --- | --- | --- | --- |
| Original EML preservation, SHA-256 addressing, deduplication, IMAP provenance, FTS5 index | `email-preservation` | Implemented | `tests/test_dispatch.py` |
| Read-only IMAP ingestion | `imap-sync` | Implemented | `tests/test_dispatch.py` |
| Integrity verification and evidence export | `evidence-verification` | Implemented | `tests/test_dispatch.py` |
| Advanced search: sender/date filters, saved queries | `advanced-search` | Implemented | `tests/test_advanced_search.py`, `tests/test_saved_queries.py` |
| Research overlay: workspaces, tags, collections, journal, relationships, reports | `research-overlay` | Implemented | `tests/test_research.py`, `tests/test_collections.py`, `tests/test_journal.py`, `tests/test_relationships.py`, `tests/test_reporting.py` |
| Catalog database and Facebook JSON ingestion with verification | `catalog-facebook` | Implemented | `tests/test_facebook.py`, `tests/test_sources.py` |
| Document ingestion (text, Markdown, CSV, JSON, with optional PDF/DOCX) | `document-ingestion` | Implemented | `tests/test_documents.py` |
| Bounded MIME extraction and attachment text indexing | `mime-attachments` | Implemented | `tests/test_hardening.py` |
| Unified search across email, catalog and documents (`search-all`) | `unified-search` | Implemented | `tests/test_unified.py` |
| Bounded research conversations with validated citations | `research-conversations` | Implemented | `tests/test_intelligence.py` |
| Merged email and document timeline | `document-timeline` | Implemented | `tests/test_timeline.py` |
| Loopback Ollama summarisation with prompt versioning | `local-ai-summaries` | Implemented | `tests/test_summarize.py` |
| Desktop IPC engine over stdio (`dispatch serve`) | `desktop-ipc-engine` | Implemented | `tests/test_ipc.py` |
| Background search worker with cancellation | `background-search` | Implemented | `tests/test_search_worker.py` |
| Portable scheduler: launchd, systemd user timers, Task Scheduler | `portable-scheduler` | Implemented | `tests/test_schedulers.py`, `tests/test_schedule.py` |
| Verified backup, verification and restore | `backup-restore` | Implemented | `tests/test_hardening.py` |
| Versioned transactional schema migrations | `schema-migrations` | Implemented | `tests/test_migrations.py` |
| Encrypted archive creation (SQLCipher, scrypt derivation, descriptor file) | `encrypted-creation` | Implemented | `tests/test_encryption.py` |
| Archive unlock and explicit lock | `unlock-lock` | Implemented | `tests/test_encryption.py` |
| Plaintext-to-encrypted migration to a separate destination | `encrypted-migration` | Implemented | `tests/test_migration.py` |
| Encrypted backup and restore without plaintext copies | `encrypted-backup` | Implemented | `tests/test_encryption.py` |
| Cross-process archive locking with stale-lock recovery | `archive-locking` | Implemented | `tests/test_concurrency.py` |
| First-run archive discovery and creation over IPC | `first-run-archive` | Implemented | `tests/test_ipc.py` |
| Engine sidecar packaging check | `engine-packaging` | Implemented | `tests/test_build_engine.py` |
| Encryption boundary notice in the desktop with logged acknowledgement | `boundary-notice` | Implemented | `tests/test_ipc.py` |
| Credential fallback refused unless explicitly opted into | `credential-fail-closed` | Implemented | `tests/test_schedulers.py` |
| Legacy Tk workstation | `legacy-tk-workstation` | Experimental (flag-gated) | Separate entry point `dispatch.py gui`; no automated UI coverage |
| PDF and DOCX text extraction | `pdf-docx-extraction` | Experimental (flag-gated) | Requires optional `pypdf` / `python-docx`; `tests/test_documents.py` skips without them |
| OS credential store for scheduler passwords | `keyring-credentials` | Experimental (flag-gated) | Requires optional `keyring`; `tests/test_schedulers.py`; otherwise an encrypted-file store is used |
| Live model output from Ollama | `live-ollama` | Experimental (flag-gated) | Requires `ai.enabled` and a loopback server; not exercised in CI |
| MBOX import with reconstruction provenance | `mbox-import` | Implemented | `tests/test_mbox.py` |
| MBOX preview: counts, date range, duplicates, problems | `mbox-preview` | Implemented | `tests/test_mbox.py` |
| Verified pre-migration snapshot of each database | `migration-snapshot` | Implemented | `tests/test_migrations.py` |
| Full-archive pre-migration snapshot via backup.py | `archive-snapshot-on-upgrade` | Not yet committed | No code in the tag |
| Deterministic entity registry with aliases, mentions and queries | `entities` | Implemented | `tests/test_entities.py` |
| Entity build/list/merge/split/verify CLI and IPC endpoint | `entities-cli` | Implemented | `tests/test_entities.py` |
| Entity workspace in the desktop interface | `entities-ui` | Implemented | Frontend typecheck only; no automated UI coverage |
| RFC 5322 thread reconstruction with placeholder nodes | `threads-rfc` | Implemented | `tests/test_threads.py` |
| Normalised-subject fallback with participant and window gates | `threads-subject-fallback` | Implemented | `tests/test_threads.py` |
| Thread tree CLI (`dispatch.py thread`) and read-only IPC endpoint | `threads-cli` | Implemented | `tests/test_threads.py` |
| Unbounded keyset timeline pagination across sources | `timeline-keyset` | Implemented | `tests/test_unified.py` |
| Contextual story view: thread plus same-participant records in the window | `threads-context` | Implemented | `tests/test_threads.py` |
| Threaded conversation reader with provenance badges and interleave toggle | `threads-ui` | Implemented | Frontend typecheck only; no automated UI coverage |
| Structured dossiers with ordered pins, quotes, notes and tags | `dossiers` | Implemented | `tests/test_dossier.py` |
| Dossier CLI and IPC surface | `dossiers-cli` | Implemented | `tests/test_dossier.py` |
| Self-contained HTML binder export with verified sources and SHA-256 manifest | `dossier-export` | Implemented | `tests/test_dossier.py` |
| Dossier workspace with pin controls in search, timeline and citations | `dossiers-ui` | Implemented | Frontend typecheck only; no automated UI coverage |
| Unified importer protocol with SHA-256 idempotent ingestion | `importer-protocol` | Implemented | `tests/test_importers.py` |
| iCalendar (.ics) importer | `importer-ics` | Implemented | `tests/test_importers.py` |
| vCard (.vcf) importer seeding verified entity aliases | `importer-vcf` | Implemented | `tests/test_importers.py` |
| Structured JSONL/CSV log importer with explicit field mapping | `importer-log` | Implemented | `tests/test_importers.py` |
| `dispatch.py import-auto` detection, dry-run preview and ingest | `import-auto` | Implemented | `tests/test_importers.py` |
| Read-only stdio MCP server with allowlists, caps and audit log | `mcp-server` | Implemented | `tests/test_mcp_server.py` |
| Guided first-run wizard with archive, readiness and first-import steps | `first-run-wizard` | Implemented | Frontend typecheck only; no automated UI coverage |
| `preflight_check` capability, Ollama and disk report | `preflight-check` | Implemented | `tests/test_ipc.py` |
| Encrypted archive creation from the desktop | `desktop-encrypted-create` | Experimental (flag-gated) | Requires `sqlcipher3` in the sidecar; `tests/test_ipc.py` |
| Automated release workflow producing desktop bundles, CLI archives and SHA256SUMS | `release-workflow` | Implemented | `.github/workflows/release.yml`; build-verified only, not run-verified on a clean machine |
| Batteries-included sidecar with a capability gate | `bundled-sidecar` | Implemented | `scripts/build_engine.py --smoke` |
| `Makefile` and idempotent `scripts/install.sh` | `dev-ergonomics` | Implemented | `scripts/install.sh --from-source` round trip |
| Hand-qualified Linux and Windows desktop bundles | `desktop-matrix` | Not yet committed | No clean-machine run has been performed |
| Content-addressed managed object store with dedupe, streaming and atomic publication | `managed-objects` | Implemented | `tests/test_objects.py` |
| Reference and Preserve storage modes, Preserve by default | `storage-modes` | Implemented | `tests/test_objects.py` |
| Read-only object integrity audit, recovery of interrupted writes and orphan detection | `object-integrity` | Implemented | `tests/test_objects.py` |
| Safe-source guards: symlinks, traversal, self-import and size limits | `object-safety` | Implemented | `tests/test_objects.py` |
| Preserve mode wired into document import | `preserve-documents` | Implemented | `tests/test_objects.py` |
| Chunked AES-256-GCM object encryption with per-object keys | `object-encryption` | Implemented | `tests/test_objects_crypto.py` |
| Archive content key wrapped by the password-derived key | `content-key-wrap` | Implemented | `tests/test_objects_crypto.py` |
| Preserve mode for complete EML messages and attachments | `preserve-email` | Implemented | `tests/test_objects.py` (`EmailPreservationTests`) |
| Preserve mode for Facebook and other static export trees | `preserve-social` | Implemented | `tests/test_objects.py` (`SocialExportPreservationTests`) |
| Preservation versus index coverage reporting | `preserve-coverage` | Implemented | `tests/test_objects.py` |
| Password change: SQLCipher rekey plus content-key rewrap, with rollback | `password-rotation` | Implemented | `tests/test_encryption.py` (`PasswordRotationTests`) |
| Read-only multi-archive inspection (schema, counts, encryption, coverage, problems) | `consolidate-inspect` | Implemented | `tests/test_consolidate.py` |
| Consolidation preview: dedupe accounting, name collisions, space estimate, overlap refusal | `consolidate-preview` | Implemented | `tests/test_consolidate.py` |
| Desktop migration workflow (inspect, preview, explicit approval, execute with progress) | `desktop-migration` | Implemented | `tests/test_ipc.py` (`ConsolidateIPCTests`), `frontend/src/components/MigrationView.vue` |
| Consolidation execution into a new archive | `consolidate-execute` | Implemented | `tests/test_consolidate.py` (dedupe, id remapping, dossier conflicts, resume, encrypted destination) |
| Inactivity auto-lock for encrypted archives (IPC) | `auto-lock` | Implemented | `tests/test_ipc.py` (`AutoLockTests`) |
| Lock countdown in status, with polls that do not reset the idle timer | `lock-countdown` | Implemented | `tests/test_ipc.py` (`AutoLockTests`) |
| Opt-in OS credential-store unlock with explicit consent | `keychain-unlock` | Implemented | `tests/test_keyring_unlock.py` (consent, opaque account, plaintext backend refused, rotation, IPC, CLI) |
| MCP server refuses encrypted archives instead of failing obscurely | `mcp-lock-refusal` | Implemented | `tests/test_mcp_server.py` |
| Sealed raw message store for encrypted archives | `sealed-raw-store` | Implemented | `tests/test_rawstore.py` |
| Single accessor for message bytes (plain or sealed) used by every reader | `rawstore-accessor` | Implemented | `tests/test_rawstore.py`, `tests/test_dispatch.py` |
| Desktop archive manager: location, schema, lock state, storage by kind, preservation versus index coverage, object integrity, activity | `v25-archive-manager` | Implemented | `tests/test_ipc.py` (`ArchiveManagerTests`), `frontend/src/components/ArchiveManagerView.vue` |
| Deep object re-hash as a cancellable job | `objects-audit-job` | Implemented | `tests/test_ipc.py` (`ArchiveManagerTests`), `tests/test_objects.py` |
| Reproducible benchmarks for the managed object store (plain, sealed, duplicate, audit) | `managed-benchmarks` | Implemented | `tests/test_benchmark.py`, `docs/BENCHMARKS.md` |
| Facebook export classification by whole-word file names plus record shape | `facebook-classification` | Implemented | `tests/test_facebook.py` (`ClassificationTests`) |
| In-memory image preview for preserved objects (no decrypted temporary files) | `object-preview` | Implemented | `tests/test_ipc.py` (`ObjectPreviewTests`) |
| Saved derived research with provenance (question, model, provider, scope, sources, citations, corrections) | `derived-research` | Implemented | `tests/test_derived.py` |
| Thematic exploration: a topic's matches bucketed by year, with citations | `thematic-scan` | Implemented | `tests/test_themes.py` |
| Deterministic chronological reconstruction with record identifiers | `chronology` | Implemented | `tests/test_derived.py` |
| Archive-creation wizard records the Reference/Preserve choice in the archive | `creation-storage-mode` | Implemented | `tests/test_ipc.py` (`CreateArchiveStorageModeTests`), `OnboardingWizard.vue` |
| Unified intake: survey any mix of inputs, then import with preserved/indexed/duplicate/unsupported counts kept separate | `intake` | Implemented | `tests/test_intake.py` (`SurveyTests`, `RunTests`, `CliTests`, `IpcTests`) |
| Opt-in local OCR for scanned PDFs and images | `ocr-extraction` | Experimental (flag-gated) | Requires `tesseract` (and `pdftoppm` for PDFs) plus `ocr_enabled`; `tests/test_documents.py` |
| Streamed model tokens over IPC | `model-streaming` | Implemented | `tests/test_intelligence.py` |
| Opt-in local embeddings blended with FTS5 via RRF | `semantic-retrieval` | Experimental (flag-gated) | Requires `embeddings_enabled`, a loopback Ollama server and stored vectors; `tests/test_embeddings.py` |
| MBOX export with manifest and overwrite protection | `mbox-export` | Implemented | `tests/test_mbox.py` |
| Incremental IMAP synchronization via a UID watermark | `incremental-sync` | Implemented | `tests/test_dispatch.py` |
| Per-folder IMAP state with coverage counts and UIDVALIDITY reset | `folder-coverage` | Implemented | `tests/test_dispatch.py` |
| Append-only sync checkpoints per folder run | `sync-checkpoints` | Implemented | `tests/test_dispatch.py` |
| Mailbox discovery and multi-folder runs | `mailbox-discovery` | Implemented | `tests/test_dispatch.py` |
| IMAP provider presets with sign-in guidance | `imap-presets` | Implemented | `tests/test_imap_profiles.py` |
| OAuth2 loopback PKCE login with XOAUTH2 and keyring-only token storage | `oauth-pkce` | Implemented | `tests/test_oauth_local.py` |
| Automatic access-token refresh inside synchronization | `oauth-refresh-in-sync` | Not yet committed | No code in the tag |
| Desktop UI for the OAuth flow | `oauth-ui` | Not yet committed | No code in the tag |
| Attachment-name and attachment-type search filters | `attachment-filters` | Not yet committed | No code in the tag |
| Recipient-header indexing and duplicate report | `recipient-index` | Not yet committed | No code in the tag |
| OAuth mail authentication | `oauth` | Not yet committed | No code in the tag |
| OCR for images and scanned documents | `ocr` | Not yet committed | No code in the tag |
| Signed or notarized installer | `signed-installer` | Not yet committed | No code in the tag |
| Packaged desktop qualification outside macOS Apple Silicon | `cross-platform-desktop` | Not yet committed | No packaged build has been qualified |

## Notes on specific states

- `encrypted-creation` requires the optional `sqlcipher3` package. Without it the
  command fails with an explicit error; it does not fall back to plaintext.
- `encrypted-migration` never deletes the original archive and never migrates
  automatically.
- `keyring-credentials` prefers the OS store. Where no backend is available the
  scheduler refuses to store a password unless
  `--allow-insecure-credential-fallback` is passed; the trade-off is recorded in
  [SECURITY.md](../../SECURITY.md).
- `document-ingestion` indexes what the optional extractors can read. Image-only
  PDFs produce no text (`ocr` above).

## Encryption boundary

Database encryption covers the SQLite databases only. Raw EML files, external
documents, configuration, exports and logs remain outside it. The full boundary
table is in [the security model](../SECURITY_MODEL.md).

## Updating this file

1. Change the code and add tests.
2. Change the row's state and evidence in the table above.
3. If a release note claims the capability, the note must carry a matching
   `<!-- claim: key -->` marker, or CI fails.
