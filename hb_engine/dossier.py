# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Structured dossiers and self-contained evidence binders.

A dossier is an ordered set of evidence pins in the research database. The
pins carry investigator-authored text only: a pinned quote, a note and tags.
Source records are never rewritten, so an exported binder can always be
checked against the digests recorded in the archive itself.

``export`` writes a directory containing an ``index.html`` with inline CSS and
no script, a ``sources/`` tree of verified copies, and ``MANIFEST.sha256`` in
the ``sha256sum -c`` format.
"""
import hashlib
import html
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .catalog import Catalog
from .db import connect as db_connect

DOSSIER_SOURCES = ('email', 'facebook', 'document', 'journal')
EXCERPT_CHARS = 1200
QUOTE_CHARS = 4000
NOTE_CHARS = 20000
TAG_CHARS = 400


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _text(value, limit, field):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError(f'{field} must be text')
    if len(value) > limit:
        raise ValueError(f'{field} must be at most {limit} characters')
    return value


def _name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Dossier name must be non-empty text')
    if len(value) > 200:
        raise ValueError('Dossier name must be at most 200 characters')
    return value.strip()


def _tags(value):
    if isinstance(value, (list, tuple)):
        value = ','.join(str(item) for item in value)
    text = _text(value, TAG_CHARS, 'tags')
    seen = []
    for part in text.split(','):
        tag = part.strip()
        if tag and tag not in seen:
            seen.append(tag)
    return ','.join(seen)


def create(conn, name, workspace='General', summary=''):
    """Create a dossier in *workspace* and return its stored row."""
    clean = _name(name)
    if not conn.execute('SELECT 1 FROM workspaces WHERE name=?', (workspace,)).fetchone():
        raise ValueError('Unknown workspace')
    now = _now()
    try:
        with conn:
            dossier_id = conn.execute(
                'INSERT INTO dossiers(workspace,name,summary,created_at,updated_at) '
                'VALUES(?,?,?,?,?)',
                (workspace, clean, _text(summary, 100000, 'summary'), now, now)).lastrowid
    except sqlite3.IntegrityError:
        raise ValueError('A dossier with that name already exists') from None
    return get(conn, dossier_id)


def get(conn, dossier_id):
    row = conn.execute(
        'SELECT id,workspace,name,summary,created_at,updated_at FROM dossiers '
        'WHERE id=?', (int(dossier_id),)).fetchone()
    if row is None:
        raise ValueError('Unknown dossier')
    keys = ('id', 'workspace', 'name', 'summary', 'created_at', 'updated_at')
    dossier = dict(zip(keys, row))
    dossier['items'] = items(conn, dossier['id'])
    dossier['item_count'] = len(dossier['items'])
    return dossier


def list_dossiers(conn, workspace=None):
    sql = ('SELECT d.id,d.workspace,d.name,d.summary,d.created_at,d.updated_at,'
           'count(i.id) FROM dossiers d '
           'LEFT JOIN dossier_items i ON i.dossier_id=d.id')
    params = ()
    if workspace:
        sql += ' WHERE d.workspace=?'
        params = (workspace,)
    sql += ' GROUP BY d.id ORDER BY d.updated_at DESC, d.name'
    keys = ('id', 'workspace', 'name', 'summary', 'created_at', 'updated_at',
            'item_count')
    return [dict(zip(keys, row)) for row in conn.execute(sql, params)]


def rename(conn, dossier_id, name):
    clean = _name(name)
    with conn:
        changed = conn.execute('UPDATE dossiers SET name=?, updated_at=? WHERE id=?',
                               (clean, _now(), int(dossier_id))).rowcount
    if not changed:
        raise ValueError('Unknown dossier')
    return get(conn, dossier_id)


def set_summary(conn, dossier_id, summary):
    text = _text(summary, 100000, 'summary')
    with conn:
        changed = conn.execute('UPDATE dossiers SET summary=?, updated_at=? WHERE id=?',
                               (text, _now(), int(dossier_id))).rowcount
    if not changed:
        raise ValueError('Unknown dossier')
    return get(conn, dossier_id)


def delete(conn, dossier_id):
    with conn:
        changed = conn.execute('DELETE FROM dossiers WHERE id=?',
                               (int(dossier_id),)).rowcount
    if not changed:
        raise ValueError('Unknown dossier')


def items(conn, dossier_id):
    rows = conn.execute(
        'SELECT id,dossier_id,position,source_type,record_id,pinned_quote,'
        'investigator_note,tags,added_at FROM dossier_items WHERE dossier_id=? '
        'ORDER BY position, id', (int(dossier_id),)).fetchall()
    keys = ('id', 'dossier_id', 'position', 'source_type', 'record_id',
            'pinned_quote', 'investigator_note', 'tags', 'added_at')
    return [dict(zip(keys, row)) for row in rows]


def add_item(conn, dossier_id, source_type, record_id, quote='', note='', tags=''):
    """Pin one record. The dossier stores only investigator-authored text."""
    if source_type not in DOSSIER_SOURCES:
        raise ValueError('source_type must be one of ' + ', '.join(DOSSIER_SOURCES))
    if not isinstance(record_id, str) or not record_id.strip():
        raise ValueError('record_id must be non-empty text')
    dossier = conn.execute('SELECT 1 FROM dossiers WHERE id=?',
                           (int(dossier_id),)).fetchone()
    if dossier is None:
        raise ValueError('Unknown dossier')
    now = _now()
    next_position = conn.execute(
        'SELECT COALESCE(MAX(position), 0) + 1 FROM dossier_items WHERE dossier_id=?',
        (int(dossier_id),)).fetchone()[0]
    try:
        with conn:
            item_id = conn.execute(
                'INSERT INTO dossier_items(dossier_id,position,source_type,record_id,'
                'pinned_quote,investigator_note,tags,added_at) VALUES(?,?,?,?,?,?,?,?)',
                (int(dossier_id), next_position, source_type, record_id.strip(),
                 _text(quote, QUOTE_CHARS, 'quote'), _text(note, NOTE_CHARS, 'note'),
                 _tags(tags), now)).lastrowid
            conn.execute('UPDATE dossiers SET updated_at=? WHERE id=?', (now, int(dossier_id)))
    except sqlite3.IntegrityError:
        raise ValueError('That record is already pinned to this dossier') from None
    return item(conn, item_id)


def item(conn, item_id):
    row = conn.execute(
        'SELECT id,dossier_id,position,source_type,record_id,pinned_quote,'
        'investigator_note,tags,added_at FROM dossier_items WHERE id=?',
        (int(item_id),)).fetchone()
    if row is None:
        raise ValueError('Unknown dossier item')
    keys = ('id', 'dossier_id', 'position', 'source_type', 'record_id',
            'pinned_quote', 'investigator_note', 'tags', 'added_at')
    return dict(zip(keys, row))


def update_item(conn, item_id, quote=None, note=None, tags=None):
    stored = item(conn, item_id)
    values = {
        'pinned_quote': stored['pinned_quote'] if quote is None
        else _text(quote, QUOTE_CHARS, 'quote'),
        'investigator_note': stored['investigator_note'] if note is None
        else _text(note, NOTE_CHARS, 'note'),
        'tags': stored['tags'] if tags is None else _tags(tags),
    }
    with conn:
        conn.execute('UPDATE dossier_items SET pinned_quote=?,investigator_note=?,tags=? '
                     'WHERE id=?',
                     (values['pinned_quote'], values['investigator_note'],
                      values['tags'], int(item_id)))
        conn.execute('UPDATE dossiers SET updated_at=? WHERE id=?',
                     (_now(), stored['dossier_id']))
    return item(conn, item_id)


def remove_item(conn, item_id):
    stored = item(conn, item_id)
    with conn:
        conn.execute('DELETE FROM dossier_items WHERE id=?', (int(item_id),))
        conn.execute('UPDATE dossiers SET updated_at=? WHERE id=?',
                     (_now(), stored['dossier_id']))
    _resequence(conn, stored['dossier_id'])


def move_item(conn, item_id, position):
    """Move one pin to a 1-based position, renumbering the rest."""
    stored = item(conn, item_id)
    order = [row['id'] for row in items(conn, stored['dossier_id'])]
    order.remove(stored['id'])
    target = max(1, min(int(position), len(order) + 1))
    order.insert(target - 1, stored['id'])
    with conn:
        conn.executemany('UPDATE dossier_items SET position=? WHERE id=?',
                         [(index, key) for index, key in enumerate(order, 1)])
        conn.execute('UPDATE dossiers SET updated_at=? WHERE id=?',
                     (_now(), stored['dossier_id']))
    return items(conn, stored['dossier_id'])


def _resequence(conn, dossier_id):
    order = [row['id'] for row in items(conn, dossier_id)]
    with conn:
        conn.executemany('UPDATE dossier_items SET position=? WHERE id=?',
                         [(index, key) for index, key in enumerate(order, 1)])


def _archive_conn(root):
    path = Path(root) / 'archive.sqlite3'
    if not path.is_file():
        return None
    conn = db_connect(str(path), timeout=30)
    conn.execute('PRAGMA query_only=ON')
    return conn


def _email_evidence(root, record_id):
    conn = _archive_conn(root)
    if conn is None:
        return None
    try:
        row = conn.execute('SELECT subject,sender,date,body,sort_ts FROM messages '
                           'WHERE hash=?', (record_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    from .rawstore import RawStore, RawStoreError
    try:
        store = RawStore(root)
        payload = store.read_if_present(record_id)
    except (RawStoreError, OSError):
        payload = None
    return {'title': row[0] or '(no subject)', 'actor': row[1] or '',
            'date': row[2] or '', 'timestamp': row[4],
            'excerpt': (row[3] or '')[:EXCERPT_CHARS],
            'source_bytes': payload, 'source_file': None,
            'expected_digest': record_id}


def _catalog_evidence(root, record_id):
    path = Path(root) / 'catalog.sqlite3'
    if not path.is_file():
        return None
    catalog = Catalog(path.parent)
    try:
        record = catalog.record(record_id)
        if record is None:
            return None
        source_file = None
        expected = record.get('file_hash')
        if record['source_type'] == 'document' and expected:
            row = catalog.db.execute('SELECT path FROM source_files WHERE file_hash=?',
                                     (expected,)).fetchone()
            if row and Path(row[0]).is_file():
                source_file = Path(row[0])
    finally:
        catalog.close()
    return {'title': record['source_key'] or record['record_kind'],
            'actor': record['actor'] or '', 'date': record['occurred_at'] or '',
            'timestamp': _epoch(record['occurred_at']),
            'excerpt': (record['body'] or '')[:EXCERPT_CHARS],
            'source_file': source_file, 'expected_digest': expected}


def _journal_evidence(conn, record_id):
    try:
        entry_id = int(record_id)
    except (TypeError, ValueError):
        return None
    row = conn.execute('SELECT title,body,event_date FROM journal_entries WHERE id=?',
                       (entry_id,)).fetchone()
    if row is None:
        return None
    return {'title': row[0], 'actor': 'journal', 'date': row[2] or '',
            'timestamp': _epoch(row[2]), 'excerpt': (row[1] or '')[:EXCERPT_CHARS],
            'source_file': None, 'expected_digest': None}


def _epoch(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def chronology(conn, dossier_id, root=None):
    """Pins resolved against their sources and ordered chronologically.

    Undated pins keep their curator order at the end, so the sequence is
    deterministic for any dossier.
    """
    dossier = get(conn, dossier_id)
    resolved = []
    for stored in dossier['items']:
        if stored['source_type'] == 'email':
            evidence = _email_evidence(root, stored['record_id']) if root else None
        elif stored['source_type'] == 'journal':
            evidence = _journal_evidence(conn, stored['record_id'])
        else:
            evidence = _catalog_evidence(root, stored['record_id']) if root else None
        entry = dict(stored)
        entry['resolved'] = evidence is not None
        entry['title'] = evidence['title'] if evidence else f'({stored["source_type"]} record)'
        entry['actor'] = evidence['actor'] if evidence else ''
        entry['date'] = evidence['date'] if evidence else ''
        entry['timestamp'] = evidence['timestamp'] if evidence else None
        entry['excerpt'] = evidence['excerpt'] if evidence else ''
        entry['source_file'] = evidence['source_file'] if evidence else None
        entry['source_bytes'] = evidence.get('source_bytes') if evidence else None
        entry['expected_digest'] = evidence['expected_digest'] if evidence else None
        resolved.append(entry)
    resolved.sort(key=lambda item: (item['timestamp'] is None,
                                    item['timestamp'] or 0,
                                    item['position']))
    return {'dossier': dossier, 'items': resolved}


_CSS = """
:root { color-scheme: light dark; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
       margin: 0; padding: 3rem 1.5rem; background: #f7f7f8; color: #1c1c1e; }
main { max-width: 52rem; margin: 0 auto; }
h1 { font-size: 1.9rem; margin: 0 0 .25rem; }
h2 { font-size: 1.15rem; margin: 2.5rem 0 .75rem; border-bottom: 1px solid #d8d8dc;
     padding-bottom: .4rem; }
.meta { color: #5c5c66; font-size: .875rem; margin-bottom: 2rem; }
.summary { white-space: pre-wrap; line-height: 1.6; background: #fff; border: 1px solid #e0e0e4;
           border-radius: .5rem; padding: 1rem 1.25rem; }
ol { padding-left: 1.25rem; }
li { margin-bottom: 1.75rem; }
.entry { background: #fff; border: 1px solid #e0e0e4; border-radius: .5rem; padding: 1rem 1.25rem; }
.entry header { font-weight: 600; margin-bottom: .35rem; }
.badge { display: inline-block; font-size: .7rem; text-transform: uppercase;
         letter-spacing: .04em; color: #4a4a55; background: #ececf0;
         border-radius: .25rem; padding: .1rem .4rem; margin-left: .5rem; }
blockquote { margin: .75rem 0; padding: .5rem .9rem; border-left: 3px solid #9a9aa8;
             background: #fafafc; white-space: pre-wrap; }
.note { white-space: pre-wrap; line-height: 1.55; }
.tags { color: #5c5c66; font-size: .8rem; }
.excerpt { color: #3c3c46; font-size: .875rem; white-space: pre-wrap; max-height: 18rem;
           overflow: hidden; }
a { color: #0a58ca; }
footer { margin-top: 3rem; color: #5c5c66; font-size: .8rem; }
@media (prefers-color-scheme: dark) {
  body { background: #141417; color: #ececf2; }
  .summary, .entry { background: #1c1c21; border-color: #2c2c33; }
  blockquote { background: #202027; border-left-color: #55555f; }
  h2 { border-bottom-color: #2c2c33; }
  .badge { background: #2c2c33; color: #c8c8d2; }
  a { color: #7fb0ff; }
}
"""


def _render_html(dossier, entries):
    escape = html.escape
    parts = ['<!doctype html>', '<html lang="en">', '<head>',
             '<meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width, initial-scale=1">',
             f'<title>{escape(dossier["name"])}</title>',
             f'<style>{_CSS}</style>', '</head>', '<body>', '<main>',
             f'<h1>{escape(dossier["name"])}</h1>',
             f'<p class="meta">Workspace: {escape(dossier["workspace"])} &middot; '
             f'{len(entries)} item(s) &middot; exported {escape(_now())}</p>']
    summary = dossier['summary'].strip()
    parts.append('<h2>Executive summary</h2>')
    parts.append(f'<p class="summary">{escape(summary) if summary else "(no summary recorded)"}</p>')
    parts.append('<h2>Chronology</h2>')
    if not entries:
        parts.append('<p class="summary">No evidence has been pinned to this dossier.</p>')
    parts.append('<ol>')
    for entry in entries:
        parts.append('<li><div class="entry">')
        parts.append(f'<header>{escape(entry["title"])}'
                     f'<span class="badge">{escape(entry["source_type"])}</span></header>')
        when = entry['date'] or 'undated'
        parts.append(f'<div class="meta">{escape(when)}'
                     + (f' &middot; {escape(entry["actor"])}' if entry['actor'] else '')
                     + '</div>')
        if entry['pinned_quote']:
            parts.append(f'<blockquote>{escape(entry["pinned_quote"])}</blockquote>')
        if entry['investigator_note']:
            parts.append('<div class="note"><strong>Investigator note.</strong> '
                         f'{escape(entry["investigator_note"])}</div>')
        if entry['excerpt']:
            parts.append('<details><summary>Source excerpt</summary>'
                         f'<div class="excerpt">{escape(entry["excerpt"])}</div>'
                         '</details>')
        if entry['tags']:
            parts.append(f'<p class="tags">Tags: {escape(entry["tags"])}</p>')
        if entry.get('exported_source'):
            parts.append(f'<p><a href="{escape(entry["exported_source"])}">Preserved copy</a>'
                         f' &middot; <code>{escape(entry["digest"])}</code></p>')
        elif entry['source_type'] == 'email':
            parts.append('<p class="tags">No preserved raw file was found for this record.</p>')
        parts.append('</div></li>')
    parts.append('</ol>')
    parts.append('<footer>Every preserved file listed above is recorded in '
                 '<code>MANIFEST.sha256</code> and can be verified offline with '
                 '<code>sha256sum -c MANIFEST.sha256</code>. Source records were not '
                 'modified by this export.</footer>')
    parts.extend(['</main>', '</body>', '</html>', ''])
    return '\n'.join(parts)


def export(conn, dossier_id, root, out_dir):
    """Write the binder directory and return a report of what was written."""
    target = Path(out_dir).expanduser()
    if target.exists() and any(target.iterdir()):
        raise ValueError('Export destination must be empty or absent')
    target.mkdir(parents=True, exist_ok=True)
    sources_dir = target / 'sources'
    sources_dir.mkdir(exist_ok=True)
    resolved = chronology(conn, dossier_id, root)
    entries = resolved['items']
    written = []
    missing = []
    for index, entry in enumerate(entries):
        entry['exported_source'] = None
        entry['digest'] = ''
        source = entry['source_file']
        payload = entry.get('source_bytes')
        if source is None and payload is None:
            missing.append({'item_id': entry['id'], 'reason': 'no preserved file'})
            continue
        digest = hashlib.sha256(payload).hexdigest() if payload is not None else _sha256(source)
        expected = entry['expected_digest']
        if expected and digest != expected:
            missing.append({'item_id': entry['id'],
                            'reason': 'digest mismatch against the archive record'})
            continue
        if payload is not None:
            suffix = '.eml' if entry['source_type'] == 'email' else ''
        else:
            suffix = Path(source).suffix or ('.eml' if entry['source_type'] == 'email' else '')
        name = f'{index + 1:04d}-{entry["source_type"]}-{digest[:16]}{suffix}'
        if payload is not None:
            (sources_dir / name).write_bytes(payload)
        else:
            shutil.copyfile(source, sources_dir / name)
        entry['exported_source'] = f'sources/{name}'
        entry['digest'] = digest
        written.append(f'sources/{name}')
    index_path = target / 'index.html'
    index_path.write_text(_render_html(resolved['dossier'], entries), encoding='utf-8')
    written.insert(0, 'index.html')
    manifest_lines = [f'{_sha256(target / name)}  {name}' for name in written]
    manifest_path = target / 'MANIFEST.sha256'
    manifest_path.write_text('\n'.join(manifest_lines) + '\n', encoding='utf-8')
    return {'dossier': resolved['dossier']['name'], 'directory': str(target),
            'items': len(entries), 'files': written, 'manifest': 'MANIFEST.sha256',
            'skipped_sources': missing}


def verify_manifest(directory):
    """Check a binder directory against its manifest, like ``sha256sum -c``."""
    base = Path(directory).expanduser()
    path = base / 'MANIFEST.sha256'
    if not path.is_file():
        raise ValueError('No MANIFEST.sha256 in that directory')
    checked = []
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        parts = line.split('  ', 1)
        if len(parts) != 2:
            raise ValueError(f'malformed manifest line: {line!r}')
        digest, name = parts
        candidate = base / name
        if not candidate.is_file():
            raise ValueError(f'missing file listed in the manifest: {name}')
        actual = _sha256(candidate)
        if actual != digest:
            raise ValueError(f'digest mismatch for {name}')
        checked.append(name)
    return {'directory': str(base), 'files': checked, 'verified': True}
