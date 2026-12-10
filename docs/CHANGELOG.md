## v2.6.0 — Archive and desktop refinement

- Include catalog-referenced managed objects in backups and check their completeness on verification and restore.
- Route first-run imports through unified intake and wait for completion; improve synchronization job tracking.
- Improve engine shutdown, cancellation and pending request handling.
- Keep the desktop closed when encryption status is unknown and refresh the lock countdown after unlock.
- Increase the base interface font size and show the active archive path.
- Close archive database connections at their ownership boundary.
- Repair encryption acknowledgement, advanced search, credential-store unlock and intelligence streaming command wiring.
- Authenticate and hash sealed message copies during integrity verification; run desktop verification as a background job.
- Lock the visible workspace at idle expiry, reset the timer on successful unlock, and prevent archive switching during jobs.
- Recover from disconnected engine sessions and release interrupted jobs with an error instead of leaving the workspace busy.
- Check literal desktop command names and arguments during frontend builds.
- Authenticate sealed messages during backup and restore, detect stale email and catalog search indexes, and reject trailing ciphertext.
- Refuse snapshot publication if independent database commits or configuration changes are detected during copying.
- Preserve archive-local encryption acknowledgement records; prevent switching while the engine reports active jobs.
- Restart the idle timer on completed operations, preserve early streamed output, and distinguish uncertain IPC timeouts from confirmed failures.
- Include the v2.5.1 scheduler maintenance changes.

## v2.5.1 — Scheduled synchronization maintenance

- Correct source and frozen scheduler CLI entrypoints.
- Defer locked encrypted archives without prompting or consulting remembered passwords.
- Clarify platform-specific polling defaults.
- Add regression coverage for unattended synchronization.

## v2.5.0 — The Continuum Singularity (release candidate)

Managed object store with Preserve mode; chunked AES-256-GCM object encryption and
sealed message copies; opt-in OS credential-store unlock; idle auto-lock with a
visible countdown; multi-archive inspection, preview and consolidation into a new
archive; archive manager screen; unified intake with separate preservation and
index coverage; Facebook export classification by whole words and record shape;
saved derived research with provenance and a model-free chronology; in-memory
image previews; measured managed-store benchmarks.

Known gaps are listed in `docs/releases/v2.5.0.md` and
`docs/engineering/RELEASE_READINESS_v2.5.md`. This is a release candidate, not an
audited release, and no macOS artefact has been produced.

# Changelog

Notable changes per release. Historical detail lives in
[the qualification log](engineering/QUALIFICATION_LOG.md).

## Unreleased - v2.5 foundations

Managed preservation groundwork. Not a release: no tag, no artefacts.

- Content-addressed object store (`objects/`, catalog schema 6) with SHA-256
  identity, streaming ingestion, per-archive physical deduplication, atomic
  publication and durable logical associations.
- `Reference` and `Preserve` storage modes, Preserve by default; document import
  and `dispatch.py objects` use it.
- Read-only integrity audit for missing, corrupted and orphaned objects, plus
  explicit recovery of interrupted writes.
- Chunked AES-256-GCM object encryption with per-object HKDF keys and
  authenticated chunk order, identity and completion; archive content key
  wrapped under the password-derived key.
- Guard rails: symlinks, traversal, self-import, archive metadata and size
  limits are refused before any bytes are written.

## 2.0.0

Turnkey desktop releases, cross-source intelligence and external-tool access.
Archive schema 11, research schema 7, catalog schema 5.

### Packaging and first run
- `.github/workflows/release.yml` builds and publishes, on every `v*.*.*` tag:
  `.dmg` (macOS Apple Silicon), `.AppImage` + `.deb` (Linux x86_64/arm64),
  `.msi` + `.exe` (Windows x86_64), per-platform CLI archives, and a unified
  `SHA256SUMS.txt`.
- The frozen engine sidecar bundles `sqlcipher3`, `pypdf`, `python-docx` and
  `keyring`; `scripts/build_engine.py` fails the build when one is missing and
  runs a capabilities smoke test against the built binary.
- Guided three-step first-run wizard: encrypted or standard archive (with a
  plain-language explanation of each), a readiness dashboard with green/amber
  badges and copyable hints, and quick first-import cards.
- `preflight_check` IPC endpoint reports bundled capabilities, Ollama reachability
  and models, and free disk space.
- `Makefile` targets (`venv`, `test`, `mypy`, `docs`, `sidecar`, `desktop`,
  `install-cli`, `clean`) and an idempotent POSIX `scripts/install.sh`
  (`--from-release`, `--from-source`, `--uninstall`) that verifies SHA-256 sums
  and never touches system Python or user archives.
- `requirements-bundled.txt` records exactly what a release sidecar contains.

### Cross-source intelligence
- Entity registry (archive schema 9) with deterministic clustering of exact email
  matches and display-name variations, `heuristic`/`verified` alias confidence,
  and CLI/IPC merge, split and verify actions.
- Thread reconstruction from `Message-ID`/`In-Reply-To`/`References` with
  placeholder nodes for missing parents and a participant-and-window-gated
  subject fallback (`messages.references_text`, archive schema 10).
- Contextual story view: a thread plus the same participants' records inside its
  time window.
- Unbounded keyset timeline pagination ordered by
  `(timestamp, source, record id)`, removing the 5,000-entry merged cap.

### Evidence work
- Structured dossiers (research schema 7) with ordered pins, pinned quotes,
  investigator notes and tags, stored apart from immutable sources.
- `dispatch.py dossier export` writes a self-contained, XSS-escaped `index.html`
  with inline CSS and no script, digest-verified `sources/` copies, and a
  `MANIFEST.sha256` verifiable with `sha256sum -c`.
- Pin-to-dossier controls on search results, timeline entries and AI citations;
  Entities and Dossiers workspaces; threaded reader with provenance badges.

### Import and interoperability
- One `ArchiveImporter` protocol (`detect`/`preview`/`ingest`) with SHA-256
  idempotent deduplication.
- Stdlib-only importers for `.ics` calendars, `.vcf` contacts (seeding verified
  aliases) and structured JSONL/CSV logs; `dispatch.py import-auto` detects,
  dry-run previews and ingests.
- Read-only local MCP server over stdio (`dispatch.py mcp-serve`) with
  `mode=ro` connections, five bounded tools, row/snippet/payload caps,
  `--collection`/`--dossier` allowlists, untrusted-data delimiters and an
  append-only audit log; boundaries documented in `SECURITY.md`.

### Local AI and extraction
- Optional OCR for scanned PDFs and images (`tesseract`, `pdftoppm`), off by
  default, tagged `extraction_method: ocr`.
- Streamed Ollama tokens over IPC (`token` events) with citation validation
  unchanged after the stream.
- Opt-in local embeddings (`record_embeddings`, archive schema 11) blended with
  FTS5 through reciprocal rank fusion, falling back to keyword search whenever
  embeddings are unavailable.

## 1.1.0

Acquisition reliability and cross-provider authentication.

- Incremental IMAP synchronization: per-folder UIDVALIDITY and last-seen UID in
  `imap_folder_state` (archive schema 7); a changed UIDVALIDITY resets that
  folder and rescans with SHA-256 deduplication.
- Per-folder coverage in `dispatch.py health`: server count, local count and
  missing count, so incomplete downloads are visible.
- `sync_checkpoints` (archive schema 8): every run recorded before the network
  is touched, closed as `ok`/`error` with the last ingested UID, surviving Ctrl-C
  and crashes.
- OAuth2 loopback PKCE (S256) with `XOAUTH2` IMAP authentication, refresh tokens
  stored only in an OS credential store and file-based keyrings refused.
- IMAP provider presets for Gmail, iCloud, Fastmail, IONOS, Outlook/Microsoft 365
  and Custom, with accurate sign-in guidance.
- MBOX export alongside import and preview, with overwrite protection and a
  plaintext warning.
- Repository layout: root reduced to `dispatch.py` and `desktop.py`; all
  implementations under `hb_engine/`, Tk interface in `hb_engine/tk/`.
- Pre-migration database copies are integrity-checked and hashed before the
  report claims a usable snapshot.
- Fixed: quoted mailbox names mangled by legacy quote-stripping; `--all-folders`
  reporting success when every folder failed; stale folder state after source
  removal; coverage counting earlier UIDVALIDITY epochs; double-base64 SASL
  payload; empty OAuth token falling back to LOGIN; Microsoft redirect host;
  Windows SQLite handle locking in tests.

## Unreleased

- Repository layout: the eighteen root-level alias modules were removed and the
  Tk interface moved to `hb_engine/tk/`. Root now holds only the two entry
  points, `dispatch.py` and `desktop.py`. Import the engine directly
  (`from hb_engine.catalog import Catalog`); see
  [architecture](ARCHITECTURE.md).

## 1.0.0 — stable personal-use release

Storage formats frozen for this series.

- MBOX import and preview, with reconstruction provenance kept distinct from
  original EML and IMAP records. (MBOX export is not included.)
- Security policy, private vulnerability reporting route, and a review
  checklist with reproducible vectors.
- Credential storage fails closed; the encrypted-file fallback requires an
  explicit opt-in and warns about its limits.
- Encryption boundary shown in the application and documented with a verified
  table; the acknowledgement is logged.
- Encryption exercised in CI on Linux and macOS instead of being skipped.
- `dispatch.py capabilities` reports optional dependencies and their versions.
- Dependency declarations split into core, optional, development and packaging
  files.
- Background search worker gained a lifecycle: workers are joined before an
  archive is closed, and the Tk workstation waits briefly for in-flight queries
  when its window closes.
- Documentation claims are machine-checked against the implementation inventory.
- Fixed: the security-review fixture was excluded by `.gitignore`, so fresh
  clones lacked it.
- Fixed: `mypy` failed for developers who had `sqlcipher3` installed.

## 0.5.0-beta

- Practical historical research: bounded retrieval, validated citations,
  follow-up conversations and missing-evidence reporting.
- Document and attachment ingestion (text, Markdown, CSV, JSON, PDF, DOCX) and
  merged email/document timelines.
- Unified search across email, catalog and documents.
- SQLCipher encrypted archive creation, unlock and lock, encrypted backup and
  restore, and explicit plaintext-to-encrypted migration.
- Everyday desktop usability: first-run archive discovery and creation, native
  macOS menus and folder chooser, recursive EML import, improved error text.

## 0.4.0-beta

- Source-independent catalog, Facebook JSON import, catalog health checks and
  catalog backup coverage.
- Tauri 2 and Vue 3 desktop shell alongside the Tk workstation.

## 0.3.0

- Original EML preservation with SHA-256 addressing, FTS5 search, verification,
  evidence export and scheduled synchronization.
