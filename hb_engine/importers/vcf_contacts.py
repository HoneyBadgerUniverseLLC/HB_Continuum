# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""vCard (``.vcf``) importer.

A contacts export is the one place where a name/address pairing is asserted by
the user rather than guessed from message headers, so aliases seeded here are
stored with ``confidence='verified'``. Nothing else about the archive changes:
no message, document or catalog record is touched.
"""
from __future__ import annotations

from pathlib import Path

from .base import (ArchiveContext, ImportPreview, ImportReport, candidate_files,
                   sha256_bytes)

SUFFIXES = ('.vcf', '.vcard')


def _unfold(text: str) -> list[str]:
    normalised = text.replace('\r\n', '\n').replace('\r', '\n')
    lines: list[str] = []
    for line in normalised.split('\n'):
        if line[:1] in (' ', '\t') and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    return lines


def _decode(value: str) -> str:
    return (value.replace('\\n', '\n').replace('\\N', '\n')
            .replace('\\,', ',').replace('\\;', ';').replace('\\\\', '\\'))


def _split_property(line: str):
    head, _, value = line.partition(':')
    if not head:
        return None, {}, ''
    parts = head.split(';')
    group = None
    name = parts[0]
    if '.' in name:
        group, _, name = name.partition('.')
    params = {}
    for part in parts[1:]:
        if '=' in part:
            key, _, val = part.partition('=')
            params[key.strip().upper()] = val.strip()
    return name.strip().upper(), params, value


def parse_contacts(text: str, path: str) -> tuple[list[dict], list[str]]:
    """Parse vCard text into normalised contact dictionaries."""
    contacts: list[dict] = []
    warnings: list[str] = []
    current: dict | None = None
    for line in _unfold(text):
        stripped = line.strip()
        upper = stripped.upper()
        if upper == 'BEGIN:VCARD':
            current = {'path': path, 'emails': [], 'phones': [], 'names': []}
            continue
        if upper == 'END:VCARD':
            if current is not None:
                if not (current.get('formatted') or current['emails'] or current['names']):
                    warnings.append(f'{path}: skipped a vCard with no name or address')
                else:
                    contacts.append(current)
            current = None
            continue
        if current is None or not stripped:
            continue
        name, params, value = _split_property(line)
        if not name:
            continue
        if name == 'FN':
            current['formatted'] = _decode(value).strip()
        elif name == 'N':
            pieces = [_decode(part).strip() for part in value.split(';')]
            pieces = [piece for piece in pieces if piece]
            if pieces:
                current['names'].append(' '.join(pieces))
        elif name == 'NICKNAME':
            for nick in _decode(value).split(','):
                if nick.strip():
                    current['names'].append(nick.strip())
        elif name == 'EMAIL':
            address = _decode(value).strip().lower()
            if '@' in address:
                current['emails'].append(address)
            elif address:
                warnings.append(f'{path}: ignored a malformed email value')
        elif name == 'TEL':
            number = _decode(value).strip()
            if number:
                current['phones'].append(number)
        elif name == 'ORG':
            org = _decode(value.split(';')[0]).strip()
            if org:
                current['org'] = org
        elif name == 'UID':
            current['uid'] = value.strip()
    return contacts, warnings


def _record_id(contact: dict, index: int) -> str:
    keys = [contact.get('formatted') or '', *contact['emails'], *contact['names']]
    return sha256_bytes(('vcf|' + '|'.join(keys) + f'|{index}').encode())


class VcfContactsImporter:
    name = 'vcf'
    description = 'vCard (.vcf) contacts from Google, iCloud, Android or Outlook exports'

    def detect(self, path: Path) -> bool:
        files = candidate_files(path, SUFFIXES)
        if files:
            return True
        target = Path(path).expanduser()
        if target.is_file() and target.suffix.lower() not in SUFFIXES:
            try:
                head = target.read_bytes()[:2048].decode('utf-8', 'replace')
            except OSError:
                return False
            return 'BEGIN:VCARD' in head.upper()
        return False

    def _read(self, path: Path):
        files = candidate_files(Path(path), SUFFIXES)
        contacts: list[dict] = []
        warnings: list[str] = []
        for file in files:
            try:
                raw = file.read_bytes()
            except OSError as exc:
                warnings.append(f'{file}: {exc.strerror or type(exc).__name__}')
                continue
            if len(raw) > 64 * 1024 * 1024:
                warnings.append(f'{file}: contact file is larger than the 64 MiB limit')
                continue
            parsed, file_warnings = parse_contacts(raw.decode('utf-8', 'replace'), str(file))
            contacts.extend(parsed)
            warnings.extend(file_warnings)
        return files, contacts, warnings

    def preview(self, path: Path, ctx: ArchiveContext | None = None) -> ImportPreview:
        files, contacts, warnings = self._read(path)
        with_email = sum(1 for contact in contacts if contact['emails'])
        return ImportPreview(
            importer=self.name, path=str(path), files=len(files), records=len(contacts),
            supported=bool(contacts), warnings=warnings,
            detail={'with_email': with_email, 'without_email': len(contacts) - with_email,
                    'files': [str(file) for file in files]})

    def ingest(self, path: Path, ctx: ArchiveContext) -> ImportReport:
        from ..db import connect as db_connect
        files, contacts, warnings = self._read(path)
        report = ImportReport(importer=self.name, path=str(path), files=len(files),
                              records=len(contacts), warnings=warnings)
        if not contacts:
            return report
        archive_path = Path(ctx.root) / 'archive.sqlite3'
        if not archive_path.is_file():
            raise ValueError('contacts need an archive with an entities registry; '
                             'create the archive first')
        db = db_connect(str(archive_path), timeout=30)
        try:
            for index, contact in enumerate(contacts):
                if ctx.cancelled:
                    report.cancelled = True
                    break
                try:
                    entity_id = self._seed(db, contact)
                    if entity_id is None:
                        report.skipped += 1
                        continue
                    report.imported += 1
                except (ValueError, TypeError) as exc:
                    report.errors.append({'name': contact.get('formatted', ''),
                                          'error': type(exc).__name__ + ': ' + str(exc)})
        finally:
            db.close()
        return report

    def _seed(self, db, contact: dict):
        """Return the entity a verified contact belongs to, creating it once."""
        from ..entities import _now
        canonical = (contact.get('formatted')
                     or (contact['emails'][0] if contact['emails'] else None)
                     or (contact['names'][0] if contact['names'] else None))
        if not canonical:
            return None
        email_address = contact['emails'][0] if contact['emails'] else None
        entity_id = None
        if email_address:
            row = db.execute(
                'SELECT entity_id FROM entity_aliases WHERE alias_value=? AND alias_type=?',
                (email_address, 'email')).fetchone()
            if row:
                entity_id = int(row[0])
        if entity_id is None:
            db.execute('INSERT OR IGNORE INTO entities(canonical_name, entity_type, '
                       'created_at) VALUES(?,?,?)', (canonical, 'person', _now()))
            row = db.execute(
                'SELECT entity_id FROM entities WHERE canonical_name=? AND entity_type=?',
                (canonical, 'person')).fetchone()
            if row is None:
                return None
            entity_id = int(row[0])
        with db:
            for address in contact['emails']:
                self._alias(db, entity_id, address, 'email')
            for name in [contact.get('formatted') or '', *contact['names']]:
                if name:
                    self._alias(db, entity_id, name, 'name')
            for phone in contact['phones']:
                self._alias(db, entity_id, phone, 'phone')
        return entity_id

    @staticmethod
    def _alias(db, entity_id: int, value: str, alias_type: str) -> None:
        row = db.execute(
            'SELECT entity_id FROM entity_aliases '
            'WHERE alias_value=? AND alias_type=?', (value, alias_type)).fetchone()
        if row is None:
            db.execute('INSERT INTO entity_aliases(entity_id, alias_value, alias_type, '
                       'confidence) VALUES(?,?,?,?)',
                       (entity_id, value, alias_type, 'verified'))
            return
        if int(row[0]) == entity_id:
            db.execute('UPDATE entity_aliases SET confidence=? WHERE alias_value=? '
                       'AND alias_type=?', ('verified', value, alias_type))
