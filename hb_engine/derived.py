# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Saved derived research, and a deterministic chronological reconstruction.

Model output is not evidence. When a user keeps an analysis, everything needed to
judge it is stored with it: the question, the provider and model, when it was
generated, the retrieval scope, the records consulted, the citations it offered,
and any corrections the user later wrote. Corrections are kept **beside** the
generated text, never merged into it, so the original wording survives.

``chronology`` is the other half of this module and deliberately contains no
model at all: it lists archive records in date order with their identifiers, so
an analysis can cite something that exists.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

MAX_QUESTION = 4000
MAX_ANALYSIS = 200_000
MAX_CORRECTIONS = 20_000
MAX_LIST = 2000


class DerivedError(ValueError):
    """The derived research request is not usable."""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _text(value, name, limit, required=False):
    if value is None and not required:
        return ''
    if not isinstance(value, str):
        raise DerivedError(f'{name} must be text')
    text = value.strip()
    if required and not text:
        raise DerivedError(f'{name} is required')
    if len(text) > limit:
        raise DerivedError(f'{name} is longer than {limit} characters')
    return text


def _jsonable(value, name):
    import json
    try:
        json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):
        raise DerivedError(f'{name} must contain only JSON-serialisable values') from None
    return value


def _list(value, name):
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise DerivedError(f'{name} must be a list')
    if len(value) > MAX_LIST:
        raise DerivedError(f'{name} has more than {MAX_LIST} entries')
    out = []
    for item in value:
        if isinstance(item, dict):
            out.append({str(key): item[key] for key in sorted(item)})
        elif isinstance(item, (str, int)):
            out.append(item)
        else:
            raise DerivedError(f'{name} entries must be text or objects')
    return out


def _row(row):
    keys = ('id', 'question', 'analysis', 'provider', 'model_name', 'generated_at',
            'scope', 'sources', 'citations', 'corrections', 'conversation_id',
            'turn_id', 'workspace', 'created_at', 'updated_at')
    record = dict(zip(keys, row))
    record['kind'] = 'derived'
    record['is_evidence'] = False
    return record


def save(conn, question, analysis, *, model_name='', provider='', generated_at=None,
         scope=None, sources=None, citations=None, corrections='',
         conversation_id=None, turn_id=None, workspace=None):
    """Store one model-generated analysis with its provenance."""
    import json
    question_text = _text(question, 'question', MAX_QUESTION, required=True)
    analysis_text = _text(analysis, 'analysis', MAX_ANALYSIS, required=True)
    now = _now()
    cursor = conn.execute(
        'INSERT INTO derived_research(question,analysis,provider,model_name,'
        'generated_at,scope_json,sources_json,citations_json,corrections,'
        'conversation_id,turn_id,workspace,created_at,updated_at) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (question_text, analysis_text,
         _text(provider, 'provider', 200), _text(model_name, 'model_name', 200),
         _text(generated_at, 'generated_at', 64) or now,
         json.dumps(_jsonable(dict(scope or {}), 'scope'), sort_keys=True),
         json.dumps(_jsonable(_list(sources, 'sources'), 'sources'), sort_keys=True),
         json.dumps(_jsonable(_list(citations, 'citations'), 'citations'), sort_keys=True),
         _text(corrections, 'corrections', MAX_CORRECTIONS),
         conversation_id, turn_id, workspace, now, now))
    conn.commit()
    return get(conn, int(cursor.lastrowid))


def get(conn, research_id):
    row = conn.execute(
        'SELECT id,question,analysis,provider,model_name,generated_at,scope_json,'
        'sources_json,citations_json,corrections,conversation_id,turn_id,workspace,'
        'created_at,updated_at FROM derived_research WHERE id=?',
        (int(research_id),)).fetchone()
    if row is None:
        raise DerivedError(f'no derived research with id {research_id}')
    import json
    values = list(row)
    for index, key in ((6, 'scope'), (7, 'sources'), (8, 'citations')):
        try:
            values[index] = json.loads(values[index] or 'null')
        except ValueError:
            values[index] = None
    return _row(values)


def list_derived(conn, limit=50):
    import json
    rows = conn.execute(
        'SELECT id,question,analysis,provider,model_name,generated_at,scope_json,'
        'sources_json,citations_json,corrections,conversation_id,turn_id,workspace,'
        'created_at,updated_at FROM derived_research '
        'ORDER BY generated_at DESC, id DESC LIMIT ?',
        (max(1, min(int(limit), 500)),)).fetchall()
    out = []
    for row in rows:
        values = list(row)
        for index in (6, 7, 8):
            try:
                values[index] = json.loads(values[index] or 'null')
            except ValueError:
                values[index] = None
        out.append(_row(values))
    return out


def add_correction(conn, research_id, text):
    """Append the user's correction beside the generated text."""
    record = get(conn, research_id)
    addition = _text(text, 'correction', 4000, required=True)
    merged = (record['corrections'] + '\n\n' + addition).strip()
    if len(merged) > MAX_CORRECTIONS:
        raise DerivedError('corrections are too long')
    conn.execute('UPDATE derived_research SET corrections=?, updated_at=? WHERE id=?',
                 (merged, _now(), record['id']))
    conn.commit()
    return get(conn, record['id'])


def delete(conn, research_id):
    record = get(conn, research_id)
    conn.execute('DELETE FROM derived_research WHERE id=?', (record['id'],))
    conn.commit()
    return {'deleted': record['id']}


def export_markdown(record):
    """Render one analysis with its provenance, clearly marked as derived."""
    lines = [f"# {record['question']}", '',
             '> **Derived research.** Generated by a model, not a historical record. '
             'Not evidence. Corrections are the user\'s own notes.', '',
             f"- Generated: {record['generated_at']}",
             f"- Model: {record['model_name'] or 'unknown'}"
             + (f" via {record['provider']}" if record['provider'] else ''),
             f"- Records consulted: {len(record['sources'] or [])}",
             f"- Citations offered: {len(record['citations'] or [])}", '']
    if record['scope']:
        scope = ', '.join(f'{key}={value}' for key, value in sorted(record['scope'].items()))
        lines.extend([f'- Retrieval scope: {scope}', ''])
    lines.extend(['## Analysis', '', record['analysis'], ''])
    if record['citations']:
        lines.append('## Citations')
        lines.append('')
        for citation in record['citations']:
            if isinstance(citation, dict):
                label = citation.get('title') or citation.get('record_id') or 'record'
                lines.append(f"- {label}")
            else:
                lines.append(f'- {citation}')
        lines.append('')
    if record['corrections']:
        lines.extend(['## Corrections', '', record['corrections'], ''])
    return '\n'.join(lines).rstrip() + '\n'


def chronology(root, *, after=None, before=None, sources=('email', 'facebook', 'document'),
               limit=500, order='asc'):
    """Archive records in date order with their identifiers.

    No model is involved. This is the deterministic skeleton a reconstruction is
    written against, so every dated claim in an analysis can point at a record
    that exists. Undated records are excluded unless no range is given, in which
    case they sort last, exactly as the timeline does.
    """
    from .catalog import Catalog
    from .dispatch import Archive
    start_epoch = _epoch(after)
    stop_epoch = _epoch(before)
    wanted = [name for name in sources]
    items = []
    archive = Archive(Path(root))
    try:
        if 'email' in wanted:
            sql = 'SELECT hash,subject,sender,date,sort_ts FROM messages'
            clauses, params = [], []
            if start_epoch is not None:
                clauses.append('sort_ts>=?')
                params.append(start_epoch)
            if stop_epoch is not None:
                clauses.append('sort_ts<?')
                params.append(stop_epoch)
            if clauses:
                sql += ' WHERE ' + ' AND '.join(clauses)
            for digest, subject, sender, date, sort_ts in archive.db.execute(sql, params):
                items.append({'source': 'email', 'record_id': digest,
                              'kind': 'message', 'title': subject or '',
                              'actor': sender or '', 'date': date or '',
                              'is_evidence': True, '_epoch': sort_ts})
    finally:
        archive.db.close()
    others = [name for name in wanted if name != 'email']
    if others:
        catalog = Catalog(Path(root))
        try:
            marks = ','.join('?' for _ in others)
            rows = catalog.db.execute(
                'SELECT record_id,record_kind,actor,occurred_at,body,source_type '
                f'FROM records WHERE source_type IN ({marks})', others).fetchall()
        finally:
            catalog.close()
        for record_id, kind, actor, occurred_at, body, source_type in rows:
            moment = _epoch(occurred_at) if occurred_at else None
            if start_epoch is not None and (moment is None or moment < start_epoch):
                continue
            if stop_epoch is not None and (moment is None or moment >= stop_epoch):
                continue
            items.append({'source': source_type, 'record_id': record_id, 'kind': kind,
                          'title': (body or '').strip()[:160], 'actor': actor or '',
                          'date': occurred_at or '', 'is_evidence': True,
                          '_epoch': moment})
    items.sort(key=lambda item: (item['_epoch'] is None,
                                 item['_epoch'] or 0, item['record_id']),
               reverse=str(order).lower() == 'desc')
    trimmed = items[:max(1, min(int(limit), 2000))]
    for item in trimmed:
        item.pop('_epoch', None)
    return {'count': len(trimmed), 'total_considered': len(items),
            'order': 'desc' if str(order).lower() == 'desc' else 'asc',
            'sources': list(sources), 'records': trimmed,
            'note': 'records only; derived research is never part of a chronology'}


def _epoch(value):
    """Epoch seconds from an ISO date, a datetime or a number."""
    if value in (None, ''):
        return None
    if isinstance(value, bool):
        raise DerivedError(f'{value!r} is not a date')
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp())
    except ValueError:
        raise DerivedError(f'{value!r} is not an ISO date or epoch') from None
