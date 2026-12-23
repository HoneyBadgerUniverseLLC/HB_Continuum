# Document import

HB Continuum imports local historical documents into the same
source-independent catalog as email and Facebook records. Documents are
searchable, citeable and available to the Intelligence workspace. Imported
documents can also appear in the Timeline alongside email when **Include
documents** is enabled.

Originals are **not copied, uploaded or modified**. The catalog stores the
file's SHA-256, path, size, modification time and extracted text. Verification
re-hashes the recorded path; if the file has moved or changed, the source is
reported as missing or altered rather than silently trusted.

## Email attachments

PDF and DOCX attachments on imported email messages use the same local
extractors as standalone documents. Their text is added to the message search
index without copying the attachment. If the optional package is absent or the
file cannot be read, the message still imports and the attachment's name and
MIME type remain searchable. Run `dispatch reindex` after installing an
optional extractor: reindex retries PDF/DOCX attachments that still have no
indexed text and were stored by an earlier build.

## Supported formats

| Format | Extractor | Notes |
|---|---|---|
| Plain text (`.txt`) | built in | UTF-8 or UTF-16 with BOM |
| Markdown (`.md`, `.markdown`) | built in | text is indexed as written |
| CSV (`.csv`) | built in | indexed as text; no spreadsheet formulas are executed |
| JSON (`.json`) | built in | must parse; indexed as text |
| PDF (`.pdf`) | optional `pypdf` | per-page text and page references when a text layer exists |
| DOCX (`.docx`) | optional `python-docx` | paragraph and table text; no macros are executed |

When an optional package is absent, the preview says extraction is unavailable
and import reports a failure. The file is not indexed as empty. Scanned PDFs
and supported images can use opt-in OCR with locally installed Tesseract;
PDF OCR also requires Poppler's `pdftoppm`. OCR is disabled by default.
The engine pipes input and rendered pages through memory rather than creating
plaintext staging files. OCR has a 120-second per-document wall-time budget,
bounded subprocess output, and a maximum rendered dimension of 2,000 pixels.
External tools are not sandboxed: this is not a guarantee against their own
memory allocation, filesystem behavior or vulnerabilities. Only use trusted
local tool installations and treat OCR results as potentially inaccurate.

## Limits

- 50 MiB per file.
- 5,000,000 searchable characters per document; longer text is explicitly
  marked truncated in the stored metadata.
- At most 1,000 page references per PDF.
- Hidden files and symbolic links are skipped.
- No embedded macros, scripts or document instructions are executed.

## Behaviour

- **Idempotent:** a file whose SHA-256 is already in the catalog is skipped.
- **Revisions:** a changed file with the same relative label becomes a later
  revision, preserving the earlier record.
- **Provenance:** source path, hash, size, modification time, extractor and
  limitations are stored with the record. The original bytes are not copied.
- **Search:** documents participate in unified search (`document` source),
  the Intelligence workspace, collections, citations and the catalog
  source-independent search. The advanced Boolean builder's catalog scope
  includes documents and offers a documents-only source scope.
- **Source management:** the `document` catalog source can be verified,
  disabled or removed through the existing Sources workflow. Removal deletes
  catalog records and source references, never the original files.
- **Import history:** every run records files seen, records new/existing and
  extraction failures.

## Commands

```sh
python3 dispatch.py documents preview ~/documents
python3 dispatch.py documents import ~/documents
```

The desktop **Import** workspace offers the same file/folder selection,
preview and cancellable background import, with per-file progress.

## Limitations

- Document pages are searchable as one record; the UI does not yet jump to a
  PDF page.
- Layout, images, formatting and embedded objects are not preserved.
- PDF/DOCX extraction is mocked in the automated suite. A qualification run
  against `pypdf` 7.2.0 and `python-docx` 1.2.0 exercised live document and
  email-attachment extraction; those packages are not required by CI.
- The merged Timeline is limited to the first 5,000 entries; sender filters
  remain email-only.
- Exact-byte deduplication does not merge semantically similar documents.

## Survey and import anything

`dispatch.py intake survey <paths…>` and `intake run <paths…>` take a mixed
selection — files or folders — and route each file to the importer that owns it:

| Group | Claimed by |
|---|---|
| `email` | `.eml` files, imported as messages with their own preserved copies |
| `mbox` | `.mbox` / `.mbx` archives |
| `facebook` | JSON inside a recognised export tree (see [FACEBOOK_IMPORT.md](FACEBOOK_IMPORT.md)) |
| `documents` | everything else that is not obviously something else; the documents importer decides what it can index |
| `structured` | `.ics`, `.vcf`, `.log` |
| `unsupported` | compressed archives and JSON outside a recognised export, named with a reason |

`survey` writes nothing — not even the archive directory — and reports:

- files discovered and total source bytes;
- the additional storage Preserve mode would need, measured by hashing the inputs
  and comparing against what the archive already holds;
- which formats can be indexed and which will be preserved without text;
- unsupported files, each with a reason;
- the selected storage mode and whether the archive is encrypted.

`run` imports each group and reports **separate** counts: objects preserved,
records indexed, duplicates already present, entries preserved but not indexed,
and errors. Those numbers are deliberately not added together, because retaining
a file and making it searchable are different promises.

Preserve mode copies originals even when their text cannot be extracted; the
file is archived and reported, not skipped.
