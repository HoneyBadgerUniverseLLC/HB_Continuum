# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe
"""Local read-only email archive. No network access except explicit sync."""
import shutil, argparse, hashlib, imaplib, re, sqlite3, ssl, json, os, tempfile, time
from pathlib import Path
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser

__version__ = '0.3.0'

SYNC_MAX_ATTEMPTS = 3
SYNC_LOG_LIMIT = 1000
BACKFILL_CHUNK = 500

MESSAGE_HEADERS = ('Subject','From','Date','Message-ID','In-Reply-To','To','Cc','Bcc')

_HTML_BLOCK_TAGS = frozenset({'br','p','div','tr','li','hr','h1','h2','h3','h4','h5','h6','blockquote','pre'})
_HTML_SKIP_TAGS = frozenset({'script','style','head','title'})

def _like(text):
    """SQL LIKE pattern for a case-insensitive substring, with wildcards escaped."""
    escaped=text.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')
    return f'%{escaped}%'

_LIST_PATTERN = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?P<delimiter>NIL|"(?:[^"\\]|\\.)*")\s+(?P<name>.+?)\s*$')

def _unquote(value):
    """Decode an IMAP quoted string or unquoted token into text."""
    if len(value)>=2 and value.startswith(b'"') and value.endswith(b'"'):
        value=re.sub(rb'\\(.)', rb'\1', value[1:-1])
    return value.decode('utf-8', errors='replace')

def parse_folder_list(entry):
    """Interpret one IMAP LIST response line as {'name','delimiter','flags'}."""
    if not isinstance(entry,(bytes,bytearray)): return None
    match=_LIST_PATTERN.match(bytes(entry).strip())
    if not match: return None
    delimiter='' if match.group('delimiter')==b'NIL' else _unquote(match.group('delimiter'))
    flags=[flag.decode('ascii',errors='replace') for flag in match.group('flags').split()]
    return {'name':_unquote(match.group('name')),'delimiter':delimiter,'flags':flags}

def _mbox_quote(raw):
    """Quote lines a reader could mistake for an mbox 'From ' separator."""
    out=[]
    for line in raw.splitlines(keepends=True):
        if line.lstrip(b'>').startswith(b'From '): line=b'>'+line
        out.append(line)
    return b''.join(out)

def _mbox_envelope_date(date_header):
    """Envelope timestamp in mbox form, with a fixed fallback for unparseable dates."""
    from email.utils import parsedate_to_datetime
    try:
        moment=parsedate_to_datetime(str(date_header))
    except (TypeError,ValueError,OverflowError):
        moment=None
    return time.asctime(moment.utctimetuple() if moment is not None else time.gmtime(0))

def _sent_ts(date_header):
    """UTC epoch seconds for a Date header, or None when it cannot be parsed."""
    from datetime import timezone
    from email.utils import parsedate_to_datetime
    try:
        moment=parsedate_to_datetime(str(date_header))
    except (TypeError,ValueError,OverflowError):
        return None
    if moment is None: return None
    if moment.tzinfo is None: moment=moment.replace(tzinfo=timezone.utc)
    try:
        return int(moment.timestamp())
    except (OverflowError,OSError,ValueError):
        return None

def read_mbox(handle):
    """Yield raw message bytes from an mbox stream.

    Separator lines starting with 'From ' are consumed and the single quoting
    '>' that mbox adds to lines matching '>*From ' is removed; everything else,
    including line endings and headers, is preserved byte for byte. Content
    before the first separator is ignored, as mbox defines no message there.
    """
    buffer=None
    for line in handle:
        if line.startswith(b'From '):
            if buffer: yield bytes(buffer)
            buffer=bytearray()
            continue
        if buffer is None: continue
        if line.startswith(b'>') and line.lstrip(b'>').startswith(b'From '):
            line=line[1:]
        buffer+=line
    if buffer: yield bytes(buffer)

def _timestamp(value, end_of_day=False):
    """Epoch seconds for an ISO date, ISO datetime or epoch number."""
    from datetime import datetime, timezone
    if isinstance(value,(int,float)): return int(value)
    text=str(value).strip(); date_only=len(text)==10
    try:
        moment=datetime.fromisoformat(text+('T00:00:00' if date_only else ''))
    except ValueError:
        raise ValueError(f'Invalid date: {value}') from None
    if moment.tzinfo is None: moment=moment.replace(tzinfo=timezone.utc)
    seconds=int(moment.timestamp())
    return seconds+86399 if date_only and end_of_day else seconds

class _HTMLText(HTMLParser):
    """Collect visible text from HTML markup, dropping scripts, styles and tags."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0; self._chunks = []
    def handle_starttag(self, tag, attrs):
        if tag in _HTML_SKIP_TAGS: self._skip += 1
        elif tag in _HTML_BLOCK_TAGS: self._chunks.append('\n')
    def handle_startendtag(self, tag, attrs):
        if tag in _HTML_BLOCK_TAGS: self._chunks.append('\n')
    def handle_endtag(self, tag):
        if tag in _HTML_SKIP_TAGS: self._skip = max(0, self._skip - 1)
        elif tag in _HTML_BLOCK_TAGS: self._chunks.append('\n')
    def handle_data(self, data):
        if not self._skip: self._chunks.append(data)
    def text(self):
        return ''.join(self._chunks)

def html_to_text(markup):
    """Best-effort plain text from HTML; falls back to the raw markup if unparseable."""
    if not markup: return ''
    parser = _HTMLText()
    try:
        parser.feed(markup); parser.close()
    except Exception:
        return markup
    lines = (' '.join(line.split()) for line in parser.text().splitlines())
    return '\n'.join(line for line in lines if line)

class SyncInterrupted(RuntimeError):
    """The connection failed mid-run; the message is not at fault, so retry later."""

class Archive:
    def __init__(self, root):
        self.root = Path(root).expanduser(); self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.raw = self.root / 'raw'; self.raw.mkdir(mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(self.root / 'archive.sqlite3', timeout=30)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.executescript('''CREATE TABLE IF NOT EXISTS messages(hash TEXT PRIMARY KEY, subject TEXT, sender TEXT, date TEXT, message_id TEXT, reply_to TEXT, body TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(hash UNINDEXED, subject, sender, body);
        CREATE INDEX IF NOT EXISTS messages_message_id ON messages(message_id);
        CREATE INDEX IF NOT EXISTS messages_reply_to ON messages(reply_to);
        CREATE TABLE IF NOT EXISTS origins(account TEXT, folder TEXT, validity TEXT, uid TEXT, hash TEXT NOT NULL REFERENCES messages(hash), first_seen TEXT, PRIMARY KEY(account,folder,validity,uid));
        CREATE TABLE IF NOT EXISTS sync_failures(account TEXT NOT NULL, folder TEXT NOT NULL, validity TEXT NOT NULL, uid TEXT NOT NULL, error TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1, last_seen TEXT NOT NULL, PRIMARY KEY(account,folder,validity,uid));
        CREATE TABLE IF NOT EXISTS attachments(message TEXT NOT NULL REFERENCES messages(hash), filename TEXT NOT NULL, content_type TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY(message,filename,sha256));
        CREATE INDEX IF NOT EXISTS attachments_sha256 ON attachments(sha256);
        CREATE TABLE IF NOT EXISTS sync_state(account TEXT NOT NULL, folder TEXT NOT NULL, validity TEXT NOT NULL, last_uid INTEGER NOT NULL DEFAULT 0, updated TEXT NOT NULL, PRIMARY KEY(account,folder,validity));
        CREATE TABLE IF NOT EXISTS sync_log(id INTEGER PRIMARY KEY, account TEXT NOT NULL, folder TEXT NOT NULL, started TEXT NOT NULL, finished TEXT NOT NULL, archived INTEGER NOT NULL, error TEXT);''')
        added={column for column in ('sent_ts','recipient','cc','bcc')
               if column not in {row[1] for row in self.db.execute('PRAGMA table_info(messages)')}}
        with self.db:
            for column in sorted(added):
                self.db.execute(f"ALTER TABLE messages ADD COLUMN {column} {'INTEGER' if column=='sent_ts' else 'TEXT'}")
            if 'first_seen' not in {row[1] for row in self.db.execute('PRAGMA table_info(origins)')}:
                self.db.execute('ALTER TABLE origins ADD COLUMN first_seen TEXT')
        self.db.execute('CREATE INDEX IF NOT EXISTS messages_sent_ts ON messages(sent_ts)')
        self.db.execute('CREATE INDEX IF NOT EXISTS messages_sender ON messages(sender)')
        self.db.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)')
        index_columns={row[1] for row in self.db.execute('PRAGMA table_info(search)')}
        if not {'recipient','cc','bcc'} <= index_columns: self._rebuild_search_index()
        elif added: self._backfill_headers()
    def _rebuild_search_index(self):
        """Recreate the search index with recipient columns, keeping indexed text."""
        with self.db:
            self.db.execute('DROP TABLE IF EXISTS search_rebuild')
            self.db.execute('CREATE VIRTUAL TABLE search_rebuild USING fts5(hash UNINDEXED, subject, sender, recipient, cc, bcc, body)')
            self.db.execute('INSERT INTO search_rebuild(hash,subject,sender,recipient,cc,bcc,body)'
                            " SELECT hash,subject,sender,'','','',body FROM search")
            self.db.execute('DROP TABLE search')
            self.db.execute('ALTER TABLE search_rebuild RENAME TO search')
        self._backfill_headers()
    def _backfill_headers(self):
        """Populate recipient, cc and bcc from preserved raw mail, in resumable chunks.

        The one-time upgrade pass commits every BACKFILL_CHUNK messages and records
        its position, so an interrupted upgrade continues rather than restarting,
        and search stays complete without asking the user to run reindex.
        """
        while True:
            row=self.db.execute("SELECT value FROM meta WHERE key='headers_backfill'").fetchone()
            if row and row[0]=='done': return
            cursor=int(row[0]) if row else 0
            batch=self.db.execute('SELECT rowid,hash FROM messages WHERE rowid>? ORDER BY rowid LIMIT ?',
                                  (cursor,BACKFILL_CHUNK)).fetchall()
            if not batch:
                with self.db: self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('headers_backfill','done')")
                return
            for rowid,digest in batch:
                self._refresh_headers(digest)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('headers_backfill',?)",(str(batch[-1][0]),))
    def _refresh_headers(self, digest):
        """Re-read one stored message and refresh its recipient headers and index row."""
        path=self.raw/(digest+'.eml')
        if not path.is_file(): return
        raw=path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=digest: return
        fields=self._fields(BytesParser(policy=policy.default).parsebytes(raw))
        with self.db:
            self.db.execute('UPDATE messages SET recipient=?,cc=?,bcc=? WHERE hash=?',(fields[5],fields[6],fields[7],digest))
            self.db.execute('UPDATE search SET recipient=?,cc=?,bcc=? WHERE hash=?',(fields[5],fields[6],fields[7],digest))
    @staticmethod
    def _fields(msg):
        """Header values in storage order; absent headers become empty strings."""
        return [str(msg.get(name,'')) for name in MESSAGE_HEADERS]
    @staticmethod
    def _part_text(part):
        """Extract decoded text from a MIME part; never raises on hostile charsets."""
        payload = part.get_payload(decode=True)
        if payload is None:
            raw = part.get_payload()
            return raw if isinstance(raw, str) else ''
        if not isinstance(payload, bytes):
            return str(payload)
        charset = part.get_content_charset() or 'utf-8'
        try:
            return payload.decode(charset, errors='replace')
        except LookupError:
            return payload.decode('utf-8', errors='replace')
    @staticmethod
    def _is_body_part(part):
        """True for leaf text parts, attached or not, that can carry readable text."""
        return not part.is_multipart() and part.get_content_type() in ('text/plain','text/html')
    def _body_of(self, msg):
        """Searchable body: prefer ordinary text/plain, then HTML, then attached text.

        Attached text only contributes when the message has no ordinary body, so
        forwarded files never pollute subject-level search results.
        """
        plain, html, filed = [], [], []
        for part in msg.walk():
            if not self._is_body_part(part): continue
            text=self._part_text(part)
            if not text.strip(): continue
            if part.get_filename() is not None or part.get_content_disposition()=='attachment':
                filed.append(text)
            elif part.get_content_type()=='text/plain': plain.append(text)
            else: html.append(text)
        return '\n'.join(plain) or html_to_text('\n'.join(html)) or '\n'.join(filed)
    @staticmethod
    def _attachment_parts(msg):
        """Yield (filename, content_type, payload) for parts the sender marked as files."""
        for part in msg.walk():
            if part.is_multipart(): continue
            filename=part.get_filename()
            if filename is None and part.get_content_disposition()!='attachment': continue
            payload=part.get_payload(decode=True)
            if not isinstance(payload,bytes): continue
            yield (str(filename or 'attachment'), part.get_content_type(), payload)
    def _store_attachment(self, payload):
        """Store bytes content-addressed and return their SHA-256.

        Identical attachments across messages and accounts occupy one file, and an
        existing blob is never overwritten; a corrupted blob is reported instead.
        """
        digest=hashlib.sha256(payload).hexdigest()
        target=self.root/'attachments'/digest[:2]/digest
        if target.is_file():
            if hashlib.sha256(target.read_bytes()).hexdigest()!=digest: raise ValueError('Attachment integrity mismatch')
            return digest
        target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent,delete=False) as f:
            f.write(payload); f.flush(); os.fsync(f.fileno()); tmp=f.name
        os.replace(tmp,target)
        return digest
    def ingest(self, raw, origin=None):
        if len(raw) > 64 * 1024 * 1024: raise ValueError('Message exceeds 64 MiB limit')
        digest = hashlib.sha256(raw).hexdigest(); target = self.raw / (digest+'.eml')
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=self.raw, delete=False) as f:
                f.write(raw); f.flush(); os.fsync(f.fileno()); tmp=f.name
            os.replace(tmp,target)
        if hashlib.sha256(target.read_bytes()).hexdigest()!=digest: raise ValueError('Raw integrity mismatch')
        msg=BytesParser(policy=policy.default).parsebytes(raw)
        body=self._body_of(msg)
        attachments=[(name,ctype,len(payload),self._store_attachment(payload))
                     for name,ctype,payload in self._attachment_parts(msg)]
        fields=self._fields(msg)
        with self.db:
            cur=self.db.execute('INSERT OR IGNORE INTO messages(hash,subject,sender,date,message_id,reply_to,body,sent_ts,recipient,cc,bcc) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                (digest,fields[0],fields[1],fields[2],fields[3],fields[4],body,_sent_ts(fields[2]),fields[5],fields[6],fields[7]))
            if cur.rowcount: self.db.execute('INSERT INTO search(hash,subject,sender,recipient,cc,bcc,body) VALUES(?,?,?,?,?,?,?)',
                                             (digest,fields[0],fields[1],fields[5],fields[6],fields[7],body))
            for filename,content_type,size,sha256 in attachments:
                self.db.execute('INSERT OR IGNORE INTO attachments VALUES(?,?,?,?,?)',(digest,filename,content_type,size,sha256))
            if origin:
                self.db.execute('INSERT OR IGNORE INTO origins(account,folder,validity,uid,hash,first_seen)'
                                " VALUES(?,?,?,?,?,datetime('now'))",(*origin,digest))
                if self.db.execute('SELECT hash FROM origins WHERE account=? AND folder=? AND validity=? AND uid=?',origin).fetchone()[0]!=digest: raise ValueError('Origin conflict')
        return digest
    def import_mbox(self, path):
        """Ingest every message of an mbox file, returning (imported, skipped).

        Messages are streamed one at a time so a large mailbox file is never held
        in memory. A message that cannot be archived is counted and skipped rather
        than aborting the whole migration.
        """
        imported=skipped=0
        with open(path,'rb') as handle:
            for raw in read_mbox(handle):
                try:
                    self.ingest(raw); imported+=1
                except ValueError:
                    skipped+=1
        return imported,skipped
    def import_directory(self, path):
        """Ingest every regular file below a directory, returning (imported, skipped).

        Suits Maildir trees and exported mail folders. Hidden files and hidden
        directories are ignored, and one unreadable message does not stop the walk.
        """
        root=Path(path); imported=skipped=0
        for entry in sorted(root.rglob('*')):
            if not entry.is_file(): continue
            if any(part.startswith('.') for part in entry.relative_to(root).parts): continue
            try:
                self.ingest(entry.read_bytes()); imported+=1
            except ValueError:
                skipped+=1
        return imported,skipped
    def find(self, query, limit=100, sender=None, after=None, before=None, recipient=None, attachment=None):
        """Full-text search with optional sender, recipient, date and attachment filters.

        An empty query lists messages that match the filters, newest first. Sender
        and recipient matches are case-insensitive substrings of the stored headers,
        where recipient covers To, Cc and Bcc. Dates accept ISO dates, ISO datetimes
        or epoch seconds; a date-only bound covers the whole day. Messages with
        unparseable dates are excluded by date filters. Attachment matches a
        substring of an attachment filename or content type.
        """
        limit=max(1,min(int(limit),5000))
        filters=''; params=[]
        if sender:
            filters+=" AND m.sender LIKE ? ESCAPE '\\'"; params.append(_like(sender))
        if recipient:
            filters+=" AND (m.recipient LIKE ? ESCAPE '\\' OR m.cc LIKE ? ESCAPE '\\' OR m.bcc LIKE ? ESCAPE '\\')"
            params.extend([_like(recipient)]*3)
        if attachment:
            filters+=(" AND EXISTS (SELECT 1 FROM attachments a WHERE a.message=m.hash"
                      " AND (a.filename LIKE ? ESCAPE '\\' OR a.content_type LIKE ? ESCAPE '\\'))")
            params.extend([_like(attachment)]*2)
        if after is not None:
            filters+=' AND m.sent_ts IS NOT NULL AND m.sent_ts>=?'; params.append(_timestamp(after))
        if before is not None:
            filters+=' AND m.sent_ts IS NOT NULL AND m.sent_ts<=?'; params.append(_timestamp(before,end_of_day=True))
        base='SELECT m.hash,m.subject,m.sender FROM messages m WHERE 1=1'+filters
        if not query:
            return self.db.execute(base+' ORDER BY m.rowid DESC LIMIT ?',(*params,limit)).fetchall()
        sql=base+' AND m.hash IN (SELECT hash FROM search WHERE search MATCH ?) ORDER BY m.rowid DESC LIMIT ?'
        for term in (query,'"'+query.replace('"','""')+'"'):
            try:
                return self.db.execute(sql,(*params,term,limit)).fetchall()
            except sqlite3.OperationalError:
                continue
        return []
    def reindex(self):
        """Rebuild metadata, search and attachments, and adopt orphaned raw files.

        Safe and idempotent: raw mail is only read, never rewritten, and an
        interrupted run can simply be restarted. Repairs archives written by older
        versions (for example HTML-only mail that previously stored an empty body)
        and recovers messages left behind as unindexed files by an interrupted
        import. Returns the number of messages rebuilt or recovered.
        """
        rebuilt=0
        for (digest,) in self.db.execute('SELECT hash FROM messages').fetchall():
            path=self.raw/(digest+'.eml')
            if not path.is_file(): continue
            raw=path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=digest: raise ValueError('Integrity mismatch')
            msg=BytesParser(policy=policy.default).parsebytes(raw)
            body=self._body_of(msg)
            attachments=[(name,ctype,len(payload),self._store_attachment(payload))
                         for name,ctype,payload in self._attachment_parts(msg)]
            fields=self._fields(msg)
            with self.db:
                self.db.execute('UPDATE messages SET subject=?,sender=?,date=?,message_id=?,reply_to=?,body=?,sent_ts=?,recipient=?,cc=?,bcc=? WHERE hash=?',
                                (fields[0],fields[1],fields[2],fields[3],fields[4],body,_sent_ts(fields[2]),fields[5],fields[6],fields[7],digest))
                self.db.execute('DELETE FROM search WHERE hash=?',(digest,))
                self.db.execute('INSERT INTO search(hash,subject,sender,recipient,cc,bcc,body) VALUES(?,?,?,?,?,?,?)',
                                (digest,fields[0],fields[1],fields[5],fields[6],fields[7],body))
                self.db.execute('DELETE FROM attachments WHERE message=?',(digest,))
                for filename,content_type,size,sha256 in attachments:
                    self.db.execute('INSERT OR IGNORE INTO attachments VALUES(?,?,?,?,?)',(digest,filename,content_type,size,sha256))
            rebuilt+=1
        for path in sorted(self.raw.glob('*.eml')):
            digest=path.stem
            if len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest): continue
            if self.db.execute('SELECT 1 FROM messages WHERE hash=?',(digest,)).fetchone(): continue
            raw=path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=digest: continue
            self.ingest(raw); rebuilt+=1
        with self.db: self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('headers_backfill','done')")
        return rebuilt
    def attachments(self, digest):
        """Attachment metadata for one message, ordered by filename."""
        return self.db.execute('SELECT filename,content_type,size,sha256 FROM attachments WHERE message=? ORDER BY filename',(digest,)).fetchall()
    def attachment_bytes(self, sha256):
        """Return stored attachment bytes after verifying the digest."""
        if not isinstance(sha256,str) or len(sha256)!=64 or any(c not in '0123456789abcdef' for c in sha256):
            raise ValueError('Invalid attachment hash')
        path=self.root/'attachments'/sha256[:2]/sha256
        if not path.is_file(): raise ValueError('Unknown attachment')
        data=path.read_bytes()
        if hashlib.sha256(data).hexdigest()!=sha256: raise ValueError('Attachment integrity mismatch')
        return data
    def verify(self):
        return [h for (h,) in self.db.execute('SELECT hash FROM messages') if not (p:=self.raw/(h+'.eml')).is_file() or hashlib.sha256(p.read_bytes()).hexdigest()!=h]
    def verify_attachments(self):
        """Attachment blobs that are missing or no longer match their stored digest."""
        return [sha for (sha,) in self.db.execute('SELECT DISTINCT sha256 FROM attachments')
                if not (p:=self.root/'attachments'/sha[:2]/sha).is_file()
                or hashlib.sha256(p.read_bytes()).hexdigest()!=sha]
    def check(self, full=False):
        """Run SQLite integrity and foreign-key checks, returning any problems.

        quick_check is the default because it is fast on large archives; full=True
        runs the exhaustive integrity_check instead. A healthy archive returns [].
        """
        pragma='integrity_check' if full else 'quick_check'
        problems=[str(row[0]) for row in self.db.execute(f'PRAGMA {pragma}') if row[0]!='ok']
        problems.extend(f'foreign key violation: {row}' for row in self.db.execute('PRAGMA foreign_key_check'))
        return problems
    def _require_message(self, digest):
        """Validate a message hash and confirm the message is known to the archive."""
        if not isinstance(digest,str) or len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Invalid message hash')
        if not self.db.execute('SELECT 1 FROM messages WHERE hash=?',(digest,)).fetchone():
            raise ValueError('Unknown message')
    def export(self, hashes, destination):
        dest=Path(destination)
        hashes=list(dict.fromkeys(hashes))
        if not hashes: raise ValueError('Select at least one message')
        for h in hashes: self._require_message(h)
        dest.mkdir(mode=0o700,parents=True,exist_ok=False)
        try:
            manifest=[]
            for h in hashes:
                raw=(self.raw/(h+'.eml')).read_bytes()
                if hashlib.sha256(raw).hexdigest()!=h: raise ValueError('Integrity mismatch')
                with os.fdopen(os.open(dest/(h+'.eml'),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as output:
                    output.write(raw)
                origins=self.db.execute('SELECT account,folder,validity,uid FROM origins WHERE hash=? ORDER BY account,folder,validity,uid',(h,)).fetchall()
                acquired=self.db.execute('SELECT min(first_seen) FROM origins WHERE hash=?',(h,)).fetchone()[0]
                manifest.append({'sha256':h,'file':h+'.eml','origins':origins,'acquired':acquired})
            with os.fdopen(os.open(dest/'manifest.json',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w',encoding='utf-8') as output:
                json.dump(manifest,output,indent=2)
        except Exception:
            shutil.rmtree(dest)
            raise
    def export_mbox(self, hashes, destination):
        """Write raw messages into an mbox file for use in another mail client.

        Each message keeps its original bytes except that lines which a reader could
        mistake for a separator gain one '>' (mboxrd), which import_mbox removes
        again. A final newline is added only when a message lacks one.
        """
        hashes=list(dict.fromkeys(hashes))
        if not hashes: raise ValueError('Select at least one message')
        for h in hashes: self._require_message(h)
        dest=Path(destination)
        with os.fdopen(os.open(dest,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as output:
            for h in hashes:
                raw=(self.raw/(h+'.eml')).read_bytes()
                if hashlib.sha256(raw).hexdigest()!=h: raise ValueError('Integrity mismatch')
                data=self.details(h)
                envelope=f"From {data['sender'] or 'unknown@invalid'} {_mbox_envelope_date(data['date'])}\n"
                output.write(envelope.encode('utf-8',errors='replace'))
                output.write(_mbox_quote(raw))
                if not raw.endswith(b'\n'): output.write(b'\n')
        return dest
    def details(self, digest):
        row=self.db.execute('SELECT subject,sender,date,message_id,reply_to,body,recipient,cc,bcc FROM messages WHERE hash=?',(digest,)).fetchone()
        if row is None: raise ValueError('Unknown message')
        return dict(zip(('subject','sender','date','message_id','reply_to','body','recipient','cc','bcc'),row))
    def recent(self, limit=100):
        return self.db.execute('SELECT hash,subject,sender FROM messages ORDER BY rowid DESC LIMIT ?', (max(1,min(int(limit),5000)),)).fetchall()
    def timeline(self, sender=None, limit=100):
        """Chronological view of declared message dates; unparseable dates sort last.

        Ordering is done by SQLite against the sent_ts index in two bounded queries,
        so a large archive is never loaded and sorted in memory.
        """
        limit=max(1,min(int(limit),5000))
        where=' WHERE sent_ts IS NOT NULL'; params=[]
        if sender is not None:
            where+=' AND sender=?'; params.append(sender)
        dated=self.db.execute(f'SELECT hash,subject,sender,date FROM messages{where} ORDER BY sent_ts,hash LIMIT ?',
                              (*params,limit)).fetchall()
        if len(dated)<limit:
            missing=' WHERE sent_ts IS NULL'+(' AND sender=?' if sender is not None else '')
            dated+=self.db.execute(f'SELECT hash,subject,sender,date FROM messages{missing} ORDER BY hash LIMIT ?',
                                   (*params,limit-len(dated))).fetchall()
        return dated
    def correspondents(self, limit=100):
        return self.db.execute(
            "SELECT sender, count(*) FROM messages GROUP BY sender ORDER BY count(*) DESC, sender LIMIT ?",
            (max(1,min(int(limit),5000)),)).fetchall()
    def thread(self, digest):
        """Return linked messages using Message-ID and In-Reply-To, not subject guesses."""
        row=self.db.execute('SELECT message_id,reply_to FROM messages WHERE hash=?',(digest,)).fetchone()
        if row is None: raise ValueError('Unknown message')
        visited={digest}
        frontier={value for value in row if value}
        identifiers=set()
        while frontier:
            value=frontier.pop()
            if value in identifiers: continue
            identifiers.add(value)
            for h,mid,parent in self.db.execute(
                'SELECT hash,message_id,reply_to FROM messages WHERE message_id=? OR reply_to=?',(value,value)):
                visited.add(h)
                frontier.update(v for v in (mid,parent) if v and v not in identifiers)
        return [self.details(h) | {'sha256':h} for h in sorted(visited)]
    def provenance(self, digest):
        """Where this message came from, with the time each copy was acquired."""
        self._require_message(digest)
        return [dict(zip(('account','folder','validity','uid','first_seen'),row)) for row in
                self.db.execute('SELECT account,folder,validity,uid,first_seen FROM origins'
                                ' WHERE hash=? ORDER BY account,folder,validity,uid',(digest,))]
    def duplicates(self, limit=500):
        """Messages archived from more than one account or folder, most copied first."""
        return self.db.execute(
            "SELECT hash, count(*) AS places, group_concat(place,'; ')"
            " FROM (SELECT hash, account||' / '||folder AS place FROM origins GROUP BY hash, account, folder)"
            " GROUP BY hash HAVING count(*)>1 ORDER BY count(*) DESC, hash LIMIT ?",
            (max(1,min(int(limit),5000)),)).fetchall()
    def interchange(self, since=None, limit=None):
        """Yield portable metadata records for HB Continuum and other readers.

        Each record carries stable identifiers, stored headers, attachment
        references and provenance, but no message body, so an integration can
        decide separately whether to read original files. `since` restricts the
        export to messages acquired at or after that ISO timestamp, which makes
        incremental hand-off possible; imports without provenance are skipped in
        that mode. Records are produced one at a time to bound memory use.
        """
        sql=('SELECT hash,subject,sender,date,message_id,reply_to,recipient,cc,bcc,sent_ts FROM messages m')
        params=[]
        if since is not None:
            sql+=' WHERE EXISTS (SELECT 1 FROM origins o WHERE o.hash=m.hash AND o.first_seen>=?)'
            params.append(str(since))
        sql+=' ORDER BY m.rowid'
        if limit is not None:
            sql+=' LIMIT ?'; params.append(max(1,min(int(limit),1_000_000)))
        for row in self.db.execute(sql,params):
            digest=row[0]
            yield {'sha256':digest,'subject':row[1],'sender':row[2],'date':row[3],
                   'sent_ts':row[9],'message_id':row[4],'reply_to':row[5],
                   'recipient':row[6],'cc':row[7],'bcc':row[8],
                   'attachments':[dict(zip(('filename','content_type','size','sha256'),item))
                                  for item in self.attachments(digest)],
                   'origins':[dict(zip(('account','folder','validity','uid','first_seen'),item)) for item in
                              self.db.execute('SELECT account,folder,validity,uid,first_seen FROM origins'
                                              ' WHERE hash=? ORDER BY account,folder,validity,uid',(digest,))]}
    def stats(self):
        return {'messages':self.db.execute('SELECT count(*) FROM messages').fetchone()[0],
                'origins':self.db.execute('SELECT count(*) FROM origins').fetchone()[0],
                'attachments':self.db.execute('SELECT count(*) FROM attachments').fetchone()[0]}
    @staticmethod
    def _password_for(host, password):
        """Gmail shows app passwords in groups; whitespace is not part of the secret."""
        return ''.join(password.split()) if host.lower()=='imap.gmail.com' else password
    def folders(self, host, user, password):
        """List the server's mailboxes read-only; no message is fetched or changed."""
        from preferences import load
        prefs=load(self.root)
        with imaplib.IMAP4_SSL(host, ssl_context=ssl.create_default_context(), timeout=prefs['network_timeout']) as m:
            m.login(user,self._password_for(host,password))
            status,data=m.list()
        if status!='OK': raise RuntimeError('Folder listing failed')
        return [folders for folders in (parse_folder_list(entry) for entry in data) if folders]
    def sync(self, host, user, password, folder='INBOX'):
        """Synchronize one mailbox, recording every attempt in the local sync log.

        The log holds timings, counts and error text only: never passwords,
        subjects, senders or message bodies.
        """
        from sync_lock import sync_lock
        account=host+'|'+user
        started=self.db.execute("SELECT datetime('now')").fetchone()[0]
        try:
            with sync_lock(self.root):
                count=self._sync(host, user, password, folder)
        except Exception as error:
            try: self._log_sync(account,folder,started,0,f'{type(error).__name__}: {error}')
            except Exception: pass
            raise
        self._log_sync(account,folder,started,count,'')
        return count
    def _log_sync(self, account, folder, started, archived, error):
        with self.db:
            self.db.execute("INSERT INTO sync_log(account,folder,started,finished,archived,error) VALUES(?,?,?,datetime('now'),?,?)",
                            (account,folder,started,archived,(error or '')[:500] or None))
            self.db.execute('DELETE FROM sync_log WHERE id NOT IN (SELECT id FROM sync_log ORDER BY id DESC LIMIT ?)',(SYNC_LOG_LIMIT,))
    def sync_log(self, limit=100):
        """Recent synchronization attempts, newest first, for local diagnostics."""
        return self.db.execute('SELECT account,folder,started,finished,archived,error FROM sync_log ORDER BY id DESC LIMIT ?',(max(1,min(int(limit),SYNC_LOG_LIMIT)),)).fetchall()
    def _sync(self, host, user, password, folder):
        if folder.startswith('"') and folder.endswith('"'):
            folder=folder[1:-1]
        if not folder or any(c in folder for c in '\r\n\x00'):
            raise ValueError('Invalid mailbox name')
        quoted='"'+folder.replace('\\','\\\\').replace('"','\\"')+'"'
        password=self._password_for(host,password)
        from preferences import load
        prefs=load(self.root)
        with imaplib.IMAP4_SSL(host, ssl_context=ssl.create_default_context(), timeout=prefs['network_timeout']) as m:
            m.login(user,password)
            if m.select(quoted,readonly=True)[0]!='OK': raise RuntimeError('Select failed')
            resp=m.response('UIDVALIDITY')[1]
            if not resp or resp[0] is None or not resp[0].decode().isdigit(): raise RuntimeError('Missing UIDVALIDITY')
            validity=resp[0].decode()
            account=host+'|'+user
            watermark=self._sync_state(account,folder,validity)
            # Only ask the server for UIDs above the stored watermark, then add any
            # recorded failures below it so they are retried until they succeed or
            # exhaust their attempt budget.
            status,data=m.uid('search',None,f'{watermark+1}:*' if watermark else 'ALL')
            if status!='OK': raise RuntimeError('Search failed')
            pending={int(uid) for uid in data[0].split() if uid.decode().isdigit() and int(uid)>watermark}
            pending.update(uid for (uid,) in self.db.execute(
                'SELECT uid FROM sync_failures WHERE account=? AND folder=? AND validity=?',(account,folder,validity))
                if uid.isdigit() and int(uid)<=watermark)
            count=0
            for uid in sorted(pending):
                origin=(account,folder,validity,str(uid))
                if self.db.execute('SELECT 1 FROM origins WHERE account=? AND folder IN (?,?) AND validity=? AND uid=?',(account,folder,quoted,validity,str(uid))).fetchone(): continue
                attempts=self._failure_attempts(origin)
                if attempts>=SYNC_MAX_ATTEMPTS: continue
                try:
                    payload=[p[1] for p in self._fetch(m,uid) if isinstance(p,tuple)]
                    if len(payload)!=1: raise RuntimeError('Unexpected fetch response')
                    if not payload[0]: raise RuntimeError('Empty fetch response')
                    self.ingest(payload[0],origin); count+=1
                except SyncInterrupted:
                    raise
                except Exception as error:
                    # Bookkeeping must never mask the failure that caused it.
                    try: self._record_failure(origin,f'{type(error).__name__}: {error}')
                    except Exception: pass
                    raise
                if attempts:
                    with self.db: self.db.execute('DELETE FROM sync_failures WHERE account=? AND folder=? AND validity=? AND uid=?',origin)
                self._save_sync_state(account,folder,validity,uid)
                if prefs['batch_limit'] and count>=prefs['batch_limit']: break
            return count
    def _sync_state(self, account, folder, validity):
        row=self.db.execute('SELECT last_uid FROM sync_state WHERE account=? AND folder=? AND validity=?',(account,folder,validity)).fetchone()
        return row[0] if row else 0
    def _save_sync_state(self, account, folder, validity, last_uid):
        with self.db:
            self.db.execute('''INSERT INTO sync_state(account,folder,validity,last_uid,updated) VALUES(?,?,?,?,datetime('now'))
                ON CONFLICT(account,folder,validity) DO UPDATE SET last_uid=max(last_uid,excluded.last_uid), updated=excluded.updated''',(account,folder,validity,last_uid))
    def _fetch(self, connection, uid, attempts=SYNC_MAX_ATTEMPTS):
        """Fetch one UID with BODY.PEEK, retrying transient connection failures.

        Exhausted retries raise SyncInterrupted: the connection is unusable, which
        says nothing about the message, so it must not consume its attempt budget.
        """
        failure=None
        for attempt in range(attempts):
            try:
                status,parts=connection.uid('fetch',uid,'(BODY.PEEK[])')
                if status!='OK': raise RuntimeError('Fetch failed')
                return parts
            except (imaplib.IMAP4.abort,OSError) as error:
                failure=error
                if attempt+1<attempts: time.sleep(2**attempt)
        raise SyncInterrupted(f'Fetch interrupted after {attempts} attempts: {failure}')
    def _failure_attempts(self, origin):
        row=self.db.execute('SELECT attempts FROM sync_failures WHERE account=? AND folder=? AND validity=? AND uid=?',origin).fetchone()
        return row[0] if row else 0
    def _record_failure(self, origin, error):
        with self.db:
            self.db.execute('''INSERT INTO sync_failures(account,folder,validity,uid,error,attempts,last_seen)
                VALUES(?,?,?,?,?,1,datetime('now'))
                ON CONFLICT(account,folder,validity,uid) DO UPDATE SET attempts=attempts+1, error=excluded.error, last_seen=excluded.last_seen''',(*origin,error))
    def failures(self, limit=500):
        """Messages that could not be archived, with attempt counts, most recent first."""
        return self.db.execute('SELECT account,folder,validity,uid,attempts,error,last_seen FROM sync_failures ORDER BY last_seen DESC LIMIT ?',(max(1,min(int(limit),5000)),)).fetchall()

def main():
    import getpass
    p=argparse.ArgumentParser(); p.add_argument('--archive',default='~/.hb-dispatch'); p.add_argument('--version',action='version',version=f'%(prog)s {__version__}'); sub=p.add_subparsers(dest='cmd',required=True)
    q=sub.add_parser('import'); q.add_argument('files',nargs='+'); q=sub.add_parser('search'); q.add_argument('query',nargs='?',default=''); q.add_argument('--sender'); q.add_argument('--recipient'); q.add_argument('--attachment'); q.add_argument('--after'); q.add_argument('--before'); q.add_argument('--limit',default=100);  sub.add_parser('verify'); q=sub.add_parser('check'); q.add_argument('--full',action='store_true'); sub.add_parser('reindex'); q=sub.add_parser('failures'); q.add_argument('--limit',default=500); q=sub.add_parser('duplicates'); q.add_argument('--limit',default=500); q=sub.add_parser('provenance'); q.add_argument('hash'); q=sub.add_parser('log'); q.add_argument('--limit',default=100); q=sub.add_parser('attachments'); q.add_argument('hash'); q=sub.add_parser('attachment'); q.add_argument('sha256'); q.add_argument('destination'); sub.add_parser('verify-attachments'); q=sub.add_parser('export'); q.add_argument('destination'); q.add_argument('hashes',nargs='+'); q=sub.add_parser('export-mbox'); q.add_argument('destination'); q.add_argument('hashes',nargs='+'); q=sub.add_parser('interchange'); q.add_argument('destination'); q.add_argument('--since'); q.add_argument('--limit'); q=sub.add_parser('sync'); q.add_argument('host'); q.add_argument('user'); q.add_argument('--folder',action='append'); q=sub.add_parser('folders'); q.add_argument('host'); q.add_argument('user'); sub.add_parser('gui')
    a=p.parse_args(); ar=Archive(a.archive)
    try: return _run_command(ar,a)
    finally: ar.db.close()

def _run_command(ar, a):
    import getpass
    if a.cmd=='import':
        for f in a.files:
            path=Path(f)
            if path.is_dir():
                imported,skipped=ar.import_directory(path)
                print(json.dumps({'directory':str(path),'imported':imported,'skipped':skipped}))
            elif path.suffix.lower() in ('.mbox','.mbx'):
                imported,skipped=ar.import_mbox(path)
                print(json.dumps({'file':str(path),'imported':imported,'skipped':skipped}))
            else: print(ar.ingest(path.read_bytes()))
    elif a.cmd=='search': print(json.dumps(ar.find(a.query,limit=a.limit,sender=a.sender,after=a.after,
                                                  before=a.before,recipient=a.recipient,attachment=a.attachment),indent=2))
    elif a.cmd=='verify':
        bad=ar.verify(); print(json.dumps(bad)); return int(bool(bad))
    elif a.cmd=='check':
        problems=ar.check(a.full); print(json.dumps(problems)); return int(bool(problems))
    elif a.cmd=='reindex': print(ar.reindex())
    elif a.cmd=='attachments': print(json.dumps(ar.attachments(a.hash),indent=2))
    elif a.cmd=='attachment':
        data=ar.attachment_bytes(a.sha256)
        with os.fdopen(os.open(Path(a.destination),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as output:
            output.write(data)
    elif a.cmd=='verify-attachments':
        bad=ar.verify_attachments(); print(json.dumps(bad)); return int(bool(bad))
    elif a.cmd=='failures': print(json.dumps(ar.failures(a.limit),indent=2))
    elif a.cmd=='duplicates': print(json.dumps(ar.duplicates(a.limit),indent=2))
    elif a.cmd=='provenance': print(json.dumps(ar.provenance(a.hash),indent=2))
    elif a.cmd=='log': print(json.dumps(ar.sync_log(a.limit),indent=2))
    elif a.cmd=='export': ar.export(a.hashes,a.destination)
    elif a.cmd=='export-mbox': print(ar.export_mbox(a.hashes,a.destination))
    elif a.cmd=='interchange':
        with os.fdopen(os.open(Path(a.destination),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w',encoding='utf-8') as output:
            output.write('{"format":"hb-dispatch-interchange-1","messages":[')
            first=True
            for record in ar.interchange(a.since,a.limit):
                output.write(('' if first else ',')+json.dumps(record,ensure_ascii=False))
                first=False
            output.write(']}')
        print(Path(a.destination).resolve())
    elif a.cmd=='sync':
        password=getpass.getpass()
        print(sum(ar.sync(a.host,a.user,password,folder) for folder in (a.folder or ['INBOX'])))
    elif a.cmd=='folders': print(json.dumps(ar.folders(a.host,a.user,getpass.getpass()),indent=2))
    elif a.cmd=='gui':
        from desktop import launch
        launch(ar)
    return 0
if __name__=='__main__': raise SystemExit(main())
