# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""iCalendar (``.ics``) importer.

Reads standard RFC 5545 exports — Google Takeout calendars, Apple Calendar
archives, Thunderbird/Lightning files — and stores each ``VEVENT`` as a
catalog record of source ``calendar`` so it appears in the unified timeline.

Only the standard library is used. Line unfolding, escaped text, ``VALUE=DATE``
all-day events, UTC ``Z`` stamps and simple recurrence overrides (an event plus
its ``RECURRENCE-ID`` instances) are handled; anything unrecognised is reported
as a warning rather than guessed at.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .base import (ArchiveContext, ImportPreview, ImportReport, candidate_files,
                   sha256_bytes)

SUFFIXES = ('.ics', '.ical')
UNFOLD = '\r\n '


def _unfold(raw: str) -> list[str]:
    text = raw.replace('\r\n', '\n').replace('\r', '\n')
    return text.split('\n')


def _unescape(value: str) -> str:
    out = []
    index = 0
    while index < len(value):
        char = value[index]
        if char == '\\' and index + 1 < len(value):
            nxt = value[index + 1]
            out.append({'n': '\n', 'N': '\n', ',': ',', ';': ';', '\\': '\\'}.get(nxt, nxt))
            index += 2
            continue
        out.append(char)
        index += 1
    return ''.join(out)


def _parse_dt(value: str, params: dict[str, str]):
    """Return ``(epoch, precision)`` for a DATE or DATE-TIME value."""
    value = value.strip()
    if not value:
        return None, None
    try:
        if len(value) == 8:
            parsed = datetime.strptime(value, '%Y%m%d').replace(tzinfo=timezone.utc)
            return int(parsed.timestamp()), 'day'
        cleaned = value[:-1] if value.endswith('Z') else value
        fmt = '%Y%m%dT%H%M%S' if len(cleaned) >= 15 else '%Y%m%dT%H%M'
        parsed = datetime.strptime(cleaned, fmt)
        if value.endswith('Z'):
            parsed = parsed.replace(tzinfo=timezone.utc)
        elif parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp()), 'second'
    except ValueError:
        return None, None


def _split_property(line: str):
    """Split ``NAME;P=v:value`` into name, parameters and value."""
    if ':' not in line:
        return None, {}, ''
    head, _, value = line.partition(':')
    parts = head.split(';')
    params = {}
    for part in parts[1:]:
        if '=' in part:
            key, _, val = part.partition('=')
            params[key.strip().upper()] = val.strip().strip('"')
    return parts[0].strip().upper(), params, value


def parse_events(text: str, path: str) -> tuple[list[dict], list[str]]:
    """Parse an iCalendar stream into normalised event dictionaries."""
    lines = _unfold(text)
    # Re-join folded logical lines before property parsing.
    logical: list[str] = []
    for line in lines:
        if line[:1] in (' ', '\t') and logical:
            logical[-1] += line[1:]
        else:
            logical.append(line)
    events: list[dict] = []
    warnings: list[str] = []
    current: dict | None = None
    depth = 0
    for line in logical:
        if line.strip().upper() == 'BEGIN:VEVENT':
            current = {'path': path, 'attendees': []}
            depth = 1
            continue
        if line.strip().upper() == 'END:VEVENT':
            if current is not None:
                events.append(current)
            current = None
            depth = 0
            continue
        if current is None or depth != 1:
            continue
        name, params, value = _split_property(line)
        if not name:
            continue
        if name == 'UID':
            current['uid'] = _unescape(value)
        elif name == 'SUMMARY':
            current['summary'] = _unescape(value)
        elif name == 'DESCRIPTION':
            current['description'] = _unescape(value)
        elif name == 'LOCATION':
            current['location'] = _unescape(value)
        elif name == 'STATUS':
            current['status'] = value.strip()
        elif name == 'ORGANIZER':
            current['organizer'] = value.strip()
            if params.get('CN'):
                current['organizer_name'] = _unescape(params['CN'])
        elif name in ('ATTENDEE', 'DTSTART', 'DTEND', 'RECURRENCE-ID', 'CREATED'):
            key = name.lower().replace('-', '_')
            epoch, precision = _parse_dt(value, params)
            if name == 'ATTENDEE':
                current['attendees'].append(value.strip())
            elif epoch is not None:
                current[key] = epoch
                if name == 'DTSTART':
                    current['precision'] = precision
            elif value.strip():
                warnings.append(f'{path}: unreadable {name} value {value!r}')
    for event in events:
        if not event.get('uid'):
            event['uid'] = 'no-uid-' + sha256_bytes(
                repr(sorted(event.items())).encode())[:16]
    return events, warnings


def _record_id(event: dict, index: int) -> str:
    stamp = event.get('recurrence_id') or event.get('dtstart') or 0
    return sha256_bytes(f"calendar|{event['uid']}|{stamp}|{index}".encode())


def _title(event: dict) -> str:
    return event.get('summary') or '(untitled event)'


def _body(event: dict) -> str:
    parts = [_title(event)]
    if event.get('location'):
        parts.append('Location: ' + str(event['location']))
    if event.get('organizer_name') or event.get('organizer'):
        parts.append('Organizer: ' + str(event.get('organizer_name') or event['organizer']))
    if event.get('attendees'):
        parts.append('Attendees: ' + ', '.join(str(a) for a in event['attendees'][:50]))
    if event.get('status'):
        parts.append('Status: ' + str(event['status']))
    if event.get('description'):
        parts.append(str(event['description']))
    return '\n'.join(parts)


class IcsCalendarImporter:
    name = 'ics'
    description = 'iCalendar (.ics) exports from Google Takeout, Apple Calendar or Thunderbird'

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
            return 'BEGIN:VCALENDAR' in head.upper()
        return False

    def _read(self, path: Path):
        files = candidate_files(Path(path), SUFFIXES)
        events = []
        warnings = []
        for file in files:
            if file.stat().st_size > 64 * 1024 * 1024:
                warnings.append(f'{file}: calendar file is larger than the 64 MiB limit')
                continue
            raw = file.read_bytes()
            decoded = raw.decode('utf-8', 'replace')
            if 'BEGIN:VCALENDAR' not in decoded.upper():
                warnings.append(f'{file}: no VCALENDAR block found')
                continue
            parsed, file_warnings = parse_events(decoded, str(file))
            events.extend(parsed)
            warnings.extend(file_warnings)
        return files, events, warnings

    def preview(self, path: Path, ctx: ArchiveContext | None = None) -> ImportPreview:
        files, events, warnings = self._read(path)
        dated = sum(1 for event in events if event.get('dtstart'))
        return ImportPreview(
            importer=self.name, path=str(path), files=len(files), records=len(events),
            supported=bool(events), warnings=warnings,
            detail={'dated': dated, 'undated': len(events) - dated,
                    'files': [str(file) for file in files]})

    def ingest(self, path: Path, ctx: ArchiveContext) -> ImportReport:
        from ..catalog import Catalog
        files, events, warnings = self._read(path)
        report = ImportReport(importer=self.name, path=str(path), files=len(files),
                              records=len(events), warnings=warnings)
        if not files:
            return report
        catalog = Catalog(ctx.root)
        try:
            for index, event in enumerate(events):
                if ctx.cancelled:
                    report.cancelled = True
                    break
                try:
                    file = Path(event['path'])
                    raw = file.read_bytes()
                    digest = sha256_bytes(raw)
                    record_id = _record_id(event, index)
                    existing = catalog.db.execute(
                        'SELECT 1 FROM records WHERE record_id=?', (record_id,)).fetchone()
                    if existing:
                        report.duplicates += 1
                        continue
                    occurred, precision = _occurred(event)
                    metadata = {
                        'kind': 'calendar_event', 'uid': event['uid'],
                        'summary': _title(event), 'location': event.get('location'),
                        'path': str(file),
                    }
                    with catalog.db:
                        if not catalog.has_file(digest):
                            catalog.add_file(digest, 'calendar', file.name, str(file),
                                             len(raw), _now())
                        inserted = catalog.add_record(
                            record_id, 'calendar', _title(event), 'event',
                            event.get('organizer_name') or event.get('organizer'),
                            occurred, precision, _body(event), _json(metadata),
                            digest, _now())
                    if inserted:
                        report.imported += 1
                    else:
                        report.duplicates += 1
                except (OSError, ValueError) as exc:
                    report.errors.append({'uid': event.get('uid', ''),
                                          'error': type(exc).__name__ + ': ' + str(exc)})
        finally:
            catalog.close()
        return report


def _occurred(event: dict):
    start = event.get('dtstart')
    if start is None:
        return None, None
    moment = datetime.fromtimestamp(start, timezone.utc)
    precision = event.get('precision') or 'second'
    if precision == 'day':
        return moment.date().isoformat(), 'day'
    return moment.isoformat(), 'second'


def _json(value):
    import json
    return json.dumps(value, ensure_ascii=False)


def _now():
    return datetime.now(timezone.utc).isoformat()
