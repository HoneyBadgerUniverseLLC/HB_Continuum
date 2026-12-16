# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Independent, verified snapshots of an archive directory.

A snapshot is a directory holding the databases, the configuration files and
every raw original, plus a manifest of SHA-256 hashes. Snapshots are built in
a staging directory, validated, and only then renamed into place, so a
partial or tampered copy is never mistaken for a usable backup.
"""
import hashlib
import json
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager, ExitStack, nullcontext
from pathlib import Path

from . import db as db_service
from . import objects_crypto
from .encryption import (DESCRIPTOR_NAME, EncryptionError, content_key as session_content_key,
                         is_encrypted_archive, read_descriptor)
from .migrations import DATABASES as _DATABASES
from .sync_lock import sync_lock

# Derive the backup set from the migration registry so a new database cannot
# be silently omitted from preservation.
DATABASES = tuple(name for _, name in _DATABASES)
CONFIG = ('preferences.json', 'schedule.json', 'schedule-status.json',
          '.hb-encryption.json', 'boundary-notice.log')
MANIFEST = 'backup-manifest.json'
MANIFEST_VERSION = 2
OBJECTS_DIR = 'objects'
STAGING_DIR = '.staging'
PLAIN_CODEC = 'copy-v1'
SEALED_CODEC = objects_crypto.CODEC_NAME
_HEX = frozenset('0123456789abcdef')

def digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()

def connect(path, key=None):
    """Open a database read-only through a file URI, so validation cannot write."""
    return db_service.connect(path.resolve().as_uri() + '?mode=ro', uri=True, key=key)

def copydb(source, target, key=None):
    with closing(connect(source, key=key)) as src, \
         closing(db_service.connect(target, key=key)) as dst:
        src.backup(dst)
        if dst.execute('PRAGMA journal_mode=DELETE').fetchone()[0].lower() != 'delete':
            raise ValueError('Cannot normalize snapshot journal mode')
    # A source in WAL mode can leave an empty shared-memory sidecar behind even
    # after the journal mode is normalized; it is not part of the snapshot.
    for suffix in ('-wal', '-shm'):
        sidecar = target.with_name(target.name + suffix)
        if sidecar.exists():
            sidecar.unlink()

def _entries(root):
    """Every entry below `root`, refusing symlinks and special files."""
    pending = [root]
    entries = []
    while pending:
        for child in pending.pop().iterdir():
            if child.is_symlink():
                raise ValueError('Unsafe snapshot entry')
            if child.is_dir():
                pending.append(child)
            elif not child.is_file():
                raise ValueError('Unsafe snapshot entry')
            entries.append(child)
    return entries

def _valid_raw_name(name):
    """`raw/<64 hex>.eml` in a plaintext archive, `.eml.enc` when encrypted."""
    if not name.startswith('raw/'):
        return False
    tail = name[len('raw/'):]
    for suffix in ('.eml.enc', '.eml'):
        if tail.endswith(suffix):
            stem = tail[:-len(suffix)]
            return len(stem) == 64 and all(c in '0123456789abcdef' for c in stem)
    return False

def _is_hex(value, length):
    return len(value) == length and all(c in _HEX for c in value)


def _object_relpath(object_id):
    return f'{OBJECTS_DIR}/{object_id[:2]}/{object_id[2:4]}/{object_id}'


def _valid_object_path(rel):
    parts = rel.split('/')
    return (len(parts) == 4 and parts[0] == OBJECTS_DIR
            and _is_hex(parts[1], 2) and _is_hex(parts[2], 2)
            and _is_hex(parts[3], 64))


def _valid_object_dir(rel):
    parts = rel.split('/')
    if parts[0] != OBJECTS_DIR:
        return False
    if len(parts) == 1:
        return True
    if len(parts) in (2, 3):
        return all(_is_hex(part, 2) for part in parts[1:])
    return False


def _valid_snapshot_dir(rel):
    return rel in ('raw', OBJECTS_DIR) or _valid_object_dir(rel)


def _catalog_objects(root, key):
    """Committed object rows from a snapshot catalog, or ``None`` if absent."""
    path = root / 'catalog.sqlite3'
    if not path.is_file():
        return None
    with closing(connect(path, key=key)) as db:
        tables = {t for t, in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if 'objects' not in tables:
            return None
        keys = ('object_id', 'content_hash', 'size', 'stored_size', 'codec')
        return [dict(zip(keys, row)) for row in db.execute(
            'SELECT object_id, content_hash, size, stored_size, codec '
            'FROM objects ORDER BY object_id')]


def _verify_object(root, object_id, content_hash, size, stored_size, codec,
                   content_key):
    """Verify one preserved blob against its catalog row, decrypting if sealed."""
    path = root / _object_relpath(object_id)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Managed object missing: ' + object_id)
    if path.stat().st_size != stored_size:
        raise ValueError('Managed object size mismatch: ' + object_id)
    if codec == PLAIN_CODEC:
        measured_hash = digest(path)
        measured_size = path.stat().st_size
    elif codec == SEALED_CODEC:
        if content_key is None:
            raise ValueError(
                'Encrypted backup must be unlocked to verify managed objects')
        with path.open('rb') as handle:
            measured = objects_crypto.verify_stream(
                handle, bytes(content_key), object_id)
        measured_hash = measured['content_hash']
        measured_size = measured['size']
    else:
        raise ValueError('Managed object uses an unsupported codec: ' + codec)
    if measured_hash != content_hash or measured_size != size:
        raise ValueError('Managed object content mismatch: ' + object_id)


def _resolve_content_key(root, key, content_key):
    """Recover the content key needed to verify sealed objects.

    Prefer an explicitly supplied key; otherwise unwrap it from the snapshot's
    descriptor under the database key, which every caller that can open the
    encrypted databases necessarily holds. A snapshot with sealed objects can
    never be verified without the content key, so this fails closed rather than
    skipping object authentication.
    """
    if content_key is not None:
        return content_key
    if not is_encrypted_archive(root):
        return None
    try:
        descriptor = read_descriptor(root)
    except EncryptionError:
        return session_content_key(root)
    if descriptor.get('version') != 2 or key is None:
        return session_content_key(root)
    try:
        return objects_crypto.unwrap_content_key(
            bytes(key), descriptor['wrapped_content_key'])
    except objects_crypto.ObjectAuthenticationError:
        raise ValueError('Backup content key could not be authenticated') from None
    except objects_crypto.CryptoUnavailable:
        raise ValueError(
            'Managed object encryption needs the optional cryptography package') from None


def _write_manifest(stage, key):
    """Write the versioned manifest for a fully assembled snapshot."""
    files = {p.relative_to(stage).as_posix(): digest(p)
             for p in stage.rglob('*')
             if p.is_file() and p.name != MANIFEST}
    manifest = {'version': MANIFEST_VERSION, 'files': files, 'objects': {}}
    objects = _catalog_objects(stage, key)
    if objects:
        manifest['objects'] = {
            row['object_id']: {
                'content_hash': row['content_hash'], 'size': row['size'],
                'stored_size': row['stored_size'], 'codec': row['codec'],
                'path': _object_relpath(row['object_id'])}
            for row in objects}
    (stage / MANIFEST).write_text(json.dumps(manifest, indent=2))
    return manifest


def _validate_objects(root, manifest, key, content_key):
    """Refuse a snapshot whose catalog references blobs the backup lacks."""
    catalog = _catalog_objects(root, key) or []
    catalog_ids = {row['object_id'] for row in catalog}
    version = manifest.get('version')
    if not catalog_ids:
        if any(rel.startswith(OBJECTS_DIR + '/') for rel in manifest['files']):
            raise ValueError('Backup contains an uncommitted or orphaned object')
        if version == MANIFEST_VERSION and manifest.get('objects'):
            raise ValueError(
                'Backup manifest records managed objects the catalog does not contain')
        return
    if version == 1:
        raise ValueError(
            'Snapshot is incomplete: the archive contains managed objects but '
            'this backup predates managed-object preservation; make a new backup')
    declared = manifest.get('objects') or {}
    if set(declared) != catalog_ids:
        raise ValueError('Backup manifest object set does not match the catalog')
    for row in catalog:
        info = declared[row['object_id']]
        if info.get('path') != _object_relpath(row['object_id']):
            raise ValueError('Backup manifest object path mismatch: ' + row['object_id'])
        if (info.get('content_hash') != row['content_hash']
                or info.get('size') != row['size']
                or info.get('stored_size') != row['stored_size']
                or info.get('codec') != row['codec']):
            raise ValueError(
                'Backup manifest object metadata mismatch: ' + row['object_id'])
        _verify_object(root, row['object_id'], row['content_hash'], row['size'],
                       row['stored_size'], row['codec'], content_key)
    declared_paths = {info['path'] for info in declared.values()}
    for rel in manifest['files']:
        if rel.startswith(OBJECTS_DIR + '/') and rel not in declared_paths:
            raise ValueError('Backup contains an uncommitted or orphaned object: ' + rel)


def validate_snapshot(root, key=None, content_key=None):
    """Raise ValueError unless `root` is a complete, unaltered snapshot."""
    root = Path(root)
    manifest_path = root / MANIFEST
    if manifest_path.is_symlink():
        raise ValueError('Unsafe manifest')
    if not manifest_path.is_file():
        raise ValueError('Missing backup manifest')
    if is_encrypted_archive(root) and key is None:
        raise ValueError('Encrypted backup must be unlocked before validation')
    manifest = json.loads(manifest_path.read_text())
    version = manifest.get('version')
    if version not in (1, MANIFEST_VERSION) or not isinstance(manifest.get('files'), dict):
        raise ValueError('Invalid backup manifest')
    if version == MANIFEST_VERSION and not isinstance(manifest.get('objects'), dict):
        raise ValueError('Invalid backup manifest')
    expected = manifest['files']
    entries = _entries(root)
    if any(p.is_dir() and not _valid_snapshot_dir(p.relative_to(root).as_posix())
           for p in entries):
        raise ValueError('Unexpected snapshot directory')
    actual = {p.relative_to(root).as_posix() for p in entries
              if p.is_file() and p != root / MANIFEST}
    allowed = set(DATABASES + CONFIG)
    for name in actual:
        if name in allowed or _valid_raw_name(name):
            continue
        if version == MANIFEST_VERSION and _valid_object_path(name):
            continue
        raise ValueError('Unexpected snapshot file: ' + name)
    if set(expected) != actual:
        raise ValueError('Backup file set mismatch')
    for name, recorded in expected.items():
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()) or digest(path) != recorded:
            raise ValueError('Backup hash mismatch: ' + name)
    encrypted = is_encrypted_archive(root)
    resolved_content_key = _resolve_content_key(root, key, content_key)
    for name in DATABASES:
        if name not in expected:
            if name == 'archive.sqlite3':
                raise ValueError('Missing archive database')
            continue
        with closing(connect(root / name, key=key)) as db:
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('SQLite integrity failure')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('Foreign key failure')
            if name == 'archive.sqlite3':
                hashes = {h for h, in db.execute('SELECT hash FROM messages')}
                indexed = [h for h, in db.execute('SELECT hash FROM search')]
                if hashes != set(indexed) or len(set(indexed)) != len(indexed):
                    raise ValueError('Search index mismatch')
                from .mime_index import index_text
                tables = {t for t, in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                for h, subject, sender, body, si_subject, si_sender, si_body in db.execute(
                        'SELECT m.hash,m.subject,m.sender,m.body,s.subject,s.sender,s.body '
                        'FROM messages m JOIN search s ON m.hash=s.hash'):
                    if not isinstance(h, str) or not _is_hex(h, 64):
                        raise ValueError('Invalid message hash')
                    plain = 'raw/' + h + '.eml'
                    sealed = plain + '.enc'
                    if encrypted:
                        if plain in expected or sealed not in expected or resolved_content_key is None:
                            raise ValueError('Original sealed message missing or unsafe: ' + h)
                        try:
                            with (root / sealed).open('rb') as handle:
                                measured = objects_crypto.verify_stream(handle, bytes(resolved_content_key), 'raw:' + h)
                        except objects_crypto.ObjectAuthenticationError as exc:
                            raise ValueError('Original sealed message failed authentication: ' + h) from exc
                        if measured['content_hash'] != h:
                            raise ValueError('Original sealed message hash mismatch: ' + h)
                    elif sealed in expected or expected.get(plain) != h:
                        raise ValueError('Original message missing or altered: ' + h)
                    attachments = []
                    if 'attachment_index' in tables:
                        attachments = db.execute(
                            'SELECT part,filename,mime,content FROM attachment_index WHERE hash=? ORDER BY part',
                            (h,)).fetchall()
                    indexed_body = index_text(body or '', attachments)
                    # Early schema-1 snapshots indexed the body alone.
                    permitted = (indexed_body, body or '') if 'attachment_index' not in tables else (indexed_body,)
                    if (si_subject or '') != (subject or '') or (si_sender or '') != (sender or '') or (si_body or '') not in permitted:
                        raise ValueError('Search index content mismatch: ' + h)
            elif name == 'catalog.sqlite3':
                tables = {t for t, in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if {'records', 'record_search'} <= tables:
                    records = {rowid for rowid, in db.execute('SELECT rowid FROM records')}
                    indexed = [rowid for rowid, in db.execute('SELECT rowid FROM record_search')]
                    if records != set(indexed) or len(set(indexed)) != len(indexed):
                        raise ValueError('Catalog search index mismatch')
                    record_columns = {r[1] for r in db.execute('PRAGMA table_info(records)')}
                    index_columns = {r[1] for r in db.execute('PRAGMA table_info(record_search)')}
                    fields = ['body', 'actor']
                    if 'attachments_text' in record_columns or 'attachments_text' in index_columns:
                        if 'attachments_text' not in record_columns or 'attachments_text' not in index_columns:
                            raise ValueError('Catalog search index schema mismatch')
                        fields.append('attachments_text')
                    conditions = ' OR '.join(
                        f"coalesce(r.{field},'') != coalesce(s.{field},'')" for field in fields)
                    stale = db.execute(
                        'SELECT count(*) FROM records r JOIN record_search s ON s.rowid = r.rowid WHERE '
                        + conditions).fetchone()[0]
                    if stale:
                        raise ValueError('Catalog search index content mismatch')
    _validate_objects(root, manifest, key, resolved_content_key)
    return {'files': len(expected), 'verified': True, 'version': version}

def publish_stage(stage, dest):
    """Reserve the destination atomically; never replace an existing backup.

    The manifest moves last, so a publication interrupted part-way leaves a
    destination without its manifest and can never validate as complete.
    """
    dest.mkdir(mode=0o700)
    try:
        for child in stage.iterdir():
            if child.name != MANIFEST:
                child.rename(dest / child.name)
        manifest = stage / MANIFEST
        if manifest.exists():
            manifest.rename(dest / MANIFEST)
    except BaseException:
        shutil.rmtree(dest)
        raise

@contextmanager
def _source_snapshot_guard(root, key):
    """Detect independent database/config writers during snapshot assembly.

    SQLite data_version changes when another connection commits, including
    WAL writers. Retain the observer connections until the stage is complete.
    This complements the cooperative lock for clients not using that lock.
    """
    def identity(path):
        if path.is_symlink():
            raise ValueError('Unsafe source snapshot path')
        if not path.exists():
            return None
        stat = path.stat()
        return stat.st_dev, stat.st_ino

    def config_state():
        return {name: (identity(root / name),
                       digest(root / name) if (root / name).is_file() else None)
                for name in CONFIG}

    with ExitStack() as stack:
        observers = {}
        identities = {}
        for name in DATABASES:
            path = root / name
            identities[name] = identity(path)
            if identities[name] is not None:
                db = stack.enter_context(closing(connect(path, key=key)))
                observers[name] = (db, db.execute('PRAGMA data_version').fetchone()[0])
        original_config = config_state()

        def ensure_unchanged():
            if any(identity(root / name) != prior for name, prior in identities.items()):
                raise ValueError('Archive database set changed during backup; retry')
            for db, version in observers.values():
                if db.execute('PRAGMA data_version').fetchone()[0] != version:
                    raise ValueError('Archive changed during backup; retry when other operations finish')
            if config_state() != original_config:
                raise ValueError('Archive configuration changed during backup; retry')
        yield ensure_unchanged


def backup(root, destination, *, lock=True):
    """Copy an archive into a verified snapshot directory.

    Boundary: database files keep their encryption; sealed raw message copies
    and sealed managed objects are copied byte-for-byte and stay encrypted.
    Configuration files inside the snapshot remain plaintext, and files that
    were only referenced by path (Reference mode) are never recoverable from a
    snapshot and are reported in the warning.
    """
    root = Path(root).expanduser().resolve()
    dest = Path(destination).expanduser().resolve()
    encrypted = is_encrypted_archive(root)
    key = db_service.session_key(root) if encrypted else None
    content = session_content_key(root) if encrypted else None
    if encrypted and key is None:
        raise ValueError('Encrypted archive must be unlocked before backup')
    if dest.is_relative_to(root) or root.is_relative_to(dest):
        raise ValueError('Backup must be outside archive')
    if dest.exists():
        raise FileExistsError(f'Destination already exists: {dest}')
    if not (root / 'archive.sqlite3').is_file():
        raise ValueError('No archive database to back up')
    if (root / 'raw').is_symlink():
        raise ValueError('Unsafe source raw directory')
    if (root / OBJECTS_DIR).is_symlink():
        raise ValueError('Unsafe source objects directory')
    dest.parent.mkdir(parents=True, exist_ok=True)
    lock_context = sync_lock(root) if lock else nullcontext()
    with lock_context, _source_snapshot_guard(root, key) as ensure_unchanged, \
            tempfile.TemporaryDirectory(dir=dest.parent, prefix='.hb-backup-') as tmp:
        stage = Path(tmp)
        (stage / 'raw').mkdir(mode=0o700)
        for name in DATABASES:
            if (root / name).is_file():
                if (root / name).is_symlink():
                    raise ValueError('Unsafe source database')
                copydb(root / name, stage / name, key=key)
        for name in CONFIG:
            if (root / name).is_file():
                if (root / name).is_symlink():
                    raise ValueError('Unsafe source configuration')
                shutil.copy2(root / name, stage / name)
                if name == DESCRIPTOR_NAME:
                    (stage / name).chmod(0o600)
        from .rawstore import RawStore
        store = RawStore(root)
        with closing(connect(stage / 'archive.sqlite3', key=key)) as db:
            for h, in db.execute('SELECT hash FROM messages'):
                if len(h) != 64 or any(c not in _HEX for c in h):
                    raise ValueError('Invalid message hash')
                source = store.path(h)
                if source.is_symlink() or not source.is_file():
                    raise ValueError('Original message missing: ' + h)
                shutil.copyfile(source, stage / 'raw' / source.name)
        # Copy every committed object blob the catalog references. Staging
        # leftovers and orphaned blobs are deliberately excluded: only content
        # with a catalogue row is part of the archive's preservation set.
        for row in _catalog_objects(stage, key) or []:
            object_id = row['object_id']
            if not _is_hex(object_id, 64):
                raise ValueError('Invalid object id: ' + object_id)
            source = root / _object_relpath(object_id)
            if any(parent.is_symlink() for parent in (source, source.parent, source.parent.parent)) or not source.is_file():
                raise ValueError('Original object missing or unsafe: ' + object_id)
            target = stage / _object_relpath(object_id)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        _write_manifest(stage, key)
        result = validate_snapshot(stage, key=key, content_key=content)
        result['encrypted'] = encrypted
        if encrypted:
            result['warning'] = (
                'Database files in this backup are encrypted with the archive key; '
                'raw message copies and managed objects stay sealed. Configuration '
                'files inside the snapshot are plaintext (not encrypted). Files imported in '
                'Reference mode are not included and must be backed up separately.')
        else:
            result['warning'] = (
                'This backup contains plaintext databases, raw message copies and '
                'managed objects. Files imported in Reference mode are not included '
                'and must be backed up separately.')
        ensure_unchanged()
        publish_stage(stage, dest)
        return result

def restore(snapshot, destination, key=None):
    src = Path(snapshot).expanduser().resolve()
    dest = Path(destination).expanduser().resolve()
    encrypted = is_encrypted_archive(src)
    if encrypted and key is None:
        key = db_service.session_key(src)
    if encrypted and key is None:
        raise ValueError('Encrypted backup must be unlocked before restore')
    content = session_content_key(src) if encrypted else None
    if dest.is_relative_to(src) or src.is_relative_to(dest):
        raise ValueError('Restore must use independent destination')
    if dest.exists():
        raise FileExistsError(f'Destination already exists: {dest}')
    validate_snapshot(src, key=key, content_key=content)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.hb-restore-') as tmp:
        stage = Path(tmp)
        for child in src.iterdir():
            if child.is_dir():
                shutil.copytree(child, stage / child.name)
            else:
                shutil.copy2(child, stage / child.name)
                if child.name == DESCRIPTOR_NAME:
                    (stage / child.name).chmod(0o600)
        result = validate_snapshot(stage, key=key, content_key=content)
        # A restored copy must not resume background jobs on its own.
        path = stage / 'schedule.json'
        if path.exists():
            profiles = json.loads(path.read_text())
            for profile in profiles.values():
                profile['enabled'] = False
            path.write_text(json.dumps(profiles, indent=2))
        # Disabling scheduling changes the schedule file, so refresh the
        # manifest and validate the restored snapshot before publishing it.
        (stage / MANIFEST).unlink()
        _write_manifest(stage, key)
        result = validate_snapshot(stage, key=key, content_key=content)
        result['encrypted'] = encrypted
        if encrypted:
            result['warning'] = (
                'Database files in this backup are encrypted with the archive key; '
                'raw message copies and managed objects stay sealed. Configuration '
                'files inside the snapshot are plaintext (not encrypted). Files imported in '
                'Reference mode are not included and must be backed up separately.')
        else:
            result['warning'] = (
                'This restored archive contains plaintext databases, raw message '
                'copies and managed objects. Files imported in Reference mode are '
                'not included and must be backed up separately.')
        publish_stage(stage, dest)
        return result
