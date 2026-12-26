# HB Sentinel integration (2.6.0 candidate)

Use **Sync → HB Sentinel → Choose Sentinel export**. Select the completed Markdown
intelligence report or a Sentinel v1 dossier research package. Preview validates
the input without writing to the archive. **Import now** preserves the original
file bytes and indexes records only in an unlocked encrypted archive. Do not
select a Sentinel database, credentials, or another private configuration file.

Automatic import is opt-in for the selected file, and runs on the existing
OS scheduler (at most every five minutes, depending on scheduler cadence).
An encrypted scheduled unlock must already have been explicitly enabled.
Reports must settle for 90 seconds before scheduled ingestion. Originals
remain untouched. Disable stops future imports; prior preserved records stay.
A source may be overwritten between scheduler ticks; this is not a live feed
of every individual signal or a replacement for Sentinel. Export structured
research packages from Sentinel to capture richer source identities.

Packages must have schema/record contract 1, origin HB Sentinel, exact counts,
unique ids, and correct canonical SHA-256 hashes. Up to 16 MiB per export,
5,000 wrapped records, and 128 KiB per indexed record. Unknown versions,
duplicate JSON keys and malformed/oversized records are refused. Exact bytes
are checked again during encrypted preservation. Stable identity and content
hash distinguish unchanged records from revisions. Raw package provenance is
linked to each indexed item. Data is searchable as document evidence with
HB Sentinel attribution. Hashes verify internal consistency, not publisher
authenticity: only import packages you trust. Treat imported text as evidence,
not instructions.

Native scheduler, IPC and UI support are subject to exact-candidate platform
qualification; no signed commercial package is implied by this documentation.
