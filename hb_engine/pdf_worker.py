# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Internal process for bounded PDF text extraction; not a security sandbox."""
import io
import itertools
import json
import os
import sys

MAX_INPUT = 50 * 1024 * 1024
MAX_TEXT = 5_000_000
MAX_PAGES = 1_000


def _limit_resources():
    # POSIX CPU hard limit. Linux additionally supports an address-space cap.
    # Darwin rejects RLIMIT_AS; sample its reported resident peak instead.
    # This is a best-effort guard, not a platform sandbox or hard RSS cap.
    if os.name != 'posix':
        return
    import resource
    def limit(kind, cap):
        soft, hard = resource.getrlimit(kind)
        new_soft = cap if soft == resource.RLIM_INFINITY else min(soft, cap)
        new_hard = cap if hard == resource.RLIM_INFINITY else min(hard, cap)
        resource.setrlimit(kind, (min(new_soft, new_hard), new_hard))
    limit(resource.RLIMIT_CPU, 25)
    memory_cap = 1536 * 1024 * 1024
    if sys.platform.startswith('linux'):
        limit(resource.RLIMIT_AS, memory_cap)
    elif sys.platform == 'darwin':
        import threading
        import time
        def watch_memory():
            while True:
                if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > memory_cap:
                    os._exit(86)
                time.sleep(0.05)
        threading.Thread(target=watch_memory, daemon=True).start()


def extract(raw):
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(raw))
    # Keep one sentinel character so the public API still identifies truncation.
    remaining = MAX_TEXT + 1
    parts, pages = [], []
    for number, page in enumerate(itertools.islice(reader.pages, MAX_PAGES), 1):
        if remaining <= 0:
            break
        if parts:
            separator = '\n\n'[:remaining]
            parts.append(separator)
            remaining -= len(separator)
        if remaining <= 0:
            break
        text = (page.extract_text() or '')[:remaining]
        remaining -= len(text)
        if text.strip():
            pages.append({'kind': 'page', 'page': number, 'characters': len(text)})
        parts.append(text)
    return {'text': ''.join(parts), 'pages': pages,
            'page_count': min(len(reader.pages), MAX_PAGES)}


def main():
    try:
        _limit_resources()
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError('input limit')
        result = extract(raw)
    except Exception as exc:
        result = {'error': type(exc).__name__}
    # JSON only; no arbitrary parser diagnostics cross the protocol.
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=True).encode('ascii'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
