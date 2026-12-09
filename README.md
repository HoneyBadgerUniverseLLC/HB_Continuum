# HB Continuum

![HB Continuum](hb-classic-banner.svg)

*Honey Badger Universe LLC*

[![Security policy](https://img.shields.io/badge/security-policy-informational.svg)](SECURITY.md)

**A local-first personal archive and historical research application.**

HB Continuum is an independent, open-source hobby project developed as part of
the Honey Badger Universe. It helps an individual preserve and explore their
own documented history without depending entirely on external service
providers.

Originally developed to preserve email correspondence, Continuum now also
supports searchable documents, user-obtained social exports, research tools and
optional local artificial intelligence. Development is iterative and driven by
practical use. Features are introduced when they can be implemented, tested and
maintained responsibly.

## Install a prebuilt release

Downloads are the intended path for most people: no Python, Node or Rust
required.

1. Open the [releases page](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/releases)
   and pick a bundle for your machine. The v2.0.0 release published:
   - **Linux x86_64 / arm64**: `.AppImage` and `.deb`
   - **Windows x86_64**: `.msi` and `.exe`
   - **command line only**: `hb-continuum-cli-linux-*.tar.gz`,
     `hb-continuum-cli-windows-x86_64.zip`

   **No macOS artefact exists for v2.0.0.** The macOS packaging jobs were
   cancelled before they ran in every release attempt, so nothing is claimed for
   macOS: build from source with `make sidecar && make desktop` (both work on
   Apple Silicon) until a release actually contains a `.dmg`.

2. Verify the download against the release's `SHA256SUMS.txt`:

   ```sh
   sha256sum -c SHA256SUMS.txt --ignore-missing
   ```

3. Install the desktop app, or the CLI without touching system Python:

   ```sh
   ./scripts/install.sh --from-release v2.0.0
   ```

The published desktop bundles include a frozen engine sidecar with SQLCipher,
PDF and DOCX extraction, keyring credential storage and the local-MCP server.
Each release body lists the artefacts that run actually produced; treat that
list, not the release notes, as the inventory of what exists. The
first launch opens a three-step setup wizard: create or open an archive
(encrypted or standard), a readiness dashboard for optional tools, and a first
import. The release builds are unsigned and not notarised; your operating
system will ask you to confirm them.

## Status

**Current release: [v2.0.0](https://github.com/HoneyBadgerUniverseLLC/HB_Continuum/releases/tag/v2.0.0).**

The v2.0.0 line adds cross-source entity resolution, thread and story
reconstruction, unbounded keyset timelines, structured dossiers with
self-contained HTML evidence binders, pluggable static takeout importers, a
read-only local MCP server, optional OCR, streamed local AI output, opt-in
hybrid retrieval, and turnkey desktop packaging.

The core engine remains Python standard library only, and the desktop bundles
are produced by automated release workflows for macOS Apple Silicon, Linux
x86_64/arm64 and Windows x86_64 - which is not the same as hand-qualified
hardware testing. Read
[PLATFORM_QUALIFICATION.md](PLATFORM_QUALIFICATION.md) for exactly what has
been exercised where, and
[implementation status](docs/engineering/IMPLEMENTATION_STATUS.md) for the
per-feature record of what exists, what is flag-gated and what does not exist.

## Getting the source

The default branch `main` carries the released implementation, and the
`v1.1.0` tag identifies it:

```sh
git clone https://github.com/HoneyBadgerUniverseLLC/HB_Continuum.git
cd HB_Continuum
python3 dispatch.py --version
```

Security reports go through [SECURITY.md](SECURITY.md); do not open a public
issue for a suspected vulnerability.

## What it does

- Preserves original EML messages under SHA-256 hashes, with IMAP provenance,
  integrity verification and read-only retrieval.
- Imports user-obtained Facebook JSON exports and local documents without
  modifying the originals.
- Provides unified full-text search, unbounded cursor-paginated timelines,
  source coverage, collections, a research journal and archive reports.
- Resolves identities across sources (email senders, Facebook participants,
  contacts) with deterministic clustering, verified versus heuristic aliases,
  and human merge/split/verify controls.
- Reconstructs conversations from RFC 5322 headers with visible placeholder gaps
  and a clearly labelled subject fallback, plus a context view of what else was
  happening with the same people.
- Builds structured dossiers whose investigator notes stay separate from
  immutable sources, and exports a self-contained HTML binder with verified
  copies and a `MANIFEST.sha256`.
- Imports static takeout exports with one interface: `.mbox`, Facebook JSON,
  documents, `.ics` calendars, `.vcf` contacts and structured JSONL/CSV logs.
- Offers a read-only local MCP server for external AI tools, with allowlists,
  row caps and an append-only audit log.
- Supports bounded historical research with source-linked evidence and
  validated citations. Local AI through Ollama is optional, disabled by default,
  streams its output, and can be combined with opt-in local embeddings.
- Supports SQLCipher-encrypted databases for new archives, explicit
  plaintext-to-encrypted migration and verified encrypted backups.
- Keeps the primary workflow local: no telemetry, advertising, subscription or
  mandatory cloud account.

## Use Continuum your way

No AI is required for archival work, searches, collections, journals, reports
or integrity verification. Use the command line for quick lookups, the native
desktop for broader research, or optional local Ollama for evidence-linked
questions. The [practical field guide](docs/USE_CASES.md) compares workflows
with and without AI through eight fictional scenarios, including household
records, disputes, family history, project research and provider migration.

## Requirements

Running a prebuilt release needs nothing else. Building from source needs:

- Python 3.12 or newer with SQLite FTS5 support (standard library only for the
  engine; `requirements-core.txt` is intentionally empty of dependencies).
- Node.js 20+ and Rust (stable) only to build the Tauri desktop shell.
- Optional local packages for extra capabilities, all import-guarded:
  `sqlcipher3` (encrypted archives), `pypdf` and `python-docx` (PDF/DOCX text),
  `keyring` (OS credential store), plus the `tesseract` and `pdftoppm`
  executables for OCR.

`requirements-bundled.txt` is the set the release sidecar is built with.

## Quick start

From a checkout:

```sh
python3 dispatch.py --version
python3 dispatch.py --archive ~/HB_Continuum_Archive import sample.eml
python3 dispatch.py --archive ~/HB_Continuum_Archive search invoice
python3 dispatch.py --archive ~/HB_Continuum_Archive verify
python3 dispatch.py --archive ~/HB_Continuum_Archive health
python3 -m unittest discover -s tests -v
```

`dispatch.py gui` starts the legacy Tk workstation. The native Tauri shell is
the primary desktop application.

Unified imports and search include Facebook exports, documents and all
sources:

```sh
python3 dispatch.py --archive ~/HB_Continuum_Archive mbox preview ~/takeout.mbox
python3 dispatch.py --archive ~/HB_Continuum_Archive mbox import ~/takeout.mbox
python3 dispatch.py --archive ~/HB_Continuum_Archive mbox export ~/exported.mbox
python3 dispatch.py --archive ~/HB_Continuum_Archive facebook import ~/facebook-export
python3 dispatch.py --archive ~/HB_Continuum_Archive documents import ~/documents
python3 dispatch.py --archive ~/HB_Continuum_Archive search-all "receipt"
```

Create a new encrypted archive from the command line:

```sh
python3 dispatch.py --archive ~/EncryptedArchive init-encrypted
```

Reconstruct a conversation, pin evidence into a dossier and export a binder:

```sh
python3 dispatch.py --archive ~/HB_Continuum_Archive thread <hash> --context
python3 dispatch.py --archive ~/HB_Continuum_Archive dossier create "Ledger"
python3 dispatch.py --archive ~/HB_Continuum_Archive dossier add 1 <hash> \
    --source email --quote "the sentence that matters" --note "why it matters"
python3 dispatch.py --archive ~/HB_Continuum_Archive dossier export 1 --out ~/binder
sha256sum -c ~/binder/MANIFEST.sha256
```

Import any static export and verify identity data:

```sh
python3 dispatch.py --archive ~/HB_Continuum_Archive import-auto ~/Takeout --preview
python3 dispatch.py --archive ~/HB_Continuum_Archive import-auto ~/Takeout
python3 dispatch.py --archive ~/HB_Continuum_Archive entities build
python3 dispatch.py --archive ~/HB_Continuum_Archive entities list
```

Browse the whole timeline without a row cap:

```sh
python3 dispatch.py --archive ~/HB_Continuum_Archive timeline --limit 200
```

Survey any mix of inputs — email, an mbox, a Facebook export, documents, structured
files — and see what would happen before anything is written:

```sh
python3 dispatch.py --archive ~/HB_Continuum_Archive intake survey ~/Mail ~/facebook-export
python3 dispatch.py --archive ~/HB_Continuum_Archive intake run ~/Mail ~/facebook-export
```

`survey` reports files found, source size, additional storage Preserve mode would
need, which formats can be indexed, and which are preserved without being
searchable. `run` imports each group through its own importer and reports
preserved objects, indexed records, duplicates, preserved-but-unindexed entries
and errors as separate counts. See
[docs/DOCUMENTS.md](docs/DOCUMENTS.md#survey-and-import-anything).

Inspect several archives and plan a consolidation before anything is written:

```sh
python3 dispatch.py --archive ~/Archive consolidate inspect ~/OldA ~/OldB
python3 dispatch.py --archive ~/Archive consolidate preview ~/OldA ~/OldB --out ~/Merged
```

`inspect` and `preview` are read-only: sources are opened `mode=ro`, encrypted
ones only with a password you supply, and the preview reports
unique-versus-duplicate messages, deduplicated preserved content, name
collisions between dossiers/collections/entities, and whether the destination
has room.

Then build the merged archive — always into a **new** directory:

```sh
python3 dispatch.py --archive ~/Archive consolidate execute ~/OldA ~/OldB \
    --out ~/Merged --encrypt
```

`execute` prints the preview, asks for confirmation (`--yes` to skip), copies
every source read-only, re-seals preserved objects under the destination's own
key, keeps same-named dossiers apart instead of merging them, rebuilds both
full-text indexes, and finishes with an integrity report. It never switches the
active archive: opening `~/Merged` is your decision. An interrupted run resumes
by running the same command again. See
[docs/MIGRATION.md](docs/MIGRATION.md#consolidating-several-archives).

Rotate an encrypted archive's password without re-encrypting preserved objects:

```sh
python3 dispatch.py --archive ~/EncryptedArchive change-password
```

Optionally remember the password in the operating system's credential store so
the archive opens without typing it — opt-in, and only an OS backend is
accepted:

```sh
python3 dispatch.py --archive ~/EncryptedArchive keychain remember --yes
python3 dispatch.py --archive ~/EncryptedArchive keychain forget
```

Check which optional capabilities a given installation actually has:

```sh
python3 dispatch.py capabilities
```

Expose a read-only, scoped view of an archive to a local MCP client:

```sh
python3 dispatch.py --archive ~/HB_Continuum_Archive mcp-serve \
    --collection "Ledger" --audit-log ~/mcp-audit.log
```

Every tool call is appended to that audit log, the databases are opened
`mode=ro`, and results are capped. See [SECURITY.md](SECURITY.md).

Existing encrypted archives can be opened and unlocked in the desktop
application. Migrate an existing plaintext archive only after reading
[Encrypted archive migration](docs/ENCRYPTION_MIGRATION.md) and verifying an
independent backup.

## Desktop application

The released bundles are built by `.github/workflows/release.yml`, which runs on
every `v*.*.*` tag. To build locally:

```sh
make venv           # dev + bundled requirements in .venv
make sidecar        # frozen engine with a capabilities smoke test
make desktop        # native bundles for this machine
make install-cli    # or: scripts/install.sh --from-release v2.0.0
```

Equivalent by hand:

```sh
python3 -m pip install -r requirements-bundled.txt
python3 scripts/build_engine.py --smoke
cd frontend && npm ci
npx tauri build --config src-tauri/tauri.bundle.conf.json
```

For development:

```sh
cd frontend
npm ci
npm run tauri -- dev
```

The build is unsigned and not notarized. On first launch, choose a folder and
select **Create archive here**, or open an existing archive. See
[Packaging](docs/PACKAGING.md) for the complete layout, local installation
notes and platform limitations.

## Managed preservation (v2.5 foundation)

An archive can treat source material in two ways:

- **Reference** (previous behaviour): index the file where it lives and record
  its path. Moving or deleting the source breaks the reference.
- **Preserve** (default for new archives): copy the bytes into the archive
  first, content-addressed, then index them. Retrieval no longer depends on the
  original location, and identical files are stored once per archive.

```sh
python3 dispatch.py --archive ~/HB_Continuum_Archive objects estimate ~/takeout
python3 dispatch.py --archive ~/HB_Continuum_Archive objects ingest ~/takeout --kind export
python3 dispatch.py --archive ~/HB_Continuum_Archive objects status
python3 dispatch.py --archive ~/HB_Continuum_Archive objects audit
python3 dispatch.py --archive ~/HB_Continuum_Archive facebook import ~/facebook-export
```

Preservation coverage and index coverage are different numbers on purpose: a
photo or an unsupported file is preserved even though no record is created for
it. `objects status` reports both.

In an encrypted archive those objects are sealed with chunked AES-256-GCM under
a per-archive content key, so tampering and truncation are detected. See
[managed object storage](docs/ARCHITECTURE_OBJECT_STORE.md).

Preserve mode is wired into document import, email ingestion (the complete
message plus every decoded attachment, MBOX included), Facebook and other
static export trees (every file, including media and files nothing indexes) and
the `objects` CLI. In an encrypted archive the raw message store is sealed as
well: `raw/<hash>.eml.enc` instead of a plaintext `.eml`, and every reader goes
through one accessor. Material you leave outside the archive (Reference-mode
documents, exports, logs) is still outside the encryption boundary. The
[v2.5 readiness report](docs/engineering/RELEASE_READINESS_v2.5.md) lists
exactly what is and is not in place.

## Data safety and limitations

Original messages are preserved as received; hashes detect changes, not
authenticity or a certified chain of custody. HTML is not rendered. Failed
imports can leave recoverable raw files, and failed exports can be partial.

An encrypted archive protects the SQLite databases, the managed object store
and the preserved copy of every message. Material you deliberately leave
outside it — Reference-mode documents, exports, logs, preferences and
configuration — stays readable with filesystem access. Encrypted backups keep
databases and sealed message copies encrypted, while unsealed configuration and
reports inside a snapshot remain plaintext. See the
[security model](docs/SECURITY_MODEL.md).

The application cannot prove that a mailbox was fully downloaded. Verify folder
coverage independently. Do not use HB Continuum as the sole copy of
irreplaceable evidence: keep independent backups and test restoration.

Optional local AI can help explore evidence, but model output is derived text,
not preserved evidence. Retrieved records and conversation history are treated
as untrusted data; model output cannot modify the archive. Citation identity is
validated, but factual conclusions and contradiction labels are not
independently proven.

Other current limits:

- Search is FTS5 keyword search by default. Hybrid retrieval needs opt-in
  embeddings, a loopback Ollama server and a built vector table; it falls back to
  keyword search whenever any of those is missing.
- OCR is opt-in and requires `tesseract` (plus `pdftoppm` for scanned PDFs). It
  produces text with recognition errors and never overwrites the original file.
- Entity resolution is deterministic: exact email matches and display-name
  variations. It does not do fuzzy name matching, and a heuristic alias is a
  guess until you verify, split or merge it.
- Release builds are unsigned and not notarised, and were produced by CI rather
  than by hand on each platform. Treat a bundle as convenient packaging, not as
  an audited artefact.
- Optional PDF/DOCX extraction and credential-store packages exist in the
  bundled builds, but a source install only has them if you install them.

## Documentation

- [Practical tutorial](docs/TUTORIAL.md)
- [Use cases and object lessons: with and without AI](docs/USE_CASES.md)
- [Packaging and local installation](docs/PACKAGING.md)
- [Encryption and recovery](docs/ENCRYPTION.md)
- [Encrypted archive migration](docs/ENCRYPTION_MIGRATION.md)
- [Security model and threat boundaries](docs/SECURITY_MODEL.md)
- [Intelligence workspace](docs/INTELLIGENCE.md)
- [Documents](docs/DOCUMENTS.md) and [Facebook import](docs/FACEBOOK_IMPORT.md)
- [Scheduled synchronization](docs/SCHEDULED_SYNC.md)
- [Archive hardening](docs/ARCHIVE_HARDENING.md) and [migration](docs/MIGRATION.md)
- [Benchmarks](docs/BENCHMARKS.md) and [implementation status](docs/engineering/IMPLEMENTATION_STATUS.md)
- [Roadmap and known gaps](docs/ROADMAP.md)
- [Architecture and repository layout](docs/ARCHITECTURE.md)
- [IMAP provider presets](docs/IMAP_PROVIDERS.md)
- [Platform qualification](PLATFORM_QUALIFICATION.md) and [security policy](SECURITY.md)

## Development principles

- Reliable preservation and recovery of original information.
- Privacy and protection of sensitive archival records.
- Useful, dependable search and research capabilities.
- Optional, local AI rather than a mandatory service.
- Open formats and user-controlled information.
- Simplicity, maintainability and honest documentation over feature quantity.

Use synthetic test data. Never inspect or modify a personal archive during
development. Use established cryptographic technology; never invent encryption
algorithms or perform unverified production migrations.

Continuum is maintained primarily by one developer as a personal FOSS
undertaking. Development plans are flexible, and there are no commitments
concerning delivery dates, comprehensive platform support or commercial
service levels. Contributions, constructive feedback and independent
development are welcome.

*The intelligence is replaceable. The memories are yours.*

## License

Copyright (c) 2026 Honey Badger Universe.

Current and future distributions of this source tree are licensed under the
[GNU General Public License version 3](LICENSE) (GPL-3.0-only). Commercial use
is permitted under the license, including its source-distribution and copyleft
requirements. Prior distributions released under MIT retain their original
license rights.

Part of the [Honey Badger Universe workshop](https://github.com/James-HoneyBadger/James-HoneyBadger#philosophy--open-source-commitment). Built for curiosity; shared for anyone interested.

## Maintainer guidance

[Security baseline](HBSS.md) | [Community conduct](CODE_OF_CONDUCT.md) | [Shared style](https://github.com/HoneyBadgerUniverseLLC/.github/blob/main/STYLE-STANDARD.md) | [HBCI](https://github.com/HoneyBadgerUniverseLLC/.github/blob/main/HBCI.md).
