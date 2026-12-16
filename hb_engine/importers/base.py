# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Common protocol for offline archive importers.

Every importer answers three questions without mutating anything:

``detect(path)``      could this path hold a recognised export?
``preview(path)``     what would be read, as counts and warnings only?
``ingest(path, ctx)`` do it, and report exactly what happened.

Detection and preview never write. Ingestion is idempotent because each
importer fingerprints its input with SHA-256 and the archive records that
fingerprint, so re-running an import adds nothing and leaves the input files
byte-identical.
"""
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

MAX_FILE_BYTES = 512 * 1024 * 1024


class ImporterError(Exception):
    """Base error for importer failures the CLI reports without a traceback."""


class ImportSkipped(ImporterError):
    """Raised when the input is recognised but cannot be used as supplied."""


@dataclass
class ImportPreview:
    """What an importer would read, computed without writing anything."""
    importer: str
    path: str
    files: int = 0
    records: int = 0
    supported: bool = False
    duplicates: int = 0
    warnings: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {'importer': self.importer, 'path': self.path, 'files': self.files,
                'records': self.records, 'supported': self.supported,
                'duplicates': self.duplicates, 'warnings': list(self.warnings),
                'detail': dict(self.detail)}


@dataclass
class ImportReport:
    """What an importer actually wrote, plus anything it refused."""
    importer: str
    path: str
    files: int = 0
    records: int = 0
    imported: int = 0
    duplicates: int = 0
    skipped: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    cancelled: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {'importer': self.importer, 'path': self.path, 'files': self.files,
                'records': self.records, 'imported': self.imported,
                'duplicates': self.duplicates, 'skipped': self.skipped,
                'warnings': list(self.warnings), 'errors': list(self.errors),
                'cancelled': self.cancelled, 'detail': dict(self.detail)}


@dataclass
class ArchiveContext:
    """Everything an importer may touch: the archive root and its overlays."""
    root: Path
    progress: Any = None
    cancel_event: Any = None

    def __post_init__(self) -> None:
        self.root = Path(self.root)

    @property
    def cancelled(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()


@runtime_checkable
class ArchiveImporter(Protocol):
    """The interface every importer implements."""

    name: str
    description: str

    def detect(self, path: Path) -> bool:
        """Return whether *path* looks like an export this importer understands."""

    def preview(self, path: Path, ctx: ArchiveContext | None = None) -> ImportPreview:
        """Describe what ingesting *path* would do, without writing."""

    def ingest(self, path: Path, ctx: ArchiveContext) -> ImportReport:
        """Import *path* into the archive described by *ctx*."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def candidate_files(path: Path, suffixes: tuple[str, ...]) -> list[Path]:
    """Files under *path* (or *path* itself) whose suffix is wanted."""
    target = Path(path).expanduser()
    if target.is_symlink():
        return []
    if target.is_file():
        return [target] if target.suffix.lower() in suffixes else []
    if not target.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(target.rglob('*')):
        if child.is_symlink() or not child.is_file():
            continue
        if child.suffix.lower() in suffixes:
            found.append(child)
    return found
