# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Conversation reconstruction from stored headers.

Two mechanisms, kept distinguishable in the output:

``rfc_header``      the message carries ``References`` or ``In-Reply-To`` that
                    resolves to a stored message.
``subject_heuristic`` no usable header, so the message joins a group with the
                    same normalised subject and an overlapping participant
                    inside a bounded time window.

A missing parent is represented by a placeholder node rather than dropped, so a
gap in the archive stays visible instead of silently flattening the tree.
"""

import re
import sqlite3
from datetime import datetime, timezone
from email.parser import BytesHeaderParser
from email.utils import getaddresses
from pathlib import Path
from typing import Any

PLACEHOLDER_PREFIX = 'missing:'

_PREFIXES = re.compile(r'^\s*(?:(?:re|fw|fwd|aw|sv)\s*:\s*)+', re.IGNORECASE)
_WHITESPACE = re.compile(r'\s+')


def normalise_subject(subject: str) -> str:
    """Strip reply/forward prefixes and collapse whitespace."""
    text = _PREFIXES.sub('', subject or '')
    return _WHITESPACE.sub(' ', text).strip().lower()


def _message_ids(value: str) -> list[str]:
    return re.findall(r'<[^<>\s]+>', value or '')


def _sent_at(raw_ts, raw_date):
    if isinstance(raw_ts, int):
        return raw_ts
    try:
        parsed = datetime.strptime((raw_date or '')[:16], '%a, %d %b %Y')
        return int(parsed.replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, TypeError):
        return None


def _has_reply_prefix(subject: str) -> bool:
    return bool(_PREFIXES.match(subject or ''))


def _addresses(raw_reader, digest: str) -> list[str]:
    try:
        raw = raw_reader(digest)
    except Exception:
        return []
    if not raw:
        return []
    header = BytesHeaderParser().parsebytes(raw, headersonly=True)
    values: list[str] = []
    for field in ('From', 'To', 'Cc'):
        values.extend(str(v) for v in (header.get_all(field) or []))
    return [addr.lower() for _, addr in getaddresses(values) if addr]


def load(db, raw_reader=None) -> list[dict[str, Any]]:
    rows = db.execute(
        'SELECT hash, subject, sender, date, message_id, reply_to, '
        'references_text, sort_ts FROM messages').fetchall()
    out = []
    for (digest, subject, sender, date, message_id, reply_to,
         references, sort_ts) in rows:
        refs = _message_ids(references)
        parent = _message_ids(reply_to)
        participants = {(sender or '').strip().lower()}
        if raw_reader is not None:
            participants.update(_addresses(raw_reader, digest))
        participants.discard('')
        out.append({
            'hash': digest,
            'subject': subject or '',
            'normalised': normalise_subject(subject),
            'sender': sender or '',
            'date': date or '',
            'message_id': (message_id or '').strip(),
            'references': refs,
            'reply_to': parent[0] if parent else '',
            'timestamp': _sent_at(sort_ts, date),
            'participants': participants,
        })
    return out


def build(db, window_days: int = 30, raw_reader=None) -> dict:
    """Return ``{'nodes': {...}, 'roots': [...], 'threads': [...]}``."""
    messages = load(db, raw_reader)
    by_message_id = {m['message_id']: m for m in messages if m['message_id']}
    nodes = {}
    for message in messages:
        nodes[message['hash']] = {
            'hash': message['hash'],
            'subject': message['subject'],
            'sender': message['sender'],
            'date': message['date'],
            'timestamp': message['timestamp'],
            'parent': None,
            'link_type': None,
            'placeholder': False,
            'children': [],
        }

    def ensure_placeholder(message_id: str) -> str:
        key = PLACEHOLDER_PREFIX + message_id
        if key not in nodes:
            nodes[key] = {
                'hash': key, 'subject': '(missing message)',
                'sender': '', 'date': '', 'timestamp': None,
                'parent': None, 'link_type': 'rfc_header',
                'placeholder': True, 'children': [],
            }
        return key

    for message in messages:
        node = nodes[message['hash']]
        parent_id = message['reply_to'] or (message['references'][-1]
                                            if message['references'] else '')
        if not parent_id:
            continue
        if parent_id in by_message_id:
            parent_key = by_message_id[parent_id]['hash']
        elif parent_id == message['message_id']:
            continue
        else:
            parent_key = ensure_placeholder(parent_id)
        node['parent'] = parent_key
        node['link_type'] = 'rfc_header'
        nodes[parent_key]['children'].append(message['hash'])

    _apply_subject_fallback(nodes, messages, window_days)

    roots = [key for key, node in nodes.items() if node['parent'] is None]
    roots.sort(key=lambda k: (nodes[k]['timestamp'] or 0, k))
    return {'nodes': nodes, 'roots': roots,
            'threads': len(roots), 'messages': len(messages)}


def _apply_subject_fallback(nodes, messages, window_days):
    window = window_days * 86400
    groups: dict[str, list[dict[str, Any]]] = {}
    for message in messages:
        if not message['normalised'] or nodes[message['hash']]['parent']:
            continue
        groups.setdefault(message['normalised'], []).append(message)
    for members in groups.values():
        if len(members) < 2:
            continue
        # Earliest message opens the thread; a message without a reply prefix
        # wins a tie so the opener is never demoted beneath its own answer.
        members.sort(key=lambda m: (m['timestamp'] or 0,
                                    _has_reply_prefix(m['subject']),
                                    m['hash']))
        anchor = members[0]
        for candidate in members[1:]:
            if candidate['timestamp'] and anchor['timestamp']:
                if abs(candidate['timestamp'] - anchor['timestamp']) > window:
                    continue
            if not (candidate['participants'] & anchor['participants']):
                continue
            key = candidate['hash']
            nodes[key]['parent'] = anchor['hash']
            nodes[key]['link_type'] = 'subject_heuristic'
            nodes[anchor['hash']]['children'].append(key)


def tree(db, record_hash: str, window_days: int = 30, raw_reader=None) -> dict:
    """Return the thread containing *record_hash*, rooted at its top message."""
    built = build(db, window_days, raw_reader)
    nodes = built['nodes']
    if record_hash not in nodes:
        raise ValueError(f'no such record: {record_hash}')
    root = record_hash
    seen = set()
    while nodes[root]['parent'] and root not in seen:
        seen.add(root)
        root = nodes[root]['parent']
    return {'root': root, 'link_types': _link_types(nodes),
            'node': _render(nodes, root)}


def _link_types(nodes):
    counts: dict[str, int] = {}
    for node in nodes.values():
        if node['link_type']:
            counts[node['link_type']] = counts.get(node['link_type'], 0) + 1
    return counts


def _render(nodes, key, depth=0):
    node = nodes[key]
    return {
        'hash': node['hash'],
        'subject': node['subject'],
        'sender': node['sender'],
        'date': node['date'],
        'link_type': node['link_type'],
        'placeholder': node['placeholder'],
        'depth': depth,
        'children': [_render(nodes, child, depth + 1)
                     for child in sorted(node['children'],
                                         key=lambda c: (nodes[c]['timestamp'] or 0, c))],
    }


def render_text(tree_data: dict) -> str:
    """Indented ASCII rendering with provenance badges."""
    lines = []

    def walk(node):
        badge = {'rfc_header': '[rfc]', 'subject_heuristic': '[subject]',
                 None: '[root]'}.get(node['link_type'], '[?]')
        marker = ' (missing)' if node['placeholder'] else ''
        lines.append(f"{'  ' * node['depth']}{badge} {node['date']} "
                     f"{node['sender']} - {node['subject']}{marker}")
        for child in node['children']:
            walk(child)

    walk(tree_data['node'])
    return '\n'.join(lines)


def context(db, root, record_hash: str, window_days: int = 30) -> dict:
    """Thread plus nearby non-email records from the same participants.

    The window is measured from the thread's own span, widened by
    *window_days* on each side, so a conversation can be read against what
    else was happening with the same people at the time.
    """
    reader = raw_reader_for(root)
    data = tree(db, record_hash, window_days, reader)
    nodes = build(db, window_days, reader)['nodes']
    members = [nodes[key] for key in _flatten(data['node'])]
    participants = sorted({node['sender'].strip().lower()
                           for node in members if node['sender'].strip()})
    stamps = [node['timestamp'] for node in nodes.values()
              if node['timestamp'] and not node['placeholder']]
    if stamps:
        start = min(stamps) - window_days * 86400
        end = max(stamps) + window_days * 86400
    else:
        start = end = None
    related = _related_records(root, participants, start, end)
    return {'thread': data, 'participants': participants,
            'window': {'after': start, 'before': end},
            'related': related}


def _flatten(node: dict) -> list[str]:
    keys = [node['hash']]
    for child in node['children']:
        keys.extend(_flatten(child))
    return keys


def raw_reader_for(root):
    """Message bytes reader for an archive, tolerant of a locked archive."""
    from .rawstore import RawStore, RawStoreError
    try:
        return RawStore(root).read_if_present
    except (RawStoreError, OSError):
        return lambda _digest: None


def _related_records(root, participants, start, end, limit: int = 200) -> list[dict]:
    """Catalog records by the same participants, nearest in time first."""
    from .catalog import Catalog
    base = Path(root)
    if not (base / 'catalog.sqlite3').is_file() or not participants:
        return []
    placeholders = ','.join('?' for _ in participants)
    sql = ('SELECT record_id, source_type, source_key, record_kind, actor, occurred_at '
           'FROM records WHERE lower(actor) IN (' + placeholders + ')')
    params: list[Any] = list(participants)
    if start is not None:
        sql += " AND CAST(strftime('%s', occurred_at) AS INTEGER)>=?"
        params.append(int(start))
    if end is not None:
        sql += " AND CAST(strftime('%s', occurred_at) AS INTEGER)<=?"
        params.append(int(end))
    sql += ' ORDER BY occurred_at DESC LIMIT ?'
    params.append(limit)
    catalog = Catalog(base)
    try:
        try:
            rows = catalog.db.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        catalog.close()
    return [{'source': source, 'record_id': record, 'title': key or '',
             'kind': kind, 'actor': actor or '', 'date': occurred or ''}
            for record, source, key, kind, actor, occurred in rows]
