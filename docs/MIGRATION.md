# Migration and legacy compatibility

HB Continuum keeps its data in three SQLite files inside the archive
directory. Schema changes are versioned, transactional and reversible in the
sense that the previous database file is preserved before any migration.

| Database | File | Purpose |
|---|---|---|
| `archive` | `archive.sqlite3` | Messages, FTS5 index, mailbox origins, attachment index |
| `research` | `research.sqlite3` | Workspaces, tags, fields, reports, summaries |
| `catalog` | `catalog.sqlite3` | Source-independent records (e.g. Facebook) |

## Legacy Dispatch compatibility

- The archive directory layout is unchanged: `raw/<sha256>.eml`,
  `archive.sqlite3`, `research.sqlite3`, `preferences.json`,
  `schedule.json`, `schedule-status.json`.
- The command-line entry point and every existing subcommand keep working;
  `--archive` still defaults to `~/.hb-dispatch`.
- Existing archives created by v0.3.0 open directly. Their schema is
  identical to migration version 1, so upgrading records the version and
  changes no data.
- Keychain service names (`HB Dispatch IMAP <host>`) and schedule profile
  structure are unchanged, so existing credentials and schedules keep
  working.
- Configuration files are unchanged; no preference keys were renamed.

## How versioning works

Each database stores its schema version in SQLite's `PRAGMA user_version`.
Every migration version is a tuple of idempotent statements
(`CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, …) applied in
one transaction together with its `user_version` bump.

Two consequences:

- Version 1 is both the baseline for a new database and the upgrade for a
  legacy one, so there is no separate "initialise" versus "upgrade" path.
- An interrupted migration leaves the database at the previous version,
  because the DDL and the version bump commit or roll back together.

Opening a database written by a **newer** build fails with a clear message
instead of proceeding, so an older binary cannot silently damage a newer
archive:

```
MigrationError: The archive database was written by a newer version
(schema 4, this build supports 3). Upgrade the application instead of
opening it with an older build.
```

A migration step may be a SQL statement or a Python callable that receives
the connection. Callables run inside the same transaction as the DDL and the
version bump, so a backfill and the schema that supports it commit together.

## Archive version 2: attachments and extraction tracking

Version 2 adds `attachment_index` (filename, MIME type and bounded text for
each MIME part) and `extraction_versions` (which messages were extracted by
the current extractor). Both are additive; existing rows, hashes and mailbox
origins are untouched.

Messages stored by an older build keep their previous body text until they
are re-extracted. `dispatch reindex` performs that upgrade from the preserved
raw originals, verifying each SHA-256 and committing per message, so it can
be interrupted and resumed. It also repairs search rows that are missing or
duplicated. Extraction version 3 adds text from PDF and DOCX attachments; when
an optional extractor becomes available, reindex retries attachments that
were stored without indexed text. See `docs/ARCHIVE_HARDENING.md`.

## Archive version 3: normalized chronology

Version 3 adds two nullable columns to `messages`:

| Column | Meaning |
|---|---|
| `sort_ts` | The declared date normalized to UTC epoch seconds, or `NULL` when it cannot be parsed |
| `date_precision` | `second`, `day`, or `NULL` for an unknown date |

An index (`messages_sort_ts`) supports chronological queries and pagination.
The migration backfills both columns from the preserved `date` text, so an
existing archive gains ordered timelines without re-importing anything. The
original `date` string is never rewritten; unknown or ambiguous dates remain
`NULL` rather than being guessed, and the timeline sorts them last.

New messages populate these columns during import. `dispatch reindex`
recomputes them from the stored date text while it re-extracts a message. A
read-only client that opens an older archive without migrating still gets a
correct (in-memory) order as a fallback.

## Archive version 4: import history

Version 4 adds `import_runs`, an append-only log of import attempts:

| Column | Meaning |
|---|---|
| `source` | `eml`, `imap` or `facebook` |
| `source_key` | Account, mailbox (with folder), or the selected paths |
| `started_at`, `finished_at` | UTC ISO 8601 timestamps; `finished_at` is empty while running or after a crash |
| `status` | `running`, `ok`, `cancelled` or `error` |
| `files_seen`, `records_seen` | What the run examined |
| `records_new`, `records_existing`, `records_failed` | Outcome counts |
| `detail` | Exception type for a failed run |

The log records observed counts only. A process killed mid-run leaves
`running`, which is reported as an interrupted attempt rather than being
silently rewritten as success. Nothing is backfilled for imports performed
before version 4; the UI reports history as unavailable for those runs.

## Archive version 5: original file sizes

Version 5 adds a nullable `messages.size` column holding the byte length of
the stored original. New imports record it directly; the migration backfills
it by inspecting each raw file when it runs with the archive root (opening an
archive normally, or `dispatch migrate`). Storage totals then sum the column
instead of walking the raw directory.

A record whose original is missing keeps `NULL`, and summary code falls back
to inspecting the filesystem, so a damaged archive still reports an honest
size rather than zero.

## Archive version 6: source settings and activity

Version 6 adds:

- `source_settings` — one row per source with an optional `disabled_at`
  timestamp and note. A disabled source performs no new automatic imports;
  its historical records remain searchable and visible.
- `source_events` — an append-only audit log of enable, disable and removal
  actions, with a timestamp and detail.

Neither table contains message content or credentials.

## Catalog version 3: corrected FTS delete trigger

The version 2 delete and update triggers used external-content FTS5 syntax
on the contentful `record_search` table, so deleting a catalog record raised
`SQL logic error`. Version 3 replaces them with plain
`DELETE FROM record_search WHERE rowid = old.rowid`, which is correct for a
contentful table. Existing catalogs are repaired on next open; search rows
stay consistent.

## Catalog version 4: revisions and attachments

Version 4 adds five columns to `records`:

- `updated_at` — a declared post/comment update timestamp.
- `revision_kind` — `post_update` or `comment_update` when an update
  timestamp was present.
- `revision_key` and `revision_index` — a grouping key and import-order index
  for versions of the same post/comment.
- `attachments_json` — normalized attachment metadata, defaulting to `[]`.

The migration is additive; existing catalog records keep their identifiers,
search rows, source-file references and original JSON. A new
`records_revision_key` index supports grouping versions.

## Catalog version 5: attachment search text

Version 5 adds `attachments_text` to `records` and rebuilds the FTS5
`record_search` index with `body`, `actor` and `attachments_text`. A
migration callable flattens each record's stored `attachments_json` into
bounded searchable text before the index is repopulated.

Attachment metadata is now searchable in `facebook search`, unified search
and advanced text rules. The original attachment files are still not copied,
and the stored JSON remains the authoritative metadata.

## Research version 2: journal entries

Version 2 adds two tables to `research.sqlite3`:

- `journal_entries` holds the current version of each user-authored entry:
  title, body, an optional event date, creation/update timestamps, a
  revision counter and a soft-deletion timestamp.
- `journal_revisions` is append-only. Every create and every changed update
  writes one row, so an edit never replaces earlier text. An unchanged save
  writes nothing.

Journal entries are retrospective user records, not preserved evidence.
They live in the research overlay, are never merged into `archive.sqlite3`
or the raw originals, and soft deletion keeps every revision available for
inspection and restore. The migration is additive; existing workspaces,
tags, rules, fields and reports are untouched.

## Research version 3: evidence collections

Version 3 adds:

- `collections` — named, described evidence sets inside a workspace. Deleting a
  workspace cascades to its collections.
- `collection_items` — references to preserved records (`email` by SHA-256,
  `catalog` by record id) plus an optional note and the time added. Items are
  unique per collection; re-adding a record updates its note.

Items are references only. No message body, attachment or original bytes are
copied into the research overlay, and deleting a collection never deletes an
archived record. If a referenced record has been removed, the collection
still lists the item and marks it missing rather than silently dropping it.
Manifests (Markdown or JSON) contain the identifiers, titles, notes and
limitations, not the record contents.

## Research version 4: report drafts

Version 4 adds `report_drafts`: a title, notes, timestamps and a reference to
one collection, with `ON DELETE CASCADE` from the collection. Drafts are user
annotations in the research overlay; they do not copy record contents.

Exporting a draft renders a chronology ordered by declared date (unknown
dates last), the draft notes, an evidence-gaps section for referenced records
that no longer exist, and explicit limitations. Deleting a collection removes
its drafts; deleting a draft leaves the collection, its notes and every
archived record untouched.

## Research version 5: saved advanced queries

Version 5 adds `advanced_queries`: a workspace-scoped name, description,
serialized boolean query tree, selected sources and timestamps. Names are
unique per workspace; saving an existing name updates it. Deleting a
workspace cascades to its saved queries.

The query tree is stored as JSON only after the IPC boundary validates it and
requires a group root, so a saved query can be loaded back into the graphical
builder. Saved queries are user annotations in the research overlay; they do
not contain record contents and do not modify the archive or catalog.

## Research version 6: research conversations

Version 6 adds `research_conversations` and `research_turns`:

- `research_conversations` holds a workspace-scoped title and timestamps.
  Deleting a workspace cascades to its conversations.
- `research_turns` stores user questions and assistant answers in order, with
  the validated request, the full derived answer object (including evidence
  identifiers and citations), the model name and a timestamp. Deleting a
  conversation cascades to its turns.

Conversations are derived interpretation stored only in the research
overlay. They never copy evidence bodies into the overlay, never modify
`archive.sqlite3` or the catalog, and deleting them never deletes a source
record. Answers retain the evidence identifiers supplied at inference time so
a later reader can inspect what supported each claim.

## Inspecting and migrating

Opening the archive at all (`dispatch`, `dispatch gui`, the desktop shell)
migrates automatically, under the archive write lock. If the database
already contains data, an automatic snapshot is written first to
`archive.v<version>.<UTC timestamp>.backup.sqlite3` (a suffix is added if
that name exists). A brand-new database needs no snapshot. If another
process holds the archive lock, an up-to-date archive is still opened
read-only; a pending migration waits instead of racing.

To inspect first, or to migrate with a snapshot:

```sh
# Report versions and pending steps; changes nothing
python3 dispatch.py --archive ~/HB_Mail_Archive migrate --dry-run

# Migrate every database, writing a pre-migration snapshot first
python3 dispatch.py --archive ~/HB_Mail_Archive migrate

# Migrate without writing snapshots
python3 dispatch.py --archive ~/HB_Mail_Archive migrate --no-snapshot
```

Output reports `from`, `to`, `applied` versions and the snapshot path for
each database.

## Snapshots and rollback

With snapshots enabled (the default), each database that already contains
data is copied through SQLite's backup API before it is modified. The
explicit `migrate` command names the copy
`<name>.v<version>.backup.sqlite3`; opening the archive normally writes
`archive.v<version>.<UTC timestamp>.backup.sqlite3` so repeated opens never
replace an earlier snapshot. The copy has the pre-migration version and
contents.

To roll back:

1. Close every HB Continuum window and stop scheduled synchronization
   (`python3 dispatch.py --archive ~/HB_Mail_Archive schedule uninstall`).
2. Copy the archive directory to a safe place.
3. Replace `archive.sqlite3` (or the affected database) with the snapshot:
   `cp archive.v0.backup.sqlite3 archive.sqlite3`.
4. Run `dispatch verify` to confirm original message bytes still match.

Snapshots are only taken when a migration actually applies; re-running
`migrate` on an up-to-date archive writes nothing.

## Backup recommendations

Schema snapshots are a migration safety net, not a backup strategy. Use
`python3 dispatch.py --archive <archive> backup <destination>` for a full,
verified snapshot (`raw/` plus databases and configuration) and
`verify-backup` to re-check it later; see `docs/ARCHIVE_HARDENING.md`.
Store backups on encrypted storage and test restoring them. Migration
snapshots contain no `raw/` files, so they cannot reconstruct an archive on
their own.

## Consolidating several archives

Combining an old HB Dispatch archive, a Facebook-era catalog and a current
archive means one destination must hold all of their history. Consolidation
therefore always builds a **new** archive and never converts a source in place.

```sh
# 1. Look at every source. Read-only; encrypted sources need a password.
python3 dispatch.py --archive ~/Archive consolidate inspect ~/OldA ~/OldB

# 2. Plan the merge: dedupe accounting, name collisions, space estimate.
python3 dispatch.py --archive ~/Archive consolidate preview ~/OldA ~/OldB --out ~/Merged

# 3. Build it. Prompts for confirmation unless --yes is given.
python3 dispatch.py --archive ~/Archive consolidate execute ~/OldA ~/OldB \
    --out ~/Merged --encrypt
```

What the migration guarantees:

- **Sources are only ever read.** Every source connection is opened `mode=ro`
  with `PRAGMA query_only`, and a source is never written, rekeyed or repaired.
- **Identical content is stored once.** Messages are re-ingested from their
  preserved copies, so identical bytes collapse onto one row; preserved objects
  are re-sealed under the destination's own content key and deduplicated by
  content hash. Ciphertext never crosses archives, so no relationship between
  two private archives is exposed by the merge.
- **Identifiers stay put where they can.** Message identity is the SHA-256 of the
  message, catalog records and source files are content-addressed, so those
  survive unchanged. Integer ids that must change (journal entries, collections,
  dossiers, research conversations, entity ids) are recorded in an explicit map
  inside the destination, and every dependent reference — collection items,
  dossier items, aliases, mentions — is rewritten through it.
- **Nothing user-authored is merged silently.** Two archives can both contain a
  dossier called "Ledger". Both are kept; the second is renamed to
  `Ledger [<source>]` and the rename is reported. Identical journal notes are
  recognised by their content and are not duplicated.
- **Interruption is recoverable.** Progress is recorded per source and per stage
  inside the destination's own catalog database (never in a plaintext file next
  to an encrypted archive). Re-running the same command resumes and never
  duplicates run history, research material or preserved objects.
- **The destination is validated before it is offered.** The report covers
  `PRAGMA integrity_check`, `PRAGMA foreign_key_check`, message/record/index
  coverage and full verification of every preserved object.
- **The active archive is never switched.** The command prints the report and
  stops. Point `--archive` (or the desktop app) at the new directory yourself
  once you are satisfied.

Consolidating encrypted sources requires their passwords and produces a
destination that is either encrypted (`--encrypt`) or not — never a silent
decryption. Unlock an encrypted source and destination with
`python3 dispatch.py --archive <archive> encryption-unlock`.

Keep the originals. Consolidation does not delete, rekey or modify a source, so
the old archives remain usable with the build that created them.

## Adding a migration

1. Add the next integer version to `MIGRATIONS` in `migrations.py` for the
   affected database, using idempotent statements.
2. Prefer additive changes; avoid `DROP`/`ALTER` that discards data, and
   never reuse a version number.
3. Add a test in `tests/test_migrations.py` that builds the previous schema
   with representative rows, applies the migration, and asserts the data
   survives and the version advances.
4. Update this document and `docs/engineering/IMPLEMENTATION_STATUS.md`.

## Engine version compatibility

HB Continuum contains its own email ingestion engine; a separate Dispatch
installation is not required and no AI or cloud service is needed. Never point
two engine versions at the same writable database, and do not share one archive
between versions whose schema compatibility has not been verified.

To move records between installations, export or copy the original EML files
and import them into a separate archive. Importing EML does not carry mailbox
provenance or research overlays, so keep a verified backup and confirm record
counts before relying on the result.
