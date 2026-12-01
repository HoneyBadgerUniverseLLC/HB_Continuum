# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Bounded, offline MIME extraction for indexing.

HTML is reduced to text and never rendered, remote references are never
fetched, and attachment text is only decoded, never written or executed.
Every part is capped, so a hostile message cannot exhaust memory.
"""
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path

TEXT_LIMIT = 2_000_000
ATTACHMENT_LIMIT = 2_000_000
PART_LIMIT = 1000
EXTRACTION_VERSION = 3
TEXT_EXT = {'.txt', '.csv', '.tsv', '.md', '.json', '.xml', '.log', '.ics', '.vcf'}
BINARY_EXT = {'.pdf', '.docx'}
BINARY_MIME = {'application/pdf',
              'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
BLOCK_TAGS = ('p', 'br', 'div', 'li', 'tr', 'td', 'h1', 'h2', 'h3', 'blockquote')
HIDDEN_TAGS = ('script', 'style', 'head', 'template')

class HTMLText(HTMLParser):
    """Collect visible text; markup inside hidden or executable tags is dropped."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.chunks = []
    def handle_starttag(self, tag, attrs):
        if tag in HIDDEN_TAGS:
            self.hidden += 1
        elif not self.hidden and tag in BLOCK_TAGS:
            self.chunks.append('\n')
    def handle_endtag(self, tag):
        if tag in HIDDEN_TAGS:
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ('p', 'div', 'li', 'tr'):
            self.chunks.append('\n')
    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(data)

def html_text(value):
    parser = HTMLText()
    parser.feed(value[:TEXT_LIMIT])
    parser.close()
    return ''.join(parser.chunks)[:TEXT_LIMIT]

def part_text(part, limit=TEXT_LIMIT):
    try:
        payload = part.get_payload(decode=True)
    except (ValueError, TypeError, UnicodeError):
        return ''
    if not isinstance(payload, bytes):
        return ''
    charset = part.get_content_charset() or 'utf-8'
    try:
        return payload[:limit].decode(charset, 'replace')[:limit]
    except (LookupError, UnicodeError):
        return payload[:limit].decode('utf-8', 'replace')

def body_parts(part):
    """Prefer one alternative, retain inline mixed parts, skip attachments."""
    if part.get_filename() or part.get_content_disposition() == 'attachment':
        return
    kind = part.get_content_type()
    if kind == 'multipart/alternative':
        preferred = part.get_body(preferencelist=('plain', 'html'))
        if preferred is not None:
            value = part_text(preferred)
            if preferred.get_content_type() == 'text/html':
                value = html_text(value)
            if not value.strip():
                alternative = part.get_body(preferencelist=('html',))
                if alternative is not None:
                    value = html_text(part_text(alternative))
            if value.strip():
                yield value
    elif kind == 'multipart/related':
        preferred = part.get_body(preferencelist=('plain', 'html'))
        if preferred is not None:
            yield from body_parts(preferred)
    elif kind.startswith('multipart/'):
        for child in part.iter_parts():
            yield from body_parts(child)
    elif kind in ('text/plain', 'text/html'):
        value = part_text(part)
        yield html_text(value) if kind == 'text/html' else value

def extract(raw):
    """Return ``(message, body_text, attachments)`` for raw RFC 822 bytes.

    Each attachment is ``(part_index, filename, mime_type, text)``; binary
    payloads keep an empty text but still appear in the index.
    """
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    chunks = []
    remaining_body = TEXT_LIMIT
    for i, value in enumerate(body_parts(msg)):
        if i >= PART_LIMIT or remaining_body <= 0:
            break
        value = value[:remaining_body]
        chunks.append(value)
        remaining_body -= len(value) + 1
    body = '\n'.join(chunks)[:TEXT_LIMIT]
    attachments = []
    remaining = ATTACHMENT_LIMIT
    for i, part in enumerate(msg.walk()):
        if i >= PART_LIMIT:
            break
        filename = part.get_filename()
        if not filename and part.get_content_disposition() != 'attachment':
            continue
        filename = str(filename or '(unnamed)')[:1024]
        kind = part.get_content_type()
        content = ''
        if remaining and not part.is_multipart():
            if kind == 'text/html':
                content = html_text(part_text(part, remaining))[:remaining]
            elif kind.startswith('text/') or Path(filename).suffix.lower() in TEXT_EXT:
                content = part_text(part, remaining)
            elif Path(filename).suffix.lower() in BINARY_EXT or kind in BINARY_MIME:
                from .documents import extract_attachment_text
                payload = part.get_payload(decode=True)
                if isinstance(payload, bytes):
                    content = extract_attachment_text(filename, payload, kind)[:remaining]
        remaining -= len(content)
        attachments.append((i, filename, kind, content))
    return msg, body, attachments

def index_text(body, attachments):
    """Searchable text: the body plus attachment names, types and text."""
    listing = '\n'.join(name + '\n' + kind + '\n' + content for _, name, kind, content in attachments)
    return (body + '\n' + listing)[:TEXT_LIMIT + ATTACHMENT_LIMIT + 1_100_000]
