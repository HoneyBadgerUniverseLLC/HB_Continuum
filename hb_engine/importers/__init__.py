# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Importers for static, user-obtained exports.

Each importer implements :class:`hb_engine.importers.base.ArchiveImporter` and
uses only the Python standard library. ``detect`` and ``preview`` never write;
``ingest`` is idempotent because inputs are fingerprinted with SHA-256.
"""
from pathlib import Path

from .base import (ArchiveContext, ArchiveImporter, ImportPreview, ImportReport,
                   ImportSkipped, ImporterError, candidate_files, sha256_bytes,
                   sha256_file)
from .ics_calendar import IcsCalendarImporter
from .structured_log import StructuredLogImporter
from .vcf_contacts import VcfContactsImporter

__all__ = ['ArchiveContext', 'ArchiveImporter', 'ImportPreview', 'ImportReport',
           'ImportSkipped', 'ImporterError', 'candidate_files', 'sha256_bytes',
           'sha256_file', 'IcsCalendarImporter', 'StructuredLogImporter',
           'VcfContactsImporter', 'builtin_importers', 'detect', 'auto_import']


def builtin_importers():
    """The importers offered by ``dispatch.py import-auto``."""
    return [IcsCalendarImporter(), VcfContactsImporter(), StructuredLogImporter()]


def detect(path, importers=None):
    """Return the importers that recognise *path*, in registration order."""
    importers = importers if importers is not None else builtin_importers()
    matched = []
    for importer in importers:
        try:
            if importer.detect(Path(path)):
                matched.append(importer)
        except OSError:
            continue
    return matched


def auto_import(path, ctx, importers=None, dry_run=False):
    """Detect, preview and optionally ingest every recognised export."""
    matched = detect(path, importers)
    previews = []
    reports = []
    for importer in matched:
        try:
            preview = importer.preview(Path(path), ctx)
        except (ImporterError, OSError, ValueError) as exc:
            previews.append({'importer': importer.name, 'path': str(path),
                             'error': f'{type(exc).__name__}: {exc}'})
            continue
        previews.append(preview.as_dict())
        if dry_run or not preview.supported:
            continue
        try:
            reports.append(importer.ingest(Path(path), ctx).as_dict())
        except (ImporterError, OSError, ValueError) as exc:
            reports.append({'importer': importer.name, 'path': str(path),
                            'errors': [{'error': f'{type(exc).__name__}: {exc}'}]})
    return {'path': str(path), 'detected': [importer.name for importer in matched],
            'previews': previews, 'reports': reports, 'dry_run': dry_run}
