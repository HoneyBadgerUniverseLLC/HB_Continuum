# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Local document ingestion into the source-independent catalog.

Plain text, Markdown, CSV and JSON use built-in UTF-8 extraction. PDF and
DOCX text extraction use optional local libraries when installed; without them
the file is reported as unsupported rather than silently indexed as empty.
Original files are hashed and referenced, never copied, uploaded or modified.
"""
import hashlib, importlib.util, io, json, os
from datetime import datetime, timezone
from pathlib import Path

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TEXT_CHARS = 5_000_000
MAX_PAGES = 1_000
OCR_TIMEOUT_SECONDS = 120
OCR_IMAGE_TYPES = frozenset(('.png', '.jpg', '.jpeg', '.tif', '.tiff', '.bmp'))
TEXT_EXTENSIONS = {'.txt': 'text', '.md': 'markdown', '.markdown': 'markdown',
                   '.csv': 'csv', '.json': 'json', '.pdf': 'pdf', '.docx': 'docx',
                   '.png': 'image', '.jpg': 'image', '.jpeg': 'image',
                   '.tif': 'image', '.tiff': 'image', '.bmp': 'image'}
SUPPORTED = frozenset(TEXT_EXTENSIONS)
BUILTIN = frozenset(('.txt', '.md', '.markdown', '.csv', '.json'))


class DocumentError(ValueError):
    pass


class ExtractionUnavailable(DocumentError):
    pass


def _utcnow():
    return datetime.now(timezone.utc).isoformat()


def _iso_from_mtime(path):
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return None, 'unknown'
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat(), 'second'
    except (OverflowError, OSError, ValueError):
        return None, 'unknown'


def _expand(paths):
    """Return (path, source label) pairs; directories are walked recursively."""
    files = []
    warnings = []
    for raw in paths:
        path = Path(raw).expanduser()
        if path.is_symlink():
            warnings.append(f'{path}: symbolic links are not imported')
            continue
        if path.is_dir():
            for child in sorted(path.rglob('*')):
                if child.name.startswith('.') or any(part.startswith('.')
                                                     for part in child.relative_to(path).parts):
                    continue
                if child.is_symlink():
                    warnings.append(f'{child}: symbolic links are not imported')
                    continue
                if child.is_file():
                    files.append((child, child.relative_to(path).as_posix()))
        elif path.is_file():
            files.append((path, path.name))
        else:
            warnings.append(f'{path}: not found')
    return list(dict.fromkeys(files)), warnings


def binary_extractors_available():
    return (importlib.util.find_spec('pypdf') is not None
            or importlib.util.find_spec('docx') is not None)


def extractor_name(extension):
    extension = extension.lower()
    if extension in BUILTIN:
        return 'builtin'
    if extension == '.pdf':
        return 'pypdf' if importlib.util.find_spec('pypdf') is not None else None
    if extension == '.docx':
        return 'python-docx' if importlib.util.find_spec('docx') is not None else None
    if extension in OCR_IMAGE_TYPES:
        return 'ocr'
    return None


def _text_from_bytes(raw):
    if raw.startswith(b'\xff\xfe') or raw.startswith(b'\xfe\xff'):
        try:
            return raw.decode('utf-16')
        except UnicodeDecodeError:
            raise DocumentError('document is not valid UTF-16 text') from None
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise DocumentError('document is not valid UTF-8 text') from None


def _extract_text(extension, raw):
    text = _text_from_bytes(raw)
    if extension == '.json':
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            raise DocumentError(f'invalid JSON: {exc.msg} at line {exc.lineno}') from None
    return text, [], 'builtin'


PDF_TIMEOUT_SECONDS = 35
PDF_MAX_RESPONSE_BYTES = 32 * 1024 * 1024


def _extract_pdf(raw, page_count_out=None):
    """Parse PDFs in an independently terminable worker, without disk plaintext."""
    import subprocess
    import sys
    if importlib.util.find_spec('pypdf') is None:
        raise ExtractionUnavailable('PDF text extraction requires the optional pypdf package')
    if len(raw) > MAX_FILE_BYTES:
        raise DocumentError('PDF exceeds the input limit')
    if getattr(sys, 'frozen', False):
        command = [sys.executable, '--internal-pdf-worker']
    else:
        command = [sys.executable, '-I', str(Path(__file__).with_name('pdf_worker.py'))]
    try:
        result = subprocess.run(command, input=raw, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=False,
                                timeout=PDF_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DocumentError(f'PDF extraction worker failed: {type(exc).__name__}') from None
    if result.returncode != 0 or len(result.stdout) > PDF_MAX_RESPONSE_BYTES:
        raise DocumentError('PDF extraction worker exceeded limits or exited unsuccessfully')
    try:
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError
        if 'error' in payload:
            raise DocumentError('PDF extraction failed or exceeded resource limits')
        text, pages = payload['text'], payload['pages']
        if page_count_out is not None:
            count = payload['page_count']
            if type(count) is not int or not 0 <= count <= MAX_PAGES:
                raise ValueError
            page_count_out.append(count)
        if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS + 1:
            raise ValueError
        if not isinstance(pages, list) or len(pages) > MAX_PAGES:
            raise ValueError
        for page in pages:
            if (not isinstance(page, dict) or page.get('kind') != 'page'
                    or type(page.get('page')) is not int
                    or not 1 <= page['page'] <= MAX_PAGES
                    or type(page.get('characters')) is not int
                    or not 0 <= page['characters'] <= MAX_TEXT_CHARS + 1):
                raise ValueError
    except DocumentError:
        raise
    except (ValueError, TypeError, KeyError):
        raise DocumentError('PDF extraction worker returned an invalid response') from None
    return text, pages, 'pypdf'


def ocr_available():
    """Report which local OCR tools are on PATH; nothing is installed."""
    import shutil
    return {'tesseract': shutil.which('tesseract'),
            'pdftoppm': shutil.which('pdftoppm')}


def ocr_enabled(prefs):
    """OCR is opt-in: it shells out to local binaries and is off by default."""
    return bool(prefs.get('ocr_enabled'))


def _run_ocr_pipe(command, raw, deadline, output_limit):
    """Run a local tool with bounded pipe output and wall time; not a sandbox."""
    import subprocess
    import threading
    import time

    if len(raw) > MAX_FILE_BYTES or deadline <= time.monotonic():
        raise DocumentError('OCR input or time limit exceeded')
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise DocumentError(f'OCR tool could not start: {type(exc).__name__}') from None
    data = bytearray()
    errors = []

    def stop():
        try:
            proc.kill()
        except OSError:
            pass

    def write_input():
        try:
            with proc.stdin as stream:
                stream.write(raw)
        except (OSError, ValueError):
            errors.append('input pipe failed')
            stop()

    def read_output():
        try:
            with proc.stdout as stream:
                while True:
                    chunk = stream.read(min(65536, output_limit + 1 - len(data)))
                    if not chunk:
                        break
                    if len(data) + len(chunk) > output_limit:
                        errors.append('output limit exceeded')
                        stop()
                        break
                    data.extend(chunk)
        except (OSError, ValueError):
            errors.append('output pipe failed')
            stop()

    workers = [threading.Thread(target=write_input, daemon=True),
               threading.Thread(target=read_output, daemon=True)]
    for worker in workers:
        worker.start()
    try:
        proc.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        stop()
        proc.wait()
        raise DocumentError('OCR time limit exceeded') from None
    finally:
        for worker in workers:
            worker.join(timeout=max(0, min(1, deadline - time.monotonic())))
    if any(worker.is_alive() for worker in workers):
        raise DocumentError('OCR pipe did not close within the time limit')
    if errors or proc.returncode:
        raise DocumentError('OCR tool failed or exceeded resource limits')
    return bytes(data)


def _ocr_image(raw, suffix, tools, deadline=None):
    """Pipe an image to Tesseract without staging plaintext on disk."""
    import time
    if not tools.get('tesseract'):
        raise ExtractionUnavailable('OCR requires the tesseract executable')
    if deadline is None:
        deadline = time.monotonic() + OCR_TIMEOUT_SECONDS
    output = _run_ocr_pipe(
        [tools['tesseract'], 'stdin', 'stdout', '--psm', '6'],
        raw, deadline, (MAX_TEXT_CHARS + 1) * 4)
    return output.decode('utf-8', 'replace')[:MAX_TEXT_CHARS + 1]


def _ocr_pdf(raw, tools, page_count):
    """Render one bounded page at a time over pipes, under one OCR deadline."""
    import time
    if not tools.get('pdftoppm') or not tools.get('tesseract'):
        raise ExtractionUnavailable('PDF OCR requires both pdftoppm and tesseract')
    deadline = time.monotonic() + OCR_TIMEOUT_SECONDS
    parts, pages = [], []
    remaining = MAX_TEXT_CHARS + 1
    for number in range(1, min(page_count, MAX_PAGES) + 1):
        if parts:
            separator = '\n\n'[:remaining]
            parts.append(separator)
            remaining -= len(separator)
        if remaining <= 0:
            break
        rendered = _run_ocr_pipe(
            [tools['pdftoppm'], '-f', str(number), '-l', str(number),
             '-singlefile', '-scale-to', '2000', '-png', '-'],
            raw, deadline, 24 * 1024 * 1024)
        if not rendered.startswith(b'\x89PNG\r\n\x1a\n'):
            raise DocumentError('PDF OCR renderer returned an invalid image')
        text = _ocr_image(rendered, '.png', tools, deadline)[:remaining]
        if text.strip():
            pages.append({'kind': 'page', 'page': number, 'characters': len(text)})
        parts.append(text)
        remaining -= len(text)
    return ''.join(parts), pages


def _extract_docx(raw):
    try:
        import docx
    except ImportError:
        raise ExtractionUnavailable(
            'DOCX text extraction requires the optional python-docx package') from None
    try:
        document = docx.Document(io.BytesIO(raw))
    except Exception as exc:
        raise DocumentError(f'DOCX could not be opened: {type(exc).__name__}') from None
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append(' | '.join(cell.text for cell in row.cells))
    return '\n'.join(parts), [], 'python-docx'


def extract_attachment_text(filename, raw, mime_type=None):
    """Best-effort text from an email attachment; returns '' when unavailable.

    Only PDF and DOCX need this path: text attachments are decoded directly by
    the MIME indexer. Failures are contained so one malformed attachment can
    never reject an otherwise valid message.
    """
    extension = Path(str(filename or '')).suffix.lower()
    kinds = {str(mime_type or '').lower()}
    is_pdf = extension == '.pdf' or 'application/pdf' in kinds
    is_docx = extension == '.docx' or any('wordprocessingml' in kind for kind in kinds)
    if not (is_pdf or is_docx):
        return ''
    if not isinstance(raw, bytes) or len(raw) > MAX_FILE_BYTES:
        return ''
    try:
        text = _extract_pdf(raw)[0] if is_pdf else _extract_docx(raw)[0]
    except DocumentError:
        return ''
    return text[:MAX_TEXT_CHARS]


def extract_bytes(extension, raw, ocr=None, tools=None):
    """Extract text from bytes already read and hashed by the caller."""
    extension = extension.lower()
    if extension not in SUPPORTED:
        raise DocumentError(f'unsupported document type {extension or "(none)"}')
    if len(raw) > MAX_FILE_BYTES:
        raise DocumentError(
            f'file is larger than the {MAX_FILE_BYTES // (1024 * 1024)} MiB limit')
    if extension in BUILTIN:
        text, pages, extractor = _extract_text(extension, raw)
    elif extension == '.pdf':
        page_count = [] if ocr else None
        text, pages, extractor = _extract_pdf(raw, page_count)
    elif extension in OCR_IMAGE_TYPES:
        # Images carry no text layer, so OCR is the only extraction route.
        text, pages, extractor = '', [], 'ocr'
    else:
        text, pages, extractor = _extract_docx(raw)
    if not text.strip() and ocr:
        tools = tools if tools is not None else ocr_available()
        if extension == '.pdf':
            text, pages = _ocr_pdf(raw, tools, page_count[0])
        elif extension in OCR_IMAGE_TYPES:
            text = _ocr_image(raw, extension, tools)
            pages = [{'kind': 'page', 'page': 1, 'characters': len(text)}] if text.strip() else []
        else:
            raise DocumentError('no extractable text and OCR does not apply to this type')
        extractor = 'ocr'
    truncated = len(text) > MAX_TEXT_CHARS
    if truncated:
        text = text[:MAX_TEXT_CHARS]
    if not text.strip():
        raise DocumentError(
            'no extractable text; enable OCR for scanned images and PDFs')
    return {'text': text, 'pages': pages, 'extractor': extractor,
            'truncated': truncated, 'raw': raw}


def extract_document(path):
    """Extract text and page references; never executes document content."""
    path = Path(path)
    return extract_bytes(path.suffix.lower(), path.read_bytes())


def preview(paths):
    files, warnings = _expand(paths)
    result = {'files_discovered': len(files), 'files': [],
              'supported_files': 0, 'unsupported_files': 0,
              'warnings': warnings, 'extractor_warnings': []}
    for path, label in files:
        extension = path.suffix.lower()
        extractor = extractor_name(extension) if extension in SUPPORTED else None
        try:
            size = path.stat().st_size
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            result['files'].append({
                'path': str(path), 'label': label, 'extension': extension,
                'size': 0, 'supported': False, 'extractor': extractor,
            })
            result['unsupported_files'] += 1
            result['warnings'].append(f'{path}: cannot be read ({reason})')
            continue
        supported = (extension in SUPPORTED and extractor is not None
                     and size <= MAX_FILE_BYTES)
        result['files'].append({
            'path': str(path), 'label': label, 'extension': extension,
            'size': size, 'supported': supported, 'extractor': extractor,
        })
        if supported:
            result['supported_files'] += 1
        else:
            result['unsupported_files'] += 1
        if extension in SUPPORTED and extractor is None:
            result['extractor_warnings'].append(
                f'{path.name}: {extension} extraction needs an optional local package')
    return result


def _document_metadata(path, label, extension, size, digest, extracted, occurred, precision):
    return {
        'path': str(path), 'label': label, 'filename': path.name,
        'extension': extension, 'size': size, 'sha256': digest,
        'extractor': extracted['extractor'], 'pages': extracted['pages'],
        'extraction_method': 'ocr' if extracted['extractor'] == 'ocr' else 'text',
        'truncated': extracted['truncated'],
        'occurred_at': occurred, 'occurred_precision': precision,
        'limitations': [
            'Original document bytes are referenced by hash and path, not copied.',
            'Only extracted text is searchable; layout and formatting are not preserved.',
            ('Text was produced by local OCR, so it contains recognition errors.'
             if extracted['extractor'] == 'ocr'
             else 'Scanned pages without a text layer need OCR enabled in preferences.'),
        ],
    }


def import_files(paths, root, progress=None, cancel_event=None, ocr=None, tools=None,
                 preserve=None):
    from .catalog import Catalog
    from .dispatch import Archive
    if ocr is None:
        try:
            from .preferences import load as _load_prefs
            ocr = ocr_enabled(_load_prefs(root))
        except (OSError, ValueError):
            ocr = False
    if ocr and tools is None:
        tools = ocr_available()
    if preserve is None:
        try:
            from .preferences import load as _load_mode
            preserve = _load_mode(root).get('storage_mode') == 'Preserve'
        except (OSError, ValueError):
            preserve = False
    store = None
    preserve_error = None
    if preserve:
        try:
            from .encryption import objects_codec
            from .objects import ObjectStore
            store = ObjectStore(root, codec=objects_codec(root))
        except Exception as exc:  # locked or unavailable: report, never guess
            preserve_error = f'{type(exc).__name__}: {exc}'
            preserve = False
    files, warnings = _expand(paths)
    catalog = Catalog(root)
    archive = None
    counts = {
        'files_discovered': len(files), 'files_imported': 0, 'files_skipped': 0,
        'files_unsupported': 0, 'records_imported': 0, 'records_duplicate': 0,
        'extraction_failures': 0, 'characters_indexed': 0, 'pages_indexed': 0,
        'objects_preserved': 0, 'objects_duplicate': 0,
        'preserve_failures': 0, 'preserve': preserve,
        'cancelled': False, 'warnings': warnings, 'errors': [],
    }
    if preserve_error:
        counts['warnings'].append('preservation is off: ' + preserve_error)
    status = 'ok'
    total = len(files)
    try:
        archive = Archive(root)
        run = archive.begin_import_run('document', ', '.join(str(p) for p in paths)[:200])
        try:
            for done, (path, label) in enumerate(files, 1):
                if cancel_event is not None and cancel_event.is_set():
                    counts['cancelled'] = True
                    status = 'cancelled'
                    break
                extension = path.suffix.lower()
                if extension not in SUPPORTED:
                    counts['files_unsupported'] += 1
                    counts['warnings'].append(f'{path}: unsupported document type')
                    # Preserve mode keeps the original even when its text cannot
                    # be extracted. Archiving a file and indexing it are separate
                    # promises, and a scan nobody can read yet is still evidence.
                    if store is not None:
                        try:
                            preserved = store.put_path(
                                path, name=path.name, kind='document',
                                origin='documents', metadata={'extension': extension},
                                cancel_event=cancel_event)
                            if preserved['deduplicated']:
                                counts['objects_duplicate'] += 1
                            else:
                                counts['objects_preserved'] += 1
                        except Exception as exc:
                            counts['preserve_failures'] += 1
                            counts['warnings'].append(
                                f'{path}: not preserved ({type(exc).__name__}: {exc})')
                    if progress is not None:
                        progress(done, total, str(path), 'unsupported')
                    continue
                try:
                    raw = path.read_bytes()
                    size = len(raw)
                    if size > MAX_FILE_BYTES:
                        raise DocumentError(
                            f'file is larger than the {MAX_FILE_BYTES // (1024 * 1024)} MiB limit')
                    digest = hashlib.sha256(raw).hexdigest()
                    if catalog.has_file(digest):
                        counts['files_skipped'] += 1
                        if progress is not None:
                            progress(done, total, str(path), 'skipped')
                        continue
                    extracted = extract_bytes(extension, raw, ocr=ocr, tools=tools)
                    occurred, precision = _iso_from_mtime(path)
                    metadata = _document_metadata(path, label, extension, size, digest,
                                                  extracted, occurred, precision)
                    if store is not None:
                        try:
                            preserved = store.put_path(
                                path, name=path.name, kind='document',
                                origin='documents', source_type='document',
                                record_id=digest,
                                metadata={'label': label, 'extension': extension},
                                cancel_event=cancel_event)
                            metadata['object_id'] = preserved['object_id']
                            if preserved['deduplicated']:
                                counts['objects_duplicate'] += 1
                            else:
                                counts['objects_preserved'] += 1
                        except Exception as exc:
                            counts['preserve_failures'] = (
                                counts.get('preserve_failures', 0) + 1)
                            counts['warnings'].append(
                                f'{path}: not preserved ({type(exc).__name__}: {exc})')
                    attachments = extracted['pages'][:MAX_PAGES]
                    with catalog.db:
                        catalog.add_file(digest, 'document', label, str(path), size, _utcnow())
                        revision_key = f'document|{label}'
                        revision_index = catalog.db.execute(
                            'SELECT count(*) FROM records WHERE revision_key=?',
                            (revision_key,)).fetchone()[0] + 1
                        inserted = catalog.add_record(
                            digest, 'document', label, 'document', None,
                            occurred, precision, extracted['text'],
                            json.dumps(metadata, ensure_ascii=False), digest, _utcnow(),
                            revision_key=revision_key, revision_index=revision_index,
                            attachments_json=json.dumps(attachments, ensure_ascii=False))
                    if inserted:
                        counts['records_imported'] += 1
                        counts['characters_indexed'] += len(extracted['text'])
                        counts['pages_indexed'] += len(attachments)
                    else:
                        counts['records_duplicate'] += 1
                    counts['files_imported'] += 1
                    if progress is not None:
                        progress(done, total, str(path), 'imported')
                except (DocumentError, OSError, ValueError) as exc:
                    counts['extraction_failures'] += 1
                    counts['errors'].append({'path': str(path),
                                             'error': type(exc).__name__ + ': ' + str(exc)})
                    if progress is not None:
                        progress(done, total, str(path), 'error')
        except Exception as exc:
            status = 'error'
            counts['errors'].append(
                {'path': '', 'error': type(exc).__name__ + ': ' + str(exc)})
            raise
        finally:
            archive.finish_import_run(
                run, status, len(files), counts['files_imported'],
                counts['records_imported'], counts['files_skipped'],
                counts['extraction_failures'])
        counts['run_id'] = run
        return counts
    finally:
        catalog.close()
        if store is not None:
            store.close()
        if archive is not None:
            archive.db.close()
