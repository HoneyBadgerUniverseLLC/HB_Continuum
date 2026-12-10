# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Structured personal-log importer for normalised JSONL and CSV files.

The file must declare its own mapping so nothing is guessed: a JSONL header
line (``{"_mapping": {...}}``) or a CSV header row using the canonical column
names below. Columns are:

``timestamp``  ISO 8601 or epoch seconds (required)
``text``       the record body (required)
``title``      short label, defaults to the first line of the text
``actor``      who the record belongs to
``kind``       free-form label such as ``note``, ``sleep`` or ``purchase``
``tags``       comma-separated tags, indexed with the body

Anything else is preserved in the record's original JSON so a future importer
can widen the mapping without losing data.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path

from .base import (ArchiveContext, ImportPreview, ImportReport, candidate_files,
                   sha256_bytes)

SUFFIXES = ('.jsonl', '.ndjson', '.csv')
FIELDS = ('timestamp', 'text', 'title', 'actor', 'kind', 'tags')


def _epoch(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _iso_from_epoch(epoch):
    if epoch is None:
        return None, None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(), 'second'


def _records_from_jsonl(text: str, path: str) -> tuple[list[dict], list[str], dict[str, str]]:
    records: list[dict] = []
    warnings: list[str] = []
    mapping: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            warnings.append(f'{path}: line {number} is not valid JSON and was skipped')
            continue
        if not isinstance(payload, dict):
            warnings.append(f'{path}: line {number} is not a JSON object and was skipped')
            continue
        if '_mapping' in payload and not records:
            candidate = payload['_mapping']
            if isinstance(candidate, dict):
                mapping = {str(key): str(value) for key, value in candidate.items()}
            continue
        record: dict = {}
        for field in FIELDS:
            source = mapping.get(field, field)
            value = payload.get(source)
            if value is None:
                continue
            record[field] = str(value)
        record['original'] = payload
        records.append(record)
    return records, warnings, mapping


def _records_from_csv(text: str, path: str) -> tuple[list[dict], list[str], dict[str, str]]:
    records: list[dict] = []
    warnings: list[str] = []
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return records, [f'{path}: no CSV header row found'], {}
    mapping: dict[str, str] = {}
    for field in FIELDS:
        for column in reader.fieldnames:
            if column.strip().lower() == field:
                mapping[field] = column
                break
    if 'timestamp' not in mapping or 'text' not in mapping:
        return records, [f'{path}: CSV needs at least timestamp and text columns'], mapping
    for number, row in enumerate(reader, 2):
        record: dict = {}
        for field, column in mapping.items():
            if row.get(column) not in (None, ''):
                record[field] = str(row[column])
        if not record.get('timestamp') or not record.get('text'):
            warnings.append(f'{path}: row {number} is missing timestamp or text')
            continue
        record['original'] = {key: value for key, value in row.items() if key}
        records.append(record)
    return records, warnings, mapping


def _record_id(record: dict) -> str:
    key = '|'.join([record.get('timestamp', ''), record.get('actor', ''),
                    record.get('title', ''), record.get('text', '')])
    return sha256_bytes(('log|' + key).encode())


def _body(record: dict) -> str:
    parts = []
    if record.get('title'):
        parts.append(record['title'])
    parts.append(record.get('text', ''))
    if record.get('tags'):
        parts.append('Tags: ' + record['tags'])
    return '\n'.join(parts)


class StructuredLogImporter:
    name = 'log'
    description = 'Normalised JSONL or CSV personal logs with explicit field mapping'

    def detect(self, path: Path) -> bool:
        for file in candidate_files(Path(path), SUFFIXES):
            try:
                head = file.read_text(encoding='utf-8', errors='replace')[:4096]
            except OSError:
                continue
            if file.suffix.lower() == '.csv':
                header = head.splitlines()[0].lower() if head.splitlines() else ''
                if 'timestamp' in header and 'text' in header:
                    return True
                continue
            for line in head.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except ValueError:
                    return False
                if isinstance(payload, dict) and (
                        'timestamp' in payload or '_mapping' in payload):
                    return True
                return False
        return False

    def _read(self, path: Path):
        files = candidate_files(Path(path), SUFFIXES)
        records: list[dict] = []
        warnings: list[str] = []
        mappings: dict[str, dict[str, str]] = {}
        for file in files:
            try:
                text = file.read_text(encoding='utf-8', errors='replace')
            except OSError as exc:
                warnings.append(f'{file}: {exc.strerror or type(exc).__name__}')
                continue
            if file.suffix.lower() == '.csv':
                parsed, file_warnings, mapping = _records_from_csv(text, str(file))
            else:
                parsed, file_warnings, mapping = _records_from_jsonl(text, str(file))
            for record in parsed:
                record['path'] = str(file)
            records.extend(parsed)
            warnings.extend(file_warnings)
            if mapping:
                mappings[str(file)] = mapping
        return files, records, warnings, mappings

    def preview(self, path: Path, ctx: ArchiveContext | None = None) -> ImportPreview:
        files, records, warnings, mapping = self._read(path)
        undated = sum(1 for record in records if _epoch(record.get('timestamp')) is None)
        return ImportPreview(
            importer=self.name, path=str(path), files=len(files), records=len(records),
            supported=bool(records) and undated == 0, warnings=warnings,
            detail={'undated': undated, 'mapping': mapping,
                    'files': [str(file) for file in files]})

    def ingest(self, path: Path, ctx: ArchiveContext) -> ImportReport:
        from ..catalog import Catalog
        files, records, warnings, mapping = self._read(path)
        report = ImportReport(importer=self.name, path=str(path), files=len(files),
                              records=len(records), warnings=warnings,
                              detail={'mapping': mapping})
        if not records:
            return report
        catalog = Catalog(ctx.root)
        try:
            file_digests: dict[str, str] = {}
            for record in records:
                if ctx.cancelled:
                    report.cancelled = True
                    break
                epoch = _epoch(record.get('timestamp'))
                if epoch is None:
                    report.skipped += 1
                    report.warnings.append(
                        f"{record['path']}: skipped a record with an unreadable timestamp")
                    continue
                occurred, precision = _iso_from_epoch(epoch)
                source_file = record['path']
                if source_file not in file_digests:
                    try:
                        file_digests[source_file] = sha256_bytes(
                            Path(source_file).read_bytes())
                    except OSError as exc:
                        report.errors.append({'path': source_file,
                                              'error': str(exc.strerror or type(exc).__name__)})
                        continue
                digest = file_digests[source_file]
                record_id = _record_id(record)
                title = record.get('title') or (record.get('text') or '').splitlines()[0][:120]
                try:
                    with catalog.db:
                        if not catalog.has_file(digest):
                            catalog.add_file(digest, 'log', Path(source_file).name,
                                             source_file, Path(source_file).stat().st_size,
                                             _now())
                        inserted = catalog.add_record(
                            record_id, 'log', title, record.get('kind') or 'note',
                            record.get('actor'), occurred, precision,
                            _body(record), json.dumps(record['original'], ensure_ascii=False),
                            digest, _now())
                except (OSError, ValueError) as exc:
                    report.errors.append({'path': source_file,
                                          'error': type(exc).__name__ + ': ' + str(exc)})
                    continue
                if inserted:
                    report.imported += 1
                else:
                    report.duplicates += 1
        finally:
            catalog.close()
        return report


def _now():
    return datetime.now(timezone.utc).isoformat()
