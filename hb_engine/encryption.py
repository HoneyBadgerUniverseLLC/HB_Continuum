# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Create and unlock a new encrypted HB Continuum archive.

Two secrets exist, with separate jobs:

``database key``   derived from the password with scrypt and used for SQLCipher.
``content key``    32 random bytes that encrypt preserved objects, wrapped under
                   the database key with AES-256-GCM (domain-separated AAD).

Separating them means a password change rewraps one small blob plus a SQLCipher
rekey; preserved objects are never re-encrypted, and the same password never
becomes the same key across archives. The descriptor holds public KDF
parameters and the *wrapped* content key only - never the password, the
database key or the unwrapped content key. Both keys live in process memory and
are overwritten on an explicit lock.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import warnings
import tempfile
import threading
from pathlib import Path

from . import db

DESCRIPTOR_NAME = '.hb-encryption.json'
ROTATION_PENDING = '.hb-rotation-pending'
DATABASES = ('archive.sqlite3', 'research.sqlite3', 'catalog.sqlite3')
MIN_PASSWORD = 12
MAX_PASSWORD = 1024
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 64 * 1024 * 1024
SALT_BYTES = 16
CONTENT_KEY_BYTES = 32
OBJECT_CODEC = 'aes-256-gcm-chunked-v1'


class EncryptionError(ValueError):
    """Encrypted archive creation or unlocking failed."""


def descriptor_path(root):
    return Path(root).expanduser() / DESCRIPTOR_NAME


def is_encrypted_archive(root):
    return descriptor_path(root).is_file()


def _validate_descriptor(value):
    if not isinstance(value, dict) or value.get('version') not in (1, 2):
        raise EncryptionError('unsupported encryption descriptor')
    if value.get('kdf') != 'scrypt' or value.get('cipher') != 'sqlcipher':
        raise EncryptionError('unsupported encryption descriptor')
    wrapped = value.get('wrapped_content_key')
    if value.get('version') == 2:
        if not isinstance(wrapped, dict) or set(wrapped) != {'nonce', 'ciphertext'}:
            raise EncryptionError('invalid encryption descriptor')
        if value.get('objects') != OBJECT_CODEC:
            raise EncryptionError('unsupported object codec')
    try:
        salt = base64.b64decode(value['salt'], validate=True)
        n = value['n']
        r = value['r']
        p = value['p']
        dklen = value['dklen']
    except (KeyError, TypeError, ValueError):
        raise EncryptionError('invalid encryption descriptor') from None
    if not 8 <= len(salt) <= 64:
        raise EncryptionError('invalid encryption salt')
    if (not isinstance(n, int) or isinstance(n, bool) or n < 2 ** 14
            or n > 2 ** 20 or n & (n - 1)):
        raise EncryptionError('invalid scrypt cost')
    if (not isinstance(r, int) or isinstance(r, bool) or not 1 <= r <= 16
            or not isinstance(p, int) or isinstance(p, bool) or not 1 <= p <= 4):
        raise EncryptionError('invalid scrypt parameters')
    if dklen != db.KEY_BYTES:
        raise EncryptionError('invalid derived key length')
    result = {'version': value['version'], 'kdf': 'scrypt', 'cipher': 'sqlcipher',
              'salt': salt, 'n': n, 'r': r, 'p': p, 'dklen': dklen}
    if value['version'] == 2:
        result['wrapped_content_key'] = dict(wrapped)
        result['objects'] = OBJECT_CODEC
    return result


def read_descriptor(root):
    path = descriptor_path(root)
    try:
        return _validate_descriptor(json.loads(path.read_text(encoding='utf-8')))
    except FileNotFoundError:
        raise EncryptionError('archive is not encrypted') from None
    except (OSError, json.JSONDecodeError):
        raise EncryptionError('invalid encryption descriptor') from None


def _derive_key(password, descriptor):
    if not isinstance(password, str):
        raise EncryptionError('password must be text')
    if not password or len(password) > MAX_PASSWORD:
        raise EncryptionError('password is empty or too long')
    return hashlib.scrypt(
        password.encode('utf-8'), salt=descriptor['salt'],
        n=descriptor['n'], r=descriptor['r'], p=descriptor['p'],
        dklen=descriptor['dklen'], maxmem=SCRYPT_MAXMEM)


def _descriptor_payload(descriptor):
    payload = {
        'version': descriptor.get('version', 1), 'kdf': 'scrypt',
        'cipher': 'sqlcipher',
        'salt': base64.b64encode(descriptor['salt']).decode('ascii'),
        'n': descriptor['n'], 'r': descriptor['r'], 'p': descriptor['p'],
        'dklen': descriptor['dklen'],
    }
    if descriptor.get('wrapped_content_key') is not None:
        payload['wrapped_content_key'] = descriptor['wrapped_content_key']
        payload['objects'] = OBJECT_CODEC
    return payload


def _write_descriptor(staging, descriptor):
    path = descriptor_path(staging)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(_descriptor_payload(descriptor), handle, sort_keys=True, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _rewrite_descriptor(root, descriptor):
    """Atomically replace an existing descriptor (used for in-place upgrades)."""
    path = descriptor_path(root)
    temporary = path.with_name(DESCRIPTOR_NAME + '.new')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(_descriptor_payload(descriptor), handle, sort_keys=True, indent=2)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _close_archive(archive, catalog, research):
    for close in (getattr(research, 'close', None),
                  getattr(catalog, 'close', None),
                  getattr(getattr(archive, 'db', None), 'close', None)):
        if close is not None:
            try:
                close()
            except Exception:
                pass


_CONTENT_KEYS: dict[str, bytearray] = {}
_CONTENT_LOCK = threading.Lock()


def _resolved(root):
    return str(Path(root).expanduser().resolve())


def bind_content_key(root, key):
    """Hold the content key for an unlocked archive, overwriting any previous one."""
    if len(key) != CONTENT_KEY_BYTES:
        raise EncryptionError('content key must be 32 bytes')
    with _CONTENT_LOCK:
        previous = _CONTENT_KEYS.get(_resolved(root))
        if previous is not None:
            for index in range(len(previous)):
                previous[index] = 0
        _CONTENT_KEYS[_resolved(root)] = bytearray(key)


def clear_content_key(root):
    with _CONTENT_LOCK:
        value = _CONTENT_KEYS.pop(_resolved(root), None)
        if value is not None:
            for index in range(len(value)):
                value[index] = 0


def content_key(root):
    """Return a copy of the content key for an unlocked archive, or ``None``."""
    with _CONTENT_LOCK:
        value = _CONTENT_KEYS.get(_resolved(root))
        return bytes(value) if value is not None else None


def objects_codec(root, codec_module=None):
    """Return the codec used for preserved objects in this archive.

    A plaintext archive stores objects as exact copies; an encrypted archive
    requires the unlocked content key and raises ``ObjectLocked`` otherwise, so
    nothing silently reads ciphertext as plaintext.
    """
    from . import objects as objects_module
    return objects_module.codec_for(root, content_key(root))


def _upgrade_descriptor(root, descriptor, key):
    """Add a content key to a version-1 descriptor, atomically."""
    from . import objects_crypto
    content = os.urandom(CONTENT_KEY_BYTES)
    upgraded = dict(descriptor)
    upgraded['version'] = 2
    upgraded['objects'] = OBJECT_CODEC
    upgraded['wrapped_content_key'] = objects_crypto.wrap_content_key(key, content)
    _rewrite_descriptor(root, upgraded)
    return content


def create(root, password, *, initialize=True):
    """Create three empty encrypted databases in a new archive directory.

    The destination must not exist or must be an empty directory. Creation is
    staged under the parent and renamed into place only after all databases and
    the descriptor are complete. No plaintext database is created.
    """
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise EncryptionError(
            f'password must be at least {MIN_PASSWORD} characters')
    if not db.encryption_available():
        raise db.EncryptionUnavailable(
            'encrypted archive creation requires the optional sqlcipher3 package')
    if len(password) > MAX_PASSWORD:
        raise EncryptionError('password is too long')
    root = Path(root).expanduser().resolve()
    if root.exists():
        if not root.is_dir() or any(root.iterdir()):
            raise EncryptionError('destination already exists and is not empty')
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix='.hb-encryption-', dir=root.parent))
    os.chmod(staging, 0o700)
    salt = os.urandom(SALT_BYTES)
    descriptor = {'salt': salt, 'n': SCRYPT_N, 'r': SCRYPT_R,
                  'p': SCRYPT_P, 'dklen': db.KEY_BYTES}
    key = _derive_key(password, descriptor)
    from . import objects_crypto
    # Encrypted object storage needs the optional cryptography package. Without
    # it an encrypted archive is still created and the databases are still
    # encrypted; it simply carries no content key, so nothing can silently fall
    # back to storing objects in the clear.
    content = None
    if objects_crypto.available():
        content = os.urandom(CONTENT_KEY_BYTES)
        descriptor = {**descriptor, 'version': 2, 'objects': OBJECT_CODEC,
                      'wrapped_content_key': objects_crypto.wrap_content_key(
                          key, content)}
    archive = catalog = research = None
    try:
        db.bind_session_key(staging, key)
        if content is not None:
            bind_content_key(staging, content)
        if initialize:
            from .catalog import Catalog
            from .dispatch import Archive
            from .research import Research
            archive = Archive(staging)
            catalog = Catalog(staging)
            research = Research(archive)
            _close_archive(archive, catalog, research)
        else:
            for name in DATABASES:
                conn = db.connect(staging / name, key=key)
                conn.close()
        _write_descriptor(staging, descriptor)
        db.clear_session_key(staging)
        clear_content_key(staging)
        if root.exists():
            root.rmdir()
        os.replace(staging, root)
    except BaseException:
        _close_archive(archive, catalog, research)
        db.clear_session_key(staging)
        clear_content_key(staging)
        shutil.rmtree(staging, ignore_errors=True)
        raise
    db.bind_session_key(root, key)
    if content is not None:
        bind_content_key(root, content)
    return status(root)


def _sync_directory(path):
    # POSIX directory fsync orders rename/unlink metadata. Windows directory
    # handles need a separate platform-specific durability qualification.
    if os.name == 'nt':
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _descriptor_digest(descriptor):
    data = json.dumps(_descriptor_payload(descriptor), sort_keys=True,
                      separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def _file_digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def _sync_file(path):
    # Open writable on Windows, where flushing a read-only handle can fail.
    with path.open('r+b') as handle:
        os.fsync(handle.fileno())


def _rotation_snapshot(root, paths, old_descriptor, new_descriptor, old_key):
    """Publish verified encrypted rollback copies before the first rekey."""
    from .backup import copydb
    pending = root / ROTATION_PENDING
    if pending.exists() or pending.is_symlink():
        raise EncryptionError('unfinished password rotation; unlock to recover first')
    stage = Path(tempfile.mkdtemp(prefix='.hb-rotation-stage-', dir=root))
    try:
        hashes = {}
        for path in paths:
            target = stage / path.name
            copydb(path, target, key=old_key)
            os.chmod(target, 0o600)
            if not _rotation_key_opens(target, old_key):
                raise EncryptionError('rotation backup failed key verification')
            _sync_file(target)
            hashes[path.name] = _file_digest(target)
        manifest = {'version': 1, 'old': _descriptor_digest(old_descriptor),
                    'new': _descriptor_digest(new_descriptor), 'databases': hashes}
        with (stage / 'manifest.json').open('x', encoding='utf-8') as handle:
            json.dump(manifest, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        _sync_directory(stage)
        os.rename(stage, pending)
        _sync_directory(root)
    except BaseException:
        # Once published, retain the snapshots even on a directory-sync error.
        # No subsequent rekey has started if this helper raises.
        if stage.exists():
            shutil.rmtree(stage)
        raise


def _rotation_manifest(root):
    pending = root / ROTATION_PENDING
    if pending.is_symlink() or not pending.is_dir():
        raise EncryptionError('invalid rotation recovery directory')
    try:
        path = pending / 'manifest.json'
        if path.is_symlink() or not path.is_file():
            raise ValueError('missing manifest')
        manifest = json.loads(path.read_text(encoding='utf-8'))
        hashes = manifest['databases']
        if (manifest['version'] != 1 or not isinstance(hashes, dict)
                or 'archive.sqlite3' not in hashes
                or not set(hashes).issubset(DATABASES)):
            raise ValueError('invalid manifest')
        for value in [manifest['old'], manifest['new'], *hashes.values()]:
            if (not isinstance(value, str) or len(value) != 64
                    or any(c not in '0123456789abcdef' for c in value)):
                raise ValueError('invalid digest')
        return manifest
    except (OSError, ValueError, KeyError, TypeError):
        raise EncryptionError('invalid password rotation recovery manifest') from None


def _clear_rotation_snapshot(root):
    """Remove copies only after the live files and descriptor are verified.

    Manifest is last so interrupted cleanup can be retried after verification.
    """
    pending = root / ROTATION_PENDING
    if not pending.exists():
        return
    manifest = _rotation_manifest(root)
    for name in manifest['databases']:
        (pending / name).unlink(missing_ok=True)
    _sync_directory(pending)
    # Rename the empty-of-database-copies directory before deleting its manifest:
    # a crash cannot leave a live recovery marker without its manifest.
    done = Path(tempfile.mkdtemp(prefix='.hb-rotation-clean-', dir=root))
    done.rmdir()
    os.rename(pending, done)
    _sync_directory(root)
    shutil.rmtree(done)
    _sync_directory(root)


# tempfile's generated suffix is eight lowercase alphanumeric/underscore
# characters. Never treat an arbitrary user directory as a recovery workspace.
_ROTATION_ORPHAN = re.compile(r'\.hb-rotation-(stage|clean|restore)-[a-z0-9_]{8}\Z')


def _rotation_orphans(root):
    return [path for path in root.iterdir() if _ROTATION_ORPHAN.fullmatch(path.name)]


def _cleanup_rotation_orphans(root):
    """Only under sync_lock, after verifying the live archive and descriptor.

    A pending snapshot is authoritative until recovery has completed. Refuse
    symlinks, unexpected entries and unrecognized staging names rather than
    recursively deleting anything selected by a wildcard.
    """
    pending = root / ROTATION_PENDING
    if pending.exists() or pending.is_symlink():
        return
    allowed_stage = {'manifest.json'}
    for name in DATABASES:
        allowed_stage.update(name + suffix for suffix in ('', '-wal', '-shm', '-journal'))
    for path in _rotation_orphans(root):
        try:
            kind = _ROTATION_ORPHAN.fullmatch(path.name).group(1)
            mode = path.lstat().st_mode
            if kind == 'restore':
                if not stat.S_ISREG(mode):
                    raise OSError('unexpected recovery temporary file type')
                path.unlink()
                continue
            if not stat.S_ISDIR(mode):
                raise OSError('unexpected recovery directory type')
            allowed = allowed_stage if kind == 'stage' else {'manifest.json'}
            entries = list(path.iterdir())
            if any(child.name not in allowed or
                   not stat.S_ISREG(child.lstat().st_mode) for child in entries):
                raise OSError('unexpected recovery directory contents')
            # Do not recurse or follow links. If interrupted, another unlock
            # can retry the same strictly bounded list.
            for child in entries:
                child.unlink()
            _sync_directory(path)
            path.rmdir()
        except OSError as exc:
            warnings.warn(f'Preserved rotation orphan {path.name}: {exc}',
                          RuntimeWarning, stacklevel=2)
    _sync_directory(root)


def _recover_rotation(root, descriptor, key):
    """Under sync_lock, recover the descriptor's currently authoritative key.

    Never replace live files unless every encrypted snapshot is authenticated
    by its key and matches the recorded bytes. Keep snapshots intact until all
    restored files are verified, making recovery repeatable after interruption.
    """
    pending = root / ROTATION_PENDING
    manifest = _rotation_manifest(root)
    state = _descriptor_digest(descriptor)
    if state not in (manifest['old'], manifest['new']):
        raise EncryptionError('password rotation descriptor conflicts with recovery checkpoint')
    paths = [root / name for name in manifest['databases']]
    if any(path.is_symlink() for path in paths):
        raise EncryptionError('unsafe rotation database path')
    if all(_rotation_key_opens(path, key) for path in paths):
        _clear_rotation_snapshot(root)
        return
    if state != manifest['old']:
        raise EncryptionError('committed password rotation needs manual recovery')
    for path in paths:
        snapshot = pending / path.name
        if (snapshot.is_symlink() or not snapshot.is_file()
                or _file_digest(snapshot) != manifest['databases'][path.name]
                or not _rotation_key_opens(snapshot, key)):
            raise EncryptionError('incorrect password or invalid rotation recovery snapshot')
    # All backup files validated first. A second crash can replay this loop.
    for path in paths:
        if _rotation_key_opens(path, key):
            continue
        fd, tmp_name = tempfile.mkstemp(prefix='.hb-rotation-restore-', dir=root)
        os.close(fd)
        temp = Path(tmp_name)
        try:
            shutil.copyfile(pending / path.name, temp)
            _sync_file(temp)
            if _file_digest(temp) != manifest['databases'][path.name]:
                raise EncryptionError('rotation recovery copy verification failed')
            # A replaced DB cannot be paired with another key's WAL/SHM.
            for suffix in ('-wal', '-shm', '-journal'):
                path.with_name(path.name + suffix).unlink(missing_ok=True)
            os.replace(temp, path)
            _sync_directory(root)
        finally:
            temp.unlink(missing_ok=True)
    if not all(_rotation_key_opens(path, key) for path in paths):
        raise EncryptionError('password rotation recovery could not be verified')
    _clear_rotation_snapshot(root)


def unlock(root, password):
    """Derive the key and verify every existing database before binding it."""
    root = Path(root).expanduser().resolve()
    descriptor = read_descriptor(root)
    key = _derive_key(password, descriptor)
    pending = root / ROTATION_PENDING
    if pending.exists() or pending.is_symlink():
        from .sync_lock import sync_lock, SyncBusy
        try:
            with sync_lock(root):
                if read_descriptor(root) != descriptor:
                    raise EncryptionError('archive changed during unlock; retry')
                _recover_rotation(root, descriptor, key)
        except SyncBusy as exc:
            raise EncryptionError(str(exc)) from None
    try:
        for name in DATABASES:
            path = root / name
            if not path.is_file():
                continue
            conn = db.connect(path, key=key, readonly=True)
            try:
                conn.execute('SELECT count(*) FROM sqlite_master').fetchone()
            finally:
                conn.close()
    except db.EncryptionUnavailable:
        raise
    except Exception:
        raise EncryptionError(
            'incorrect password or unreadable encrypted archive') from None
    from . import objects_crypto
    if descriptor['version'] == 2:
        try:
            content = objects_crypto.unwrap_content_key(
                key, descriptor['wrapped_content_key'])
        except objects_crypto.ObjectAuthenticationError:
            raise EncryptionError(
                'incorrect password or unreadable encrypted archive') from None
    elif objects_crypto.available():
        # A version-1 archive predates managed objects. Add a content key on the
        # first successful unlock; the database key itself is unchanged.
        content = _upgrade_descriptor(root, descriptor, key)
        descriptor = read_descriptor(root)
    else:
        content = None
    # Authentication and database checks must precede orphan removal. Recheck
    # under the same cooperative write lock used by password rotation.
    if _rotation_orphans(root):
        from .sync_lock import sync_lock, SyncBusy
        try:
            with sync_lock(root):
                if (read_descriptor(root) != descriptor
                        or (root / ROTATION_PENDING).exists()
                        or (root / ROTATION_PENDING).is_symlink()
                        or not (root / 'archive.sqlite3').is_file()
                        or not all(_rotation_key_opens(root / name, key)
                                   for name in DATABASES if (root / name).exists())):
                    raise EncryptionError('archive changed before rotation cleanup; retry')
                _cleanup_rotation_orphans(root)
        except SyncBusy as exc:
            raise EncryptionError(str(exc)) from None
    db.bind_session_key(root, key)
    if content is not None:
        bind_content_key(root, content)
    return status(root)


def _rekey_database(path, old_key, new_key):
    """Rekey one SQLCipher file with PRAGMA rekey; raise on any failure."""
    driver = db._sqlcipher()
    conn = driver.connect(str(path), timeout=30)
    try:
        conn.execute(f'PRAGMA key = "x\'{bytes(old_key).hex()}\'"')
        conn.execute('PRAGMA cipher_memory_security=ON')
        conn.execute('SELECT count(*) FROM sqlite_master').fetchone()
        conn.execute(f'PRAGMA rekey = "x\'{bytes(new_key).hex()}\'"')
        conn.execute('SELECT count(*) FROM sqlite_master').fetchone()
    finally:
        conn.close()


def _rotation_key_opens(path, key):
    """Independently verify a database after the rekey connection is closed."""
    if not path.is_file() or path.is_symlink():
        return False
    try:
        conn = db.connect(path, key=key, readonly=True)
        try:
            conn.execute('SELECT count(*) FROM sqlite_master').fetchone()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def change_password(root, old_password, new_password):
    """Rotate the password: rekey every database and rewrap the content key.

    Preserved objects are **not** re-encrypted: they are sealed under the
    archive content key, which is merely rewrapped under the new password-
    derived key. Verify all database keys before and after rekeying. Ordinary
    errors before descriptor publication trigger a verified rollback; errors
    after publication are reported according to the actual descriptor/key state.
    A durable encrypted snapshot precedes mutation; unlock recovers a pending
    interrupted rotation using the currently authoritative descriptor.
    """
    root = Path(root).expanduser().resolve()
    if not is_encrypted_archive(root):
        raise EncryptionError('archive is not encrypted')
    if not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD:
        raise EncryptionError(
            f'password must be at least {MIN_PASSWORD} characters')
    if len(new_password) > MAX_PASSWORD:
        raise EncryptionError('password is too long')
    if new_password == old_password:
        raise EncryptionError('the new password must differ from the old one')
    descriptor = read_descriptor(root)
    old_key = _derive_key(old_password, descriptor)
    from . import objects_crypto
    content = None
    if descriptor['version'] == 2:
        try:
            content = objects_crypto.unwrap_content_key(
                old_key, descriptor['wrapped_content_key'])
        except objects_crypto.ObjectAuthenticationError:
            raise EncryptionError(
                'incorrect password or unreadable encrypted archive') from None
    elif objects_crypto.available():
        content = os.urandom(CONTENT_KEY_BYTES)
    new_salt = os.urandom(SALT_BYTES)
    new_descriptor = dict(descriptor)
    new_descriptor['salt'] = new_salt
    new_key = _derive_key(new_password, new_descriptor)
    paths = [root / name for name in DATABASES if (root / name).is_file()]
    if not paths or not all(_rotation_key_opens(path, old_key) for path in paths):
        raise EncryptionError('incorrect password or unreadable encrypted archive')
    # Complete wrapping before touching the databases: it can itself fail.
    if content is not None:
        new_descriptor['version'] = 2
        new_descriptor['objects'] = OBJECT_CODEC
        new_descriptor['wrapped_content_key'] = objects_crypto.wrap_content_key(
            new_key, content)
    from .sync_lock import sync_lock, SyncBusy
    try:
        with sync_lock(root):
            if read_descriptor(root) != descriptor or not all(
                    _rotation_key_opens(path, old_key) for path in paths):
                raise EncryptionError('archive changed before password rotation')
            _cleanup_rotation_orphans(root)
            _rotation_snapshot(root, paths, descriptor, new_descriptor, old_key)
            try:
                for path in paths:
                    _rekey_database(path, old_key, new_key)
                    if not _rotation_key_opens(path, new_key):
                        raise EncryptionError('new database key failed verification')
                _rewrite_descriptor(root, new_descriptor)
                if read_descriptor(root) != new_descriptor:
                    raise EncryptionError('new encryption descriptor failed verification')
            except BaseException:
                # A write may fail after os.replace (for example directory fsync).
                # Never roll database keys back under an already-new descriptor.
                db.clear_session_key(root)
                clear_content_key(root)
                try:
                    observed = read_descriptor(root)
                except EncryptionError:
                    observed = None
                if observed == new_descriptor and all(
                        _rotation_key_opens(path, new_key) for path in paths):
                    raise EncryptionError(
                        'password change was committed but final publication reported an error; '
                        'the new password opens all databases, verify a backup before continuing') from None
                if observed != descriptor:
                    raise EncryptionError(
                        'password change failed with an uncertain descriptor; '
                        'do not retry or modify the archive; recovery is required') from None
                # Inspect every path, including a rekey call that changed a key
                # and then raised. No unverified rollback-success claims.
                for path in paths:
                    if _rotation_key_opens(path, old_key):
                        continue
                    if _rotation_key_opens(path, new_key):
                        try:
                            _rekey_database(path, new_key, old_key)
                        except Exception:
                            # Independently check the actual state below, even
                            # when the rollback call raises after changing a key.
                            pass
                if all(_rotation_key_opens(path, old_key) for path in paths):
                    _clear_rotation_snapshot(root)
                    raise EncryptionError(
                        'password change failed; rollback verified, the old password '
                        'opens all databases') from None
                raise EncryptionError(
                    'password change failed; rollback could not be verified. '
                    'Do not retry or modify the archive; recovery is required') from None
            _clear_rotation_snapshot(root)
    except SyncBusy as exc:
        raise EncryptionError(str(exc)) from None
    db.bind_session_key(root, new_key)
    if content is not None:
        bind_content_key(root, content)
    else:
        clear_content_key(root)
    return status(root)


def lock(root):
    db.clear_session_key(root)
    clear_content_key(root)
    return status(root)


def status(root):
    root = Path(root).expanduser().resolve()
    encrypted = is_encrypted_archive(root)
    databases = {}
    for name in DATABASES:
        path = root / name
        if path.is_file():
            databases[name] = {
                'encrypted': db.is_encrypted_file(path),
                'bytes': path.stat().st_size,
            }
    from . import objects_crypto
    has_content_key = content_key(root) is not None
    descriptor_version = None
    warning = None
    if encrypted:
        try:
            descriptor_version = read_descriptor(root)['version']
        except EncryptionError:
            descriptor_version = None
        if descriptor_version == 1:
            warning = ('this archive has no wrapped content key, so preserved '
                       'objects cannot be read or written; unlock it with a build '
                       'that includes the optional cryptography package')
    return {'encrypted': encrypted,
            'unlocked': db.session_unlocked(root),
            'content_key_available': has_content_key,
            'objects': OBJECT_CODEC if has_content_key else 'copy-v1',
            'descriptor_version': descriptor_version,
            'warning': warning,
            'available': db.encryption_available(),
            'databases': databases}
