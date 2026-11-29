# Facebook import

HB Continuum imports **user-obtained** Facebook JSON exports. It never
scrapes Facebook, never requires account credentials, and never uploads any
imported material. The source is an export the user has already downloaded
from Facebook's "Download Your Information" feature.

## What is imported

The importer recognizes six categories today:

- **Posts** — `your_posts_*.json`, `posts.json`, and group posts via
  `your_posts_in_groups.json` / `group_posts.json`.
- **Comments** — `comments.json` and `your_comments_in_groups.json`.
- **Messages** — `messages/inbox/<conversation>/message_*.json`.
- **Events** — `your_events.json` / `events.json` (name, description, and
  `start_timestamp`).
- **Photos/videos** — `your_videos.json`, `your_photos.json`, and
  `photos_and_videos/*.json` (title, description, `creation_timestamp`).
- **Reactions** — `likes_and_reactions/*.json` (reaction type and actor).

Each record is stored in the source-independent catalog
(`catalog.sqlite3`) with:

- `source_type` = `facebook`.
- `source_key` — the conversation title for messages, or the export list
  key for posts/comments (so group posts and timeline posts stay distinct).
- `record_kind` — `post`, `comment`, or `message`.
- `actor` — the sender for messages, the reaction actor for reactions, and
  the comment author for comments when the export declares it; posts have no
  actor because the export identifies them as the account owner's.
- `occurred_at` and `occurred_precision` — normalized UTC timestamp and
  `second`, `ms`, or `unknown`.
- `body` — extracted text.
- `original_json` — the original record object, preserved verbatim.
- `updated_at` — the latest declared `update_timestamp`, `update_timestamp_ms`,
  `updated_timestamp` or `edited_timestamp` found in the record data.
- `revision_kind` — `post_update` or `comment_update` when an update
  timestamp was present; otherwise null.
- `revision_key` and `revision_index` — a deterministic grouping key and an
  import-order index for post/comment versions that share a source key and
  original timestamp. Distinct content versions remain separate records.
  The catalog record detail lists the other stored versions and lets you
  open each one without merging their text.
- `attachments_json` — normalized attachment metadata, up to 100 entries per
  record. Media files themselves are not copied.

## Provenance

The original export files are **not** copied or modified. The catalog
records each source file's SHA-256, path, size, and import time in
`source_files`, and every record keeps its original JSON. A record is
addressable by `sha256(source_key + canonical JSON)`.

## Commands

```sh
python3 dispatch.py --archive ~/HB_Continuum facebook preview ~/facebook-export
python3 dispatch.py --archive ~/HB_Continuum facebook import ~/facebook-export
python3 dispatch.py --archive ~/HB_Continuum facebook search "receipt"
python3 dispatch.py --archive ~/HB_Continuum facebook list --kind event --limit 50
python3 dispatch.py --archive ~/HB_Continuum facebook verify
python3 dispatch.py --archive ~/HB_Continuum facebook reindex
```

The desktop **Import** tab offers the same preview and import, choosing
either individual JSON files or the export folder; the import runs as a
background job with per-file progress. The **Health** tab reports catalog
consistency alongside the email archive and offers **Reindex catalog**.

`preview` reports files discovered, recognized categories, estimated record
counts, and unsupported files. `import` is idempotent: re-running it skips
files already imported (matched by SHA-256), so interrupted imports resume
safely and overlapping exports are deduplicated per record. `search` runs a
full-text query over imported record text; `list` browses records filtered
by `--kind` and `--actor`.

## Consistency and repair

`verify` is a read-only report on `catalog.sqlite3`: SQLite's quick check,
foreign-key errors, record and source-file counts, disagreement between the
stored records and the FTS index, duplicate index rows, index rows whose
indexed text no longer matches the stored record, records whose source file
is missing, and unreadable attachment metadata. It exits non-zero when a
problem is found, and does not migrate or write to the catalog.

`reindex` rebuilds the record FTS index from the stored `records` rows. The
migration triggers normally keep the index in step, so this is a repair path
for a drifted or partly rebuilt index. Search text is derived from stored
data, so rebuilding does not alter records or provenance.

## Counting semantics

- `files_discovered` — JSON files found after expanding directories (hidden
  files are skipped).
- `files_imported` — files whose records were committed in this run.
- `files_skipped` — files whose SHA-256 was already in the catalog.
- `files_unsupported` — files of a recognized-but-unimplemented category
  (e.g. events, media, reactions). These are not recorded, so a future
  importer can process them.
- `records_encountered` — candidate record objects found in supported files.
- `records_imported` — new records inserted.
- `records_duplicate` — records already present (overlapping exports).
- `records_unsupported` — items in supported files that could not be
  normalized (e.g. non-object entries).
- `records_revised` — inserted records that carried a declared update
  timestamp.
- `attachments_indexed` — normalized attachment metadata entries stored on
  inserted records.
- `parse_errors` — files that failed JSON/UTF-8 parsing.

## How a JSON file is classified

Exports do not label their files, so the importer has to decide what each one
holds. It reads the **whole words** in the file name first — `likes.json` and
`likes_and_reactions.json` are reactions, `your_photos.json` is media,
`your_posts_1.json` and `group_posts.json` are posts — so a name that merely
contains those letters (`likely_stories.json`) is not misread.

An unfamiliar name only becomes posts when the list actually looks like records:
at least one object with a timestamp **and** something content-like (text,
attachments, a title or a description). Friend lists, blocked accounts, search
history and ad interests therefore stay **preserved but unindexed** rather than
becoming thousands of empty posts. Nothing is deleted: Preserve mode still keeps
the original file, which is exactly the difference between preservation coverage
and index coverage.

## Limitations

- Only posts, comments, messages, events, photos/videos, and reactions are
  imported. Some newer reaction layouts are detected where the shape matches;
  unrecognized shapes are reported as unsupported, and their entries are counted
  in `records_unsupported` so the totals never claim the file was empty.
- Facebook exports often contain only the latest text plus an update
  timestamp. HB Continuum preserves that timestamp and keeps distinct
  exported versions as separate records, but it cannot reconstruct text
  that Facebook did not export.
- Attachment metadata is stored, not the attachment files. URIs, names,
  titles, descriptions, thumbnail URIs and timestamps are preserved; media
  files are not downloaded or copied. Attachment names, titles, URIs,
  descriptions, links, places, events, marketplace fields and reaction
  values are included in the catalog FTS index, so `facebook search` and
  unified search can find records by attachment metadata.
- Whole JSON files are parsed into memory; very large single files (many
  hundreds of MB) may be slow or memory-heavy.
- Timestamps are taken as declared by the export; they are not verified
  against any external clock.
- Encoding repairs are not attempted silently. A file that is not valid
  UTF-8/JSON is reported as a parse error and left untouched.
