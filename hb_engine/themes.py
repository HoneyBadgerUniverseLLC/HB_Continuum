# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Thematic exploration: how one topic evolved across an archive.

This is the deterministic, model-free core of the "thematic exploration" and
"evolution of ideas" research workflows. It searches every source, buckets the
matches by year, and returns the records with their identifiers so a derived
analysis can cite them. Nothing here is generated or interpreted: the histogram
is computed from the dates the records themselves declare, and a match is a
record the full-text index returned.
"""
from __future__ import annotations

from email.utils import parsedate_to_datetime
from pathlib import Path

MAX_MATCHES = 5000
PAGE = 200


class ThemeError(ValueError):
    """The thematic scan request is not usable."""


def _epoch(value):
    """Epoch seconds from an ISO date, a datetime or a number."""
    from datetime import datetime

    if value in (None, ''):
        return None
    if isinstance(value, bool):
        raise ThemeError(f'{value!r} is not a date')
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp())
    except ValueError:
        raise ThemeError(f'{value!r} is not an ISO date or epoch') from None


def _year(value):
    """Year from an ISO 8601 or RFC 2822 date string, or None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) >= 4 and text[:4].isdigit() and text[4:5] in ('-', ':', 'T', ' '):
        try:
            year = int(text[:4])
            return year if 1900 <= year <= 2200 else None
        except ValueError:
            return None
    try:
        return parsedate_to_datetime(text).year
    except (TypeError, ValueError, OverflowError):
        return None


def scan(root, query, *, sources=('email', 'facebook', 'document'), limit=500,
         after=None, before=None):
    """Return the matches for a topic, grouped by year.

    Buckets are computed over at most ``limit`` ranked results (up to
    ``MAX_MATCHES``), so a very large archive is explored in bounded memory and
    time; ``total`` still reports the exact match count when the index can give
    one. Every record carries its source and identifier for citation.
    """
    from .unified import search_unified_count, search_unified_page

    if not isinstance(query, str) or not query.strip():
        raise ThemeError('a non-empty topic or search query is required')
    wanted = tuple(source for source in sources
                   if source in ('email', 'facebook', 'document'))
    after_epoch = _epoch(after)
    before_epoch = _epoch(before)
    total = search_unified_count(root, query, sources=wanted,
                                 after=after_epoch, before=before_epoch)
    buckets = {}
    records = []
    scanned = 0
    offset = 0
    ceiling = max(1, min(int(limit), MAX_MATCHES))
    while offset < ceiling:
        page = search_unified_page(root, query, offset=offset,
                                   limit=min(PAGE, ceiling - offset),
                                   sources=wanted, after=after_epoch,
                                   before=before_epoch)
        items = page['items']
        scanned += page.get('scanned', len(items))
        if not items:
            break
        for item in items:
            year = _year(item.get('date'))
            buckets[year] = buckets.get(year, 0) + 1
            records.append(item)
        offset += len(items)
        if not page.get('has_more'):
            break
    series = [{'year': year, 'count': buckets[year]}
              for year in sorted((key for key in buckets if key is not None))]
    undated = buckets.get(None, 0)
    return {
        'query': query,
        'sources': list(wanted),
        'total_matches': total,
        'scanned': scanned,
        'retrieved': len(records),
        'bounded': offset >= ceiling,
        'by_year': series,
        'undated': undated,
        'earliest_year': series[0]['year'] if series else None,
        'latest_year': series[-1]['year'] if series else None,
        'records': records,
        'note': ('computed from declared record dates, not interpreted; derived '
                 'research is never included in a thematic scan'),
    }
