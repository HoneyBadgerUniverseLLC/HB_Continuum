# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""One entry point for importing anything a user points at.

The individual importers each know their own source. This module answers the
question that comes *before* choosing one: given these files and folders, what
will actually happen?

``survey`` classifies every file, asks each importer's own preview for counts it
already knows how to compute, and reports source size, additional storage,
supported versus unsupported formats, and the two different promises —
preservation coverage and index coverage. It writes nothing.

``run`` then dispatches each group to its importer and merges the counts, keeping
preserved objects, indexed records, duplicates, unsupported entries and errors
as separate numbers, because a file can be safely archived without being
searchable and the totals must never hide that.

Classification is deliberately simple and documented: the extension, plus an
explicit Facebook-export marker. Unknown files are preserved by Preserve mode and
reported as unsupported for indexing, never guessed at.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

EMAIL_SUFFIXES = ('.eml',)
MBOX_SUFFIXES = ('.mbox', '.mbx')
ARCHIVE_SUFFIXES = ('.zip', '.tar', '.gz', '.tgz', '.7z', '.rar')
STRUCTURED_SUFFIXES = ('.ics', '.vcf', '.log')
FACEBOOK_MARKERS = ('your_activity_across_facebook', 'your_posts', 'your_comments',
                    'your_reactions', 'messages', 'posts')

GROUPS = ('email', 'mbox', 'facebook', 'documents', 'structured', 'unsupported')
MAX_INPUTS = 200_000


class IntakeError(ValueError):
    """The requested import cannot be surveyed or run as asked."""


def _walk(raw, problems, limit=MAX_INPUTS):
    """Every regular file below the inputs, skipping symlinks and dot entries."""
    root = Path(raw).expanduser()
    if root.is_symlink():
        problems.append(f'{root}: symbolic links are not imported')
        return
    if not root.exists():
        problems.append(f'{root}: not found')
        return
    if root.is_file():
        yield root, root.parent
        return
    for child in sorted(root.rglob('*')):
        if any(part.startswith('.') for part in child.relative_to(root).parts):
            continue
        if child.is_symlink():
            problems.append(f'{child}: symbolic links are not imported')
            continue
        if child.is_file():
            yield child, root
        if len(problems) > limit:
            raise IntakeError('too many problems while scanning the input')


def classify(path, input_root=None, facebook_roots=()):
    """Which importer owns this file."""
    name = path.name.lower()
    if name.endswith(EMAIL_SUFFIXES):
        return 'email'
    if name.endswith(MBOX_SUFFIXES):
        return 'mbox'
    if name.endswith(STRUCTURED_SUFFIXES):
        return 'structured'
    if name.endswith('.json'):
        for root in facebook_roots:
            try:
                path.relative_to(root)
            except ValueError:
                continue
            return 'facebook'
        return 'unsupported'
    if name.endswith(ARCHIVE_SUFFIXES):
        return 'unsupported'
    return 'documents'


def _facebook_roots(files):
    """Directories that look like a Facebook export, decided once per input."""
    roots = set()
    for path in files:
        if _is_facebook_export_dir(path.parent):
            roots.add(path.parent)
        elif _is_facebook_export_dir(path.parent.parent):
            roots.add(path.parent.parent)
    return sorted(roots)


def _is_facebook_export_dir(directory):
    if not directory.is_dir():
        return False
    if (directory / 'your_activity_across_facebook').is_dir():
        return True
    for marker in FACEBOOK_MARKERS[:4]:
        if any(directory.glob(f'{marker}*.json')):
            return True
    messages = directory / 'messages'
    if messages.is_dir() and any(messages.glob('*.json')):
        return True
    inbox = messages / 'inbox'
    if inbox.is_dir():
        return True
    return False


def _storage_estimate(root, paths):
    """Additional bytes Preserve mode would add, without writing anything.

    ``ObjectStore.estimate`` opens the store, and opening a store creates
    directories. A survey must not have that effect, so this hashes the inputs
    and reads the archive's existing content hashes read-only instead.
    """
    import shutil
    seen = set()
    files = 0
    total = 0
    additional = 0
    duplicates = 0
    duplicate_bytes = 0
    problems = []
    known = _known_hashes(root)
    for raw in paths:
        path = Path(raw).expanduser()
        try:
            size = path.stat().st_size
        except OSError:
            problems.append(f'{path}: cannot be read')
            continue
        files += 1
        total += size
        try:
            digest = hashlib.sha256()
            with open(path, 'rb') as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b''):
                    digest.update(chunk)
        except OSError:
            problems.append(f'{path}: cannot be read')
            continue
        hexdigest = digest.hexdigest()
        if hexdigest in seen or hexdigest in known:
            duplicates += 1
            duplicate_bytes += size
        else:
            seen.add(hexdigest)
            additional += size
    probe = Path(root).expanduser()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(str(probe)).free
    except OSError:
        free = None
    return {'files': files, 'bytes': total, 'duplicates': duplicates,
            'duplicate_bytes': duplicate_bytes, 'additional_bytes': additional,
            'free_bytes': free, 'sufficient': free is None or free > additional,
            'problems': problems[:50], 'problem_count': len(problems)}


def _known_hashes(root):
    """Content hashes already in the archive, read without creating anything."""
    import sqlite3
    path = Path(root).expanduser() / 'catalog.sqlite3'
    if not path.is_file():
        return set()
    try:
        conn = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=5)
    except sqlite3.Error:
        return set()
    try:
        return {row[0] for row in conn.execute('SELECT content_hash FROM objects')}
    except sqlite3.Error:
        # Encrypted catalogue, or one that predates managed objects.
        return set()
    finally:
        conn.close()


def _document_preview(paths):
    from . import documents
    return documents.preview(paths)


def _facebook_preview(paths):
    from . import facebook
    return facebook.preview(paths)


def _mbox_preview(path):
    from . import mbox
    try:
        return mbox.preview(path)
    except (ValueError, OSError) as exc:
        return {'error': f'{type(exc).__name__}: {exc}'}


def _structured_preview(path, ctx):
    from . import importers
    previews = []
    for importer in importers.detect(path):
        try:
            previews.append(importer.preview(Path(path), ctx).as_dict())
        except Exception as exc:  # an importer refusing a file is not fatal
            previews.append({'importer': importer.name,
                             'error': f'{type(exc).__name__}: {exc}'})
    return previews


def survey(paths, root, storage_mode=None):
    """Describe what importing *paths* into *root* would do. Writes nothing."""
    inputs = [Path(path).expanduser() for path in paths]
    if not inputs:
        raise IntakeError('at least one file or folder is required')
    problems = []
    files = []
    for raw in inputs:
        for path, input_root in _walk(raw, problems):
            files.append((path, input_root))
    facebook_roots = _facebook_roots([path for path, _ in files])
    groups = {name: [] for name in GROUPS}
    for path, input_root in files:
        groups[classify(path, input_root, facebook_roots)].append(path)

    source_bytes = 0
    unsupported = []
    for path in files:
        try:
            source_bytes += path[0].stat().st_size
        except OSError:
            problems.append(f'{path[0]}: cannot be read')
    for path in groups['unsupported']:
        unsupported.append({'path': str(path),
                            'reason': _unsupported_reason(path)})

    report = {
        'inputs': [str(path) for path in inputs],
        'files_discovered': len(files),
        'source_bytes': source_bytes,
        'groups': {name: len(paths) for name, paths in groups.items()},
        'unsupported': unsupported[:200],
        'unsupported_count': len(unsupported),
        'problems': problems[:200],
        'problem_count': len(problems),
        'warnings': [],
        'index_coverage': {},
        'preservation': {},
        'storage_mode': None,
        'encrypted': (Path(root).expanduser() / '.hb-encryption.json').is_file(),
        'facebook_roots': [str(path) for path in facebook_roots],
    }

    if storage_mode is None:
        try:
            from .preferences import load as load_prefs
            storage_mode = load_prefs(root).get('storage_mode', 'Reference')
        except (OSError, ValueError):
            storage_mode = 'Reference'
    report['storage_mode'] = storage_mode
    report['preservation'] = {
        'mode': storage_mode,
        'would_preserve_every_discovered_file': storage_mode == 'Preserve',
        'note': ('Preserve copies each source file into the archive; Reference '
                 'keeps only a path, so the original must stay where it is.'),
    }

    emails = groups['email']
    report['index_coverage']['email'] = {'messages': len(emails)}
    if groups['mbox']:
        report['index_coverage']['mbox'] = {
            'files': len(groups['mbox']),
            'previews': [_mbox_preview(path) for path in groups['mbox']]}
    if groups['facebook']:
        preview = _facebook_preview([str(path) for path in facebook_roots]
                                    or [str(path) for path in groups['facebook']])
        report['index_coverage']['facebook'] = {
            'licensed_to_index': preview.get('supported_records', 0),
            'not_indexable': preview.get('unsupported_records', 0),
            'warnings': preview.get('warnings', [])[:20]}
        report['warnings'].extend(preview.get('warnings', [])[:20])
    if groups['documents']:
        preview = _document_preview([str(path) for path in groups['documents']])
        report['index_coverage']['documents'] = {
            'supported_files': preview.get('supported_files', 0),
            'unsupported_files': preview.get('unsupported_files', 0),
            'files': len(groups['documents'])}
        report['warnings'].extend(preview.get('warnings', [])[:20])
    if groups['structured']:
        from .importers import ArchiveContext
        ctx = ArchiveContext(Path(root))
        report['index_coverage']['structured'] = {
            'files': len(groups['structured']),
            'previews': [_structured_preview(path, ctx) for path in groups['structured']]}

    if storage_mode == 'Preserve':
        estimate = _storage_estimate(root, [str(path[0]) for path in files])
        report['preservation']['estimate'] = estimate
        report['estimated_additional_bytes'] = estimate.get('additional_bytes')
        report['free_bytes'] = estimate.get('free_bytes')
        report['sufficient'] = estimate.get('sufficient')
        report['warnings'].extend(estimate.get('problems', [])[:20])
    else:
        report['estimated_additional_bytes'] = 0
        report['free_bytes'] = _disk_free(Path(root))
        report['sufficient'] = True
    return report


def _unsupported_reason(path):
    name = path.name.lower()
    if name.endswith(ARCHIVE_SUFFIXES):
        return ('compressed exports are not unpacked by the importer; extract the '
                'archive first so the files inside can be preserved')
    if name.endswith('.json'):
        return 'JSON outside a recognised Facebook export'
    return 'no importer claims this file type'


def _disk_free(root):
    import shutil
    probe = Path(root).expanduser()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return shutil.disk_usage(str(probe)).free
    except OSError:
        return None


def _object_count(root):
    """How many managed objects an archive holds, or None when unreadable."""
    try:
        from .objects import ObjectStore
        store = ObjectStore(Path(root))
    except Exception:
        return None
    try:
        return store.status()['objects']
    finally:
        store.close()


def _empty_totals():
    return {'files': 0, 'preserved_objects': 0, 'indexed_records': 0,
            'duplicates': 0, 'unsupported': 0, 'errors': []}


def _merge(totals, **counts):
    for key, value in counts.items():
        if key in totals and isinstance(value, int):
            totals[key] += value


def run(paths, root, *, progress=None, cancel_event=None, storage_mode=None):
    """Import every input through its own importer and merge the results."""
    survey_report = survey(paths, root, storage_mode)
    files = []
    problems = list(survey_report['problems'])
    for raw in survey_report['inputs']:
        for path, _ in _walk(raw, problems):
            files.append(path)
    facebook_roots = [Path(item) for item in survey_report['facebook_roots']]
    groups = {name: [] for name in GROUPS}
    for path in files:
        groups[classify(path, None, facebook_roots)].append(path)
    if survey_report['problems']:
        raise IntakeError('; '.join(survey_report['problems'][:5]))

    preserve = survey_report['storage_mode'] == 'Preserve'
    before = _object_count(root)
    totals = _empty_totals()
    report = {'survey': survey_report, 'groups': {}, 'cancelled': False,
              'status': 'ok'}
    total_files = len(files)
    done = 0

    def tick(label, path, status):
        nonlocal done
        done += 1
        if progress is not None:
            progress(done, total_files, label, path, status)

    if groups['email']:
        from .dispatch import Archive
        archive = Archive(root)
        group = {'files': 0, 'messages': 0, 'duplicates': 0, 'errors': []}
        try:
            for path in groups['email']:
                if cancel_event is not None and cancel_event.is_set():
                    report['cancelled'] = True
                    break
                group['files'] += 1
                try:
                    raw = path.read_bytes()
                    digest = hashlib.sha256(raw).hexdigest()
                    known = archive.db.execute(
                        'SELECT 1 FROM messages WHERE hash=?', (digest,)).fetchone()
                    archive.ingest(raw, preserve=preserve)
                    if known:
                        group['duplicates'] += 1
                    else:
                        group['messages'] += 1
                    tick('email', str(path), 'imported')
                except Exception as exc:
                    group['errors'].append({'path': str(path),
                                            'error': f'{type(exc).__name__}: {exc}'})
                    tick('email', str(path), 'error')
        finally:
            archive.db.close()
        totals['files'] += group['files']
        totals['indexed_records'] += group['messages']
        totals['duplicates'] += group['duplicates']
        totals['errors'].extend(group['errors'])
        report['groups']['email'] = group

    if groups['mbox'] and not report['cancelled']:
        from . import mbox
        from .dispatch import Archive
        archive = Archive(root)
        group = {'files': 0, 'messages': 0, 'duplicates': 0, 'errors': []}
        try:
            for path in groups['mbox']:
                if cancel_event is not None and cancel_event.is_set():
                    report['cancelled'] = True
                    break
                outcome = mbox.import_mbox(archive, path, cancel_event=cancel_event)
                group['files'] += 1
                group['messages'] += outcome['imported']
                group['duplicates'] += outcome['existing']
                group['errors'].extend(outcome['errors'][:50])
                if outcome.get('cancelled'):
                    report['cancelled'] = True
                    tick('mbox', str(path), 'cancelled')
                    break
                tick('mbox', str(path), 'imported')
        finally:
            archive.db.close()
        totals['files'] += group['files']
        totals['indexed_records'] += group['messages']
        totals['duplicates'] += group['duplicates']
        totals['errors'].extend(group['errors'])
        report['groups']['mbox'] = group

    if groups['facebook'] and not report['cancelled']:
        from . import facebook
        group = {'files': 0, 'records': 0, 'duplicates': 0, 'unsupported': 0,
                 'preserved_objects': 0, 'errors': [], 'warnings': []}
        counts = facebook.import_files([str(path) for path in facebook_roots]
                                       or [str(path) for path in groups['facebook']],
                                       root, preserve=preserve,
                                       cancel_event=cancel_event)
        group['files'] = counts['files_discovered']
        group['imported'] = counts['files_imported']
        group['records'] = counts['records_imported']
        group['duplicates'] = counts['records_duplicate']
        group['unsupported'] = counts['records_unsupported'] + counts['files_unsupported']
        group['preserved_objects'] = counts['objects_preserved']
        group['warnings'] = counts['warnings'][:50]
        totals['files'] += counts['files_discovered']
        totals['indexed_records'] += counts['records_imported']
        totals['duplicates'] += counts['records_duplicate']
        totals['unsupported'] += group['unsupported']
        totals['preserved_objects'] += counts['objects_preserved']
        report['groups']['facebook'] = group
        if counts.get('parse_errors'):
            group['errors'].append(f"Facebook parse errors: {counts['parse_errors']}")
        if counts.get('objects_failed') or (preserve and not counts.get('preserve')):
            group['errors'].append('Facebook preservation incomplete; review warnings')
        totals['errors'].extend(group['errors'])
        if counts.get('cancelled'):
            report['cancelled'] = True
        tick('facebook', str(root), 'cancelled' if report['cancelled'] else 'imported')

    if groups['documents'] and not report['cancelled']:
        from . import documents
        group = {'files': 0, 'records': 0, 'duplicates': 0, 'unsupported': 0,
                 'preserved_objects': 0, 'errors': []}
        counts = documents.import_files([str(path) for path in groups['documents']],
                                        root, preserve=preserve,
                                        cancel_event=cancel_event)
        group['files'] = counts['files_discovered']
        group['imported'] = counts['files_imported']
        group['records'] = counts['records_imported']
        group['duplicates'] = counts['records_duplicate']
        group['unsupported'] = counts['files_unsupported']
        group['preserved_objects'] = counts['objects_preserved']
        group['errors'] = counts['errors'][:50]
        totals['files'] += counts['files_discovered']
        totals['indexed_records'] += counts['records_imported']
        totals['duplicates'] += counts['records_duplicate']
        totals['unsupported'] += counts['files_unsupported']
        totals['preserved_objects'] += counts['objects_preserved']
        report['groups']['documents'] = group
        totals['errors'].extend(group['errors'])
        if counts.get('cancelled'):
            report['cancelled'] = True
        tick('documents', str(root), 'cancelled' if report['cancelled'] else 'imported')

    if groups['structured'] and not report['cancelled']:
        from . import importers
        ctx = importers.ArchiveContext(Path(root))
        group = {'files': 0, 'records': 0, 'unsupported': 0, 'errors': []}
        for path in groups['structured']:
            if cancel_event is not None and cancel_event.is_set():
                report['cancelled'] = True
                break
            outcome = importers.auto_import(path, ctx)
            group['files'] += 1
            for entry in outcome['reports']:
                group['records'] += int(entry.get('records', 0) or 0)
                group['errors'].extend(
                    [item.get('error') for item in entry.get('errors', [])][:20])
            tick('structured', str(path), 'imported')
        totals['files'] += group['files']
        totals['indexed_records'] += group['records']
        totals['errors'].extend(group['errors'])
        report['groups']['structured'] = group

    totals['unsupported'] += survey_report['unsupported_count']
    # Preserved objects are counted from the store itself rather than summed from
    # the importers, so a duplicate write can never inflate the number.
    after = _object_count(root)
    if before is not None and after is not None:
        totals['preserved_objects'] = max(0, after - before)
    report['totals'] = totals
    if cancel_event is not None and cancel_event.is_set():
        report['cancelled'] = True
    if report['cancelled']:
        report['status'] = 'cancelled'
    elif totals['errors']:
        report['status'] = 'needs_attention'
    return report
