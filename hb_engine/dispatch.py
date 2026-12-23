# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Honey Badger Universe LLC
"""Local read-only email archive. No network access except explicit sync."""
import shutil, argparse, hashlib, imaplib, logging, sqlite3, ssl, json, os, tempfile
from contextlib import closing
from datetime import datetime, timezone
from .db import connect as db_connect
from pathlib import Path

__version__ = '2.6.0'

def valid_hash(value):
    return isinstance(value,str) and len(value)==64 and all(c in '0123456789abcdef' for c in value)

def _raw_digests(raw):
    """Message hashes present in a RawStore or in a plain `raw` directory."""
    if hasattr(raw,'digests'):
        return set(raw.digests())
    directory=Path(raw)
    return {p.stem for suffix in ('*.eml','*.eml.enc')
            for p in directory.glob(suffix) if p.is_file()}


def verify_raw(conn, raw):
    """Return stored hashes whose original is missing, unsafe or altered.

    `raw` is either a RawStore (sealed or plain) or a directory path; the
    directory case is kept for callers and tests that predate the store.
    """
    store = raw if hasattr(raw,'read') else None
    bad=[]
    for h, in conn.execute('SELECT hash FROM messages'):
        if not valid_hash(h): bad.append(h); continue
        try:
            if store is not None:
                if not store.verify(h): bad.append(h)
                continue
            path=raw/(h+'.eml')
            if path.is_symlink() or not path.is_file(): bad.append(h); continue
            with path.open('rb') as f:
                if hashlib.file_digest(f,'sha256').hexdigest()!=h: bad.append(h)
        except (OSError, ValueError): bad.append(h)
    return bad

def _legacy_timeline(conn, sender, limit, offset, order, after, before):
    """In-memory ordering for an archive that has not been migrated to schema 3."""
    from .timestamps import parse_timestamp
    sql='SELECT hash,subject,sender,date FROM messages'
    params=()
    if sender is not None:
        sql+=' WHERE sender=?'
        params=(sender,)
    rows=[]
    for row in conn.execute(sql,params):
        epoch,_=parse_timestamp(row[3])
        if after is not None and (epoch is None or epoch<after): continue
        if before is not None and (epoch is None or epoch>=before): continue
        rows.append((epoch,row))
    known=[item for item in rows if item[0] is not None]
    unknown=[item for item in rows if item[0] is None]
    if str(order).lower()=='desc':
        known.sort(key=lambda item:(item[0],item[1][0]),reverse=True)
    else:
        known.sort(key=lambda item:(item[0],item[1][0]))
    ordered=[row for _,row in known]+[row for _,row in unknown]
    return ordered[offset:offset+limit]

def _visible_message_filter(conn, exclude_disabled):
    """SQL condition keeping messages not tied solely to disabled accounts."""
    if not exclude_disabled:
        return None, []
    try:
        accounts=[key for key, in conn.execute(
            "SELECT source_key FROM source_settings WHERE source='email' "
            'AND disabled_at IS NOT NULL')]
    except sqlite3.OperationalError:
        return None, []
    if not accounts:
        return None, []
    placeholders=','.join('?' for _ in accounts)
    condition=('(NOT EXISTS (SELECT 1 FROM origins o WHERE o.hash=m.hash) OR EXISTS '
               '(SELECT 1 FROM origins o WHERE o.hash=m.hash AND o.account NOT IN ('
               + placeholders + ')))')
    return condition, accounts

def timeline_rows(conn, sender=None, limit=100, offset=0, order='asc', after=None, before=None,
                  exclude_disabled=False):
    """Chronological view of declared message dates; unknown dates sort last.

    Ordering happens in SQL against the indexed `sort_ts` column so large
    archives are paginated without loading every row. Archives still on
    schema 2 fall back to an in-memory sort. With `exclude_disabled`, messages
    whose only known accounts are disabled are omitted; messages with no
    account, or shared with an enabled account, remain visible.
    """
    limit=max(1,min(int(limit),5000))
    offset=max(0,int(offset or 0))
    direction='DESC' if str(order).lower()=='desc' else 'ASC'
    visibility, visibility_params=_visible_message_filter(conn, exclude_disabled)
    dated=['m.sort_ts IS NOT NULL']
    dated_params=[]
    if sender is not None: dated.append('m.sender=?'); dated_params.append(sender)
    if after is not None: dated.append('m.sort_ts>=?'); dated_params.append(int(after))
    if before is not None: dated.append('m.sort_ts<?'); dated_params.append(int(before))
    if visibility: dated.append(visibility); dated_params.extend(visibility_params)
    dated_sql=('SELECT m.hash,m.subject,m.sender,m.date FROM messages m WHERE '+
               (' AND '.join(dated))+' ORDER BY m.sort_ts '+direction+', m.hash ASC LIMIT ? OFFSET ?')
    try:
        rows=conn.execute(dated_sql,(*dated_params,limit,offset)).fetchall()
        # Unknown dates always trail the dated records, and a date-range
        # filter excludes them entirely.
        if len(rows)<limit and after is None and before is None:
            unknown_offset=0
            if not rows:
                known_total=conn.execute(
                    'SELECT count(*) FROM messages m WHERE '+(' AND '.join(dated)),
                    dated_params).fetchone()[0]
                unknown_offset=max(0,offset-known_total)
            unknown=['m.sort_ts IS NULL']
            unknown_params=[]
            if sender is not None:
                unknown.append('m.sender=?'); unknown_params.append(sender)
            if visibility:
                unknown.append(visibility); unknown_params.extend(visibility_params)
            rows.extend(conn.execute(
                'SELECT m.hash,m.subject,m.sender,m.date FROM messages m WHERE '+
                (' AND '.join(unknown))+' ORDER BY m.hash ASC LIMIT ? OFFSET ?',
                (*unknown_params,limit-len(rows),unknown_offset)).fetchall())
        return rows
    except sqlite3.OperationalError:
        return _legacy_timeline(conn,sender,limit,offset,order,after,before)

def _thread_groups(rows):
    """Group messages that share Message-ID / In-Reply-To links.

    `rows` is an iterable of `(hash, message_id, reply_to)`. Only links among
    the supplied messages are followed; no subject or time-based guesses.
    """
    rows = list(rows)
    parent = {}
    def find(value):
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value
    def union(first, second):
        left, right = find(first), find(second)
        if left != right:
            parent[right] = left
    by_message_id = {}
    for digest, message_id, _ in rows:
        parent[digest] = digest
        if message_id:
            by_message_id.setdefault(message_id, []).append(digest)
    for digest, message_id, reply_to in rows:
        if message_id:
            for other in by_message_id.get(message_id, ()):
                union(digest, other)
        if reply_to:
            for target in by_message_id.get(reply_to, ()):
                union(digest, target)
    groups = {}
    for digest in parent:
        groups.setdefault(find(digest), []).append(digest)
    return list(groups.values())

def relationship_graph(conn, root, limit_nodes=30, max_edges=200, after=None, before=None):
    """Observed co-participation in shared email threads or catalog conversations.

    An edge means two participants appear in the same archived thread
    (Message-ID / In-Reply-To) or the same catalog conversation key. It is
    not a claim about the nature of any relationship. Isolated
    correspondents and pairs beyond the requested limits are omitted and
    reported as truncated.
    """
    from collections import Counter
    from itertools import combinations
    limit_nodes = max(2, min(int(limit_nodes), 100))
    max_edges = max(1, min(int(max_edges), 500))
    node_stats = {}
    edge_data = {}

    def add_group(source, counter, example):
        people = sorted(counter)[:12]
        size = sum(counter.values())
        for person in people:
            stats = node_stats.setdefault((source, person), {'messages': 0, 'threads': 0})
            stats['messages'] += counter[person]
            stats['threads'] += 1
        for first, second in combinations(people, 2):
            entry = edge_data.setdefault((source, first, second),
                                         {'threads': 0, 'messages': 0, 'examples': []})
            entry['threads'] += 1
            entry['messages'] += size
            if example and len(entry['examples']) < 3:
                entry['examples'].append(example)

    try:
        clauses = []
        params = []
        if after is not None:
            clauses.append('sort_ts>=?'); params.append(int(after))
        if before is not None:
            clauses.append('sort_ts<?'); params.append(int(before))
        sql = ('SELECT hash,message_id,reply_to,sender,subject,date FROM messages'
               + (' WHERE ' + ' AND '.join(clauses) if clauses else ''))
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        from .timestamps import parse_timestamp
        rows = []
        for row in conn.execute(
                'SELECT hash,message_id,reply_to,sender,subject,date FROM messages'):
            epoch, _ = parse_timestamp(row[5])
            if after is not None and (epoch is None or epoch < after):
                continue
            if before is not None and (epoch is None or epoch >= before):
                continue
            rows.append(row)
    info = {row[0]: {'sender': row[3] or '', 'subject': row[4] or '',
                     'date': row[5] or ''} for row in rows}
    for group in _thread_groups((row[0], row[1], row[2]) for row in rows):
        people = Counter(info[digest]['sender'] for digest in group
                         if info[digest]['sender'])
        example = None
        for digest in group:
            if info[digest]['subject']:
                example = {'kind': 'email', 'id': digest,
                           'title': info[digest]['subject'],
                           'date': info[digest]['date']}
                break
        if people:
            add_group('email', people, example)

    catalog_path = root / 'catalog.sqlite3'
    if catalog_path.is_file():
        from datetime import datetime, timezone
        clauses = ["record_kind='message'", 'actor IS NOT NULL', "actor<>''"]
        params = []
        if after is not None:
            clauses.append('occurred_at>=?')
            params.append(datetime.fromtimestamp(after, timezone.utc).isoformat())
        if before is not None:
            clauses.append('occurred_at<?')
            params.append(datetime.fromtimestamp(before, timezone.utc).isoformat())
        with closing(db_connect(str(catalog_path), timeout=30)) as conn:
            conn.execute('PRAGMA query_only=ON')
            catalog_rows = conn.execute(
                'SELECT source_type,source_key,actor,record_id,occurred_at '
                'FROM records WHERE ' + ' AND '.join(clauses), params).fetchall()
        conversations = {}
        for source_type, source_key, actor, record_id, occurred in catalog_rows:
            conversations.setdefault((source_type, source_key), []).append(
                (actor, record_id, occurred))
        for (source_type, source_key), members in conversations.items():
            people = Counter(actor for actor, _, _ in members)
            example = {'kind': 'catalog', 'id': members[0][1],
                       'title': source_key or '', 'date': members[0][2] or ''}
            add_group(source_type, people, example)

    node_truncated = len(node_stats) > limit_nodes
    edges = []
    for (source, first, second), data in edge_data.items():
        edges.append({'source': f'{source}|{first}', 'target': f'{source}|{second}',
                      'source_type': source, 'source_actor': first,
                      'target_actor': second, 'threads': data['threads'],
                      'messages': data['messages'], 'examples': data['examples']})
    edges.sort(key=lambda edge: (-edge['threads'], -edge['messages'],
                                 edge['source_actor'], edge['target_actor']))
    edge_truncated = len(edges) > max_edges
    edges = edges[:max_edges]
    used = {edge['source'] for edge in edges} | {edge['target'] for edge in edges}
    nodes = [{'id': f'{source}|{actor}', 'source': source, 'actor': actor,
              'messages': stats['messages'], 'shared_threads': stats['threads']}
             for (source, actor), stats in node_stats.items()
             if f'{source}|{actor}' in used]
    nodes.sort(key=lambda node: (-node['shared_threads'], -node['messages'], node['actor']))
    nodes = nodes[:limit_nodes]
    allowed = {node['id'] for node in nodes}
    edges = [edge for edge in edges
             if edge['source'] in allowed and edge['target'] in allowed]
    return {
        'nodes': nodes, 'edges': edges,
        'truncated': node_truncated or edge_truncated,
        'definitions': [
            'Edges mean two participants appear in the same archived email thread '
            '(Message-ID / In-Reply-To) or the same catalog conversation key.',
            'A shared thread does not imply any personal, professional or causal '
            'relationship.',
            'Only participants with at least one shared thread are listed; isolated '
            'correspondents are omitted.',
            f'At most 12 participants per thread are compared; at most {max_edges} edges '
            f'and {limit_nodes} nodes are returned, and anything beyond is truncated.',
            'Email addresses and catalog actor names are never merged across sources.',
        ],
    }


def correspondent_counts(conn, limit=100, exclude_disabled=False):
    visibility, params=_visible_message_filter(conn, exclude_disabled)
    where=(' WHERE '+visibility) if visibility else ''
    return conn.execute(
        "SELECT m.sender, count(*) FROM messages m"+where+
        " GROUP BY m.sender ORDER BY count(*) DESC, m.sender LIMIT ?",
        (*params, max(1,min(int(limit),5000)))).fetchall()

def diagnose(conn, raw):
    """Consistency report shared by the CLI and the desktop protocol."""
    checks=conn.execute('PRAGMA quick_check').fetchall()
    foreign=conn.execute('PRAGMA foreign_key_check').fetchall()
    hashes={h for h, in conn.execute('SELECT hash FROM messages')}
    indexed={h for h, in conn.execute('SELECT hash FROM search')}
    originals=_raw_digests(raw)
    duplicate=conn.execute('SELECT count(*) FROM search').fetchone()[0]-len(indexed)
    try:
        undated=conn.execute('SELECT count(*) FROM messages WHERE sort_ts IS NULL').fetchone()[0]
    except sqlite3.OperationalError:
        undated=None
    return {'sqlite_ok':checks==[('ok',)],'foreign_key_errors':len(foreign),'messages':len(hashes),
            'undated':undated,
            'index_missing':sorted(hashes-indexed),'index_extra':sorted(indexed-hashes),
            'index_duplicate_rows':duplicate,'raw_missing':sorted(hashes-originals),
            'raw_unindexed':sorted(originals-hashes),'raw_invalid':verify_raw(conn,raw)}

class Archive:
    def __init__(self, root):
        self.root = Path(root).expanduser().resolve(); self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.raw = self.root / 'raw'
        if self.raw.is_symlink() or (self.root / 'archive.sqlite3').is_symlink(): raise ValueError('Unsafe archive path')
        self.raw.mkdir(mode=0o700, exist_ok=True)
        self.preserve_warnings = []
        from .rawstore import RawStore
        self._raw_store = RawStore(self.root)
        self.db = db_connect(self.root / 'archive.sqlite3', timeout=30)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA busy_timeout=30000')
        try:
            self._migrate_safely()
        except BaseException:
            self.db.close()
            raise
    def close(self):
        """Close the archive database; mirrors Catalog/Research/ObjectStore."""
        self.db.close()
    def _migrate_safely(self):
        """Migrate under the archive lock, snapshotting an existing archive first.

        A brand-new database needs no snapshot. If another process is already
        working, an up-to-date schema is safe to use read-only; a pending
        migration must wait rather than race.
        """
        from . import migrations
        from .sync_lock import sync_lock, SyncBusy
        target=migrations.target_version('archive')
        try:
            with sync_lock(self.root):
                version=migrations.current_version(self.db)
                if version<target and migrations.has_schema(self.db):
                    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                    path=self.root/f'archive.v{version}.{stamp}.backup.sqlite3'
                    suffix=1
                    while path.exists():
                        path=self.root/f'archive.v{version}.{stamp}-{suffix}.backup.sqlite3'
                        suffix+=1
                    migrations.snapshot(self.db,path)
                migrations.apply(self.db,'archive',root=self.root)
        except SyncBusy:
            if migrations.current_version(self.db)<target:
                raise
    @property
    def raw_store(self):
        """Access to the archive's own copy of each message (plain or sealed)."""
        return self._raw_store
    def ingest(self, raw, origin=None, preserve=None):
        from .sync_lock import sync_lock
        with sync_lock(self.root):
            return self._ingest(raw,origin,preserve=preserve)
    def _ingest(self, raw, origin=None, preserve=None):
        if len(raw) > 64 * 1024 * 1024: raise ValueError('Message exceeds 64 MiB limit')
        digest = hashlib.sha256(raw).hexdigest()
        store = self.raw_store
        target = store.path(digest)
        if target.is_symlink(): raise ValueError('Unsafe raw file')
        store.write(raw, digest)
        if hashlib.sha256(store.read(digest)).hexdigest()!=digest: raise ValueError('Raw integrity mismatch')
        from .mime_index import EXTRACTION_VERSION, extract, index_text
        from .timestamps import parse_timestamp
        msg,body,attachments=extract(raw)
        fields=[str(msg.get(k,'')) for k in ('Subject','From','Date','Message-ID','In-Reply-To')]
        references=str(msg.get('References',''))
        sort_ts,precision=parse_timestamp(fields[2])
        with self.db:
            cur=self.db.execute(
                'INSERT OR IGNORE INTO messages(hash,subject,sender,date,message_id,reply_to,body,'
                'sort_ts,date_precision,size,references_text) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (digest,*fields,body,sort_ts,precision,len(raw),references))
            if cur.rowcount:
                self.db.execute('INSERT INTO search VALUES(?,?,?,?)',(digest,fields[0],fields[1],index_text(body,attachments)))
                self.db.executemany('INSERT INTO attachment_index VALUES(?,?,?,?,?)',[(digest,*a) for a in attachments])
                self.db.execute('INSERT INTO extraction_versions VALUES(?,?)',
                                (digest, EXTRACTION_VERSION))
            if origin:
                self.db.execute('INSERT OR IGNORE INTO origins VALUES(?,?,?,?,?)',(*origin,digest))
                if self.db.execute('SELECT hash FROM origins WHERE account=? AND folder=? AND validity=? AND uid=?',origin).fetchone()[0]!=digest: raise ValueError('Origin conflict')
        self._preserve_message(raw,digest,origin,preserve)
        return digest
    def _preserve_message(self, raw, digest, origin, preserve=None):
        """Copy the message and its attachments into the managed store.

        Preserve mode only. A failure is recorded on the archive rather than
        raised, because a message that is already safely stored must not be
        lost when its copy cannot be made.
        """
        try:
            from . import preserve as preserve_module
            wanted = preserve_module.enabled(self.root) if preserve is None else bool(preserve)
            if not wanted:
                return None
            account=folder=uid=None
            if origin:
                account,folder,_,uid=origin
            report=preserve_module.preserve_message_in_archive(
                self.root,raw,digest,account=account,folder=folder,uid=uid)
            if report and report['errors']:
                self.preserve_warnings.append(
                    {'hash': digest, 'errors': report['errors'][:5]})
                del self.preserve_warnings[:-50]
            return report
        except Exception as exc:
            self.preserve_warnings.append(
                {'hash': digest, 'errors': [type(exc).__name__ + ': ' + str(exc)]})
            del self.preserve_warnings[:-50]
            return None
    def begin_import_run(self, source, source_key=None):
        """Open an import-run record so the UI can show real history."""
        now=datetime.now(timezone.utc).isoformat(timespec='seconds')
        with self.db:
            cur=self.db.execute(
                'INSERT INTO import_runs(source,source_key,started_at,status) VALUES(?,?,?,?)',
                (source,source_key,now,'running'))
        return cur.lastrowid
    def finish_import_run(self, run_id, status='ok', files_seen=None, records_seen=None,
                          records_new=None, records_existing=None, records_failed=None,
                          detail=None):
        now=datetime.now(timezone.utc).isoformat(timespec='seconds')
        with self.db:
            self.db.execute(
                'UPDATE import_runs SET finished_at=?,status=?,files_seen=?,records_seen=?,'
                'records_new=?,records_existing=?,records_failed=?,detail=? WHERE id=?',
                (now,status,files_seen,records_seen,records_new,records_existing,
                 records_failed,detail,run_id))
        return run_id
    def import_history(self, limit=50):
        limit=max(1,min(int(limit),500))
        return self.db.execute(
            'SELECT id,source,source_key,started_at,finished_at,status,files_seen,'
            'records_seen,records_new,records_existing,records_failed,detail '
            'FROM import_runs ORDER BY COALESCE(finished_at,started_at) DESC, id DESC LIMIT ?',
            (limit,)).fetchall()
    def source_enabled(self, source, source_key):
        """False when a source is explicitly disabled for new ingestion."""
        if source not in ('email','catalog'): raise ValueError('Unknown source type')
        row=self.db.execute(
            'SELECT disabled_at FROM source_settings WHERE source=? AND source_key=?',
            (source,source_key)).fetchone()
        return row is None or row[0] is None
    def source_set_enabled(self, source, source_key, enabled, note=None):
        """Enable or disable a source without touching its historical records."""
        self._validate_source(source, source_key, note)
        now=datetime.now(timezone.utc).isoformat(timespec='seconds')
        with self.db:
            self.db.execute(
                'INSERT INTO source_settings(source,source_key,disabled_at,note) VALUES(?,?,?,?) '
                'ON CONFLICT(source,source_key) DO UPDATE SET '
                'disabled_at=excluded.disabled_at, note=excluded.note',
                (source,source_key,None if enabled else now,note))
            self.db.execute(
                'INSERT INTO source_events(source,source_key,action,at,detail) VALUES(?,?,?,?,?)',
                (source,source_key,'enabled' if enabled else 'disabled',now,note))
        return {'source':source,'source_key':source_key,'enabled':bool(enabled),'note':note}
    def source_events(self, limit=100):
        limit=max(1,min(int(limit),500))
        return self.db.execute(
            'SELECT id,source,source_key,action,at,detail FROM source_events '
            'ORDER BY at DESC, id DESC LIMIT ?',(limit,)).fetchall()
    def _validate_source(self, source, source_key, note=None):
        if source not in ('email','catalog'):
            raise ValueError('Unknown source type')
        if (not isinstance(source_key,str) or not source_key or len(source_key)>500
                or any(ord(c)<32 for c in source_key)):
            raise ValueError('Invalid source key')
        if note is not None and (not isinstance(note,str) or len(note)>1000
                                 or any(ord(c)<32 and c not in '\n\t' for c in note)):
            raise ValueError('Invalid note')
    def _unique_hashes(self, account):
        """Hashes whose only mailbox account is `account`."""
        return [h for h, in self.db.execute(
            'SELECT o.hash FROM origins o WHERE o.account=? GROUP BY o.hash '
            'HAVING (SELECT count(DISTINCT x.account) FROM origins x WHERE x.hash=o.hash)=1',
            (account,))]
    def _settings_exist(self, source, source_key):
        return self.db.execute(
            'SELECT 1 FROM source_settings WHERE source=? AND source_key=?',
            (source,source_key)).fetchone() is not None
    def source_removal_preview(self, source, source_key):
        """Describe exactly what removing a source would delete and retain."""
        self._validate_source(source,source_key)
        if source=='email':
            origins=self.db.execute('SELECT count(*) FROM origins WHERE account=?',
                                    (source_key,)).fetchone()[0]
            messages=self.db.execute('SELECT count(DISTINCT hash) FROM origins WHERE account=?',
                                     (source_key,)).fetchone()[0]
            unique=self._unique_hashes(source_key)
            raw_bytes=self.db.execute(
                'SELECT coalesce(sum(m.size),0) FROM messages m WHERE m.hash IN ('
                'SELECT o.hash FROM origins o WHERE o.account=? GROUP BY o.hash '
                'HAVING (SELECT count(DISTINCT x.account) FROM origins x WHERE x.hash=o.hash)=1)',
                (source_key,)).fetchone()[0] if unique else 0
            if origins==0 and messages==0 and not self._settings_exist(source,source_key):
                raise ValueError('Unknown email account')
            retained=messages-len(unique)
            return {
                'source':source,'source_key':source_key,'removable':True,
                'origins_removed':origins,'records_removed':len(unique),
                'records_retained':retained,'shared_duplicates_retained':retained,
                'raw_bytes_freed':raw_bytes,'catalog_records_removed':0,
                'catalog_files_removed':0,'catalog_bytes':0,
                'research_annotations_retained':True,
                'explanation':[
                    f'{origins} mailbox-origin records will be deleted.',
                    f'{len(unique)} unique messages and their preserved EML originals will be deleted.',
                    f'{retained} messages also exist in another account and will be retained.',
                    'Messages imported from .eml files have no account and are never affected.',
                    'Research tags, metadata and summaries keyed by removed message hashes stay in '
                    'the research overlay; the same original re-imports under the same hash.',
                ]}
        catalog_path=self.root/'catalog.sqlite3'
        if not catalog_path.is_file():
            if self._settings_exist(source,source_key): catalog_path=None
            else: raise ValueError('Unknown catalog source')
        files=records=size=0
        if catalog_path is not None:
            with closing(db_connect(str(catalog_path),timeout=30)) as conn:
                conn.execute('PRAGMA query_only=ON')
                files,size=conn.execute(
                    'SELECT count(*),coalesce(sum(size),0) FROM source_files WHERE source_type=?',
                    (source_key,)).fetchone()
                records=conn.execute('SELECT count(*) FROM records WHERE source_type=?',
                                     (source_key,)).fetchone()[0]
        if files==0 and records==0 and not self._settings_exist(source,source_key):
            raise ValueError('Unknown catalog source')
        return {
            'source':source,'source_key':source_key,'removable':True,
            'origins_removed':0,'records_removed':records,'records_retained':0,
            'shared_duplicates_retained':0,'raw_bytes_freed':0,
            'catalog_records_removed':records,'catalog_files_removed':files,
            'catalog_bytes':size,'research_annotations_retained':False,
            'explanation':[
                f'{records} catalog records will be deleted.',
                f'{files} catalog source-file references will be deleted.',
                'Original export files on disk are not modified or deleted.',
                'Archived email and other catalog sources are unaffected.',
            ]}
    def verify_source(self, source, source_key, progress=None, cancel_event=None):
        """Verify integrity for one email account or catalog source only.

        Email checks are scoped to message hashes reachable from the account's
        mailbox origins. Catalog checks re-hash the recorded export files where
        they still exist. Hash checks detect changed bytes, not authenticity.
        """
        self._validate_source(source,source_key)
        if source=='email':
            hashes=[h for h, in self.db.execute(
                'SELECT DISTINCT hash FROM origins WHERE account=? ORDER BY hash',
                (source_key,))]
            if not hashes and not self._settings_exist(source,source_key):
                raise ValueError('Unknown email account')
            bad=[]; missing=[]; checked=0; cancelled=False
            for done,h in enumerate(hashes,1):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled=True; break
                checked+=1
                if not valid_hash(h):
                    bad.append(h)
                else:
                    path=self.raw_store.path(h)
                    try:
                        if path.is_symlink() or not path.is_file():
                            missing.append(h)
                        else:
                            with path.open('rb') as handle:
                                if hashlib.file_digest(handle,'sha256').hexdigest()!=h:
                                    bad.append(h)
                    except OSError:
                        missing.append(h)
                if progress is not None and (done%50==0 or done==len(hashes)):
                    progress(done,len(hashes),h,'checked')
            return {'source':source,'source_key':source_key,'checked':checked,
                    'ok':checked-len(bad)-len(missing),'bad':bad,'missing':missing,
                    'cancelled':cancelled}
        catalog_path=self.root/'catalog.sqlite3'
        if not catalog_path.is_file():
            if self._settings_exist(source,source_key):
                return {'source':source,'source_key':source_key,'checked':0,'ok':0,
                        'bad':[],'missing':[],'cancelled':False}
            raise ValueError('Unknown catalog source')
        with closing(db_connect(str(catalog_path),timeout=30)) as conn:
            conn.execute('PRAGMA query_only=ON')
            rows=conn.execute(
                'SELECT file_hash,path FROM source_files WHERE source_type=? ORDER BY path',
                (source_key,)).fetchall()
        if not rows and not self._settings_exist(source,source_key):
            raise ValueError('Unknown catalog source')
        bad=[]; missing=[]; checked=0; cancelled=False
        for done,(expected,recorded) in enumerate(rows,1):
            if cancel_event is not None and cancel_event.is_set():
                cancelled=True; break
            checked+=1
            path=Path(recorded).expanduser()
            try:
                if path.is_symlink() or not path.is_file():
                    missing.append(recorded)
                else:
                    with path.open('rb') as handle:
                        if hashlib.file_digest(handle,'sha256').hexdigest()!=expected:
                            bad.append(recorded)
            except OSError:
                missing.append(recorded)
            if progress is not None:
                progress(done,len(rows),recorded,'checked')
        return {'source':source,'source_key':source_key,'checked':checked,
                'ok':checked-len(bad)-len(missing),'bad':bad,'missing':missing,
                'cancelled':cancelled}
    def source_remove(self, source, source_key, confirm=False):
        """Remove a source after an explicit confirmation, reporting what was kept."""
        if confirm is not True:
            raise ValueError('Removal requires explicit confirmation')
        preview=self.source_removal_preview(source,source_key)
        now=datetime.now(timezone.utc).isoformat(timespec='seconds')
        if source=='email':
            from .sync_lock import sync_lock
            unique=self._unique_hashes(source_key)
            with sync_lock(self.root):
                with self.db:
                    self.db.execute('DELETE FROM origins WHERE account=?',(source_key,))
                    self.db.execute('DELETE FROM imap_folder_state WHERE account_id=?',
                                    (source_key,))
                    self.db.executemany('DELETE FROM attachment_index WHERE hash=?',
                                        [(h,) for h in unique])
                    self.db.executemany('DELETE FROM extraction_versions WHERE hash=?',
                                        [(h,) for h in unique])
                    self.db.executemany('DELETE FROM search WHERE hash=?',[(h,) for h in unique])
                    self.db.executemany('DELETE FROM messages WHERE hash=?',[(h,) for h in unique])
                    self.db.execute('DELETE FROM source_settings WHERE source=? AND source_key=?',
                                    (source,source_key))
                    self.db.execute(
                        'INSERT INTO source_events(source,source_key,action,at,detail) '
                        'VALUES(?,?,?,?,?)',
                        (source,source_key,'removed',now,
                         f"removed {len(unique)} messages; retained "
                         f"{preview['records_retained']} shared"))
            removed=0; failures=[]
            for h in unique:
                path=self.raw_store.path(h)
                try:
                    if path.is_symlink():
                        raise ValueError('Unsafe raw file')
                    path.unlink(missing_ok=True)
                    removed+=1
                except (OSError,ValueError) as exc:
                    failures.append({'hash':h,'error':type(exc).__name__})
            return {**preview,'removed':True,'raw_files_removed':removed,
                    'raw_file_errors':failures}
        from .catalog import Catalog
        from .sync_lock import sync_lock
        with sync_lock(self.root):
            catalog=Catalog(self.root)
            try:
                with catalog.db:
                    catalog.db.execute('DELETE FROM records WHERE source_type=?',(source_key,))
                    catalog.db.execute('DELETE FROM source_files WHERE source_type=?',(source_key,))
            finally:
                catalog.close()
            with self.db:
                self.db.execute('DELETE FROM source_settings WHERE source=? AND source_key=?',
                                (source,source_key))
                self.db.execute(
                    'INSERT INTO source_events(source,source_key,action,at,detail) '
                    'VALUES(?,?,?,?,?)',
                    (source,source_key,'removed',now,
                     f"removed {preview['catalog_records_removed']} catalog records"))
        return {**preview,'removed':True}
    def import_files(self, paths, progress=None, cancel_event=None):
        """Import .eml files or directories with progress, cancellation and history.

        Existing bytes are never rewritten; a file already in the archive is
        counted as existing rather than new. Per-file failures are reported
        without aborting the rest of the run.
        """
        files=[]; errors=[]; seen=set()
        def add_file(candidate):
            key=candidate.resolve()
            if key not in seen:
                seen.add(key)
                files.append(candidate)
        for raw in paths:
            path=Path(raw).expanduser()
            if path.is_symlink():
                errors.append({'path':str(path),'error':'Unsafe symbolic link'})
                continue
            if path.is_dir():
                for current, dirnames, filenames in os.walk(path, followlinks=False):
                    current=Path(current)
                    dirnames[:]=sorted(
                        name for name in dirnames
                        if not name.startswith('.') and not (current/name).is_symlink())
                    for name in sorted(filenames):
                        if name.startswith('.') or not name.lower().endswith('.eml'):
                            continue
                        candidate=current/name
                        if candidate.is_symlink():
                            errors.append({'path':str(candidate),'error':'Unsafe symbolic link'})
                        elif candidate.is_file():
                            add_file(candidate)
                        else:
                            errors.append({'path':str(candidate),'error':'Not a regular file'})
            elif path.is_file():
                add_file(path)
            else:
                errors.append({'path':str(path),'error':'FileNotFoundError: not found'})
        run=self.begin_import_run('eml', ', '.join(str(p) for p in paths)[:200])
        imported=[]; existing=0; processed=0; status='ok'
        total=len(files)
        try:
            for done,path in enumerate(files,1):
                if cancel_event is not None and cancel_event.is_set():
                    status='cancelled'; break
                try:
                    raw=path.read_bytes()
                    digest=hashlib.sha256(raw).hexdigest()
                    is_new=self.db.execute('SELECT 1 FROM messages WHERE hash=?',(digest,)).fetchone() is None
                    self.ingest(raw)
                    processed+=1
                    if is_new: imported.append(digest)
                    else: existing+=1
                    if progress is not None: progress(done,total,str(path),'imported' if is_new else 'existing')
                except Exception as exc:
                    errors.append({'path':str(path),'error':type(exc).__name__+': '+str(exc)})
                    if progress is not None: progress(done,total,str(path),'error')
        except Exception as exc:
            self.finish_import_run(run,'error',len(files),processed,len(imported),existing,
                                   len(errors),type(exc).__name__)
            raise
        self.finish_import_run(run,status,len(files),processed,len(imported),existing,len(errors))
        return {'files_seen':len(files),'imported':len(imported),'existing':existing,
                'hashes':imported,'errors':errors,'cancelled':status=='cancelled','run_id':run}
    def reindex(self, progress=None, cancel_event=None):
        """Repair derived index data from the preserved raw originals.

        Messages extracted by an older build, messages with a missing search
        row, and messages with duplicate search rows are re-extracted. Each
        message is verified against its raw original and re-indexed in its own
        transaction, so an interrupted or cancelled run keeps its progress.
        """
        from .documents import binary_extractors_available
        from .mime_index import EXTRACTION_VERSION, extract, index_text
        from .sync_lock import sync_lock
        count=0
        with sync_lock(self.root):
            pending_sql=(
                'SELECT hash,subject,sender,date FROM messages '
                'WHERE hash NOT IN (SELECT hash FROM extraction_versions WHERE version=?) '
                'OR hash NOT IN (SELECT hash FROM search) '
                'OR hash IN (SELECT hash FROM search GROUP BY hash HAVING count(*)>1)')
            pending_params=[EXTRACTION_VERSION]
            if binary_extractors_available():
                pending_sql += (
                    " OR hash IN (SELECT hash FROM attachment_index WHERE content='' "
                    "AND (lower(mime)=? OR lower(mime)=? OR lower(filename) LIKE '%.pdf' "
                    "OR lower(filename) LIKE '%.docx'))")
                pending_params.extend([
                    'application/pdf',
                    'application/vnd.openxmlformats-officedocument.wordprocessingml.document'])
            pending=self.db.execute(pending_sql,pending_params).fetchall()
            total=len(pending)
            rowids={}
            for rowid,h in self.db.execute('SELECT rowid,hash FROM search'):
                rowids.setdefault(h,[]).append(rowid)
            for done,(h,subject,sender,date) in enumerate(pending,1):
                if cancel_event is not None and cancel_event.is_set(): break
                if not valid_hash(h): raise ValueError('Invalid stored message hash')
                source=self.raw_store.path(h)
                if source.is_symlink(): raise ValueError('Unsafe raw file')
                raw=self.raw_store.read(h)
                if hashlib.sha256(raw).hexdigest()!=h: raise ValueError('Raw integrity mismatch: '+h)
                _,body,attachments=extract(raw)
                from .timestamps import parse_timestamp
                sort_ts,precision=parse_timestamp(date)
                with self.db:
                    self.db.execute('UPDATE messages SET body=?,sort_ts=?,date_precision=? WHERE hash=?',
                                    (body,sort_ts,precision,h))
                    self.db.executemany('DELETE FROM search WHERE rowid=?',[(rid,) for rid in rowids.get(h,[])])
                    self.db.execute('INSERT INTO search VALUES(?,?,?,?)',(h,subject,sender,index_text(body,attachments)))
                    self.db.execute('DELETE FROM attachment_index WHERE hash=?',(h,))
                    self.db.executemany('INSERT INTO attachment_index VALUES(?,?,?,?,?)',[(h,*a) for a in attachments])
                    self.db.execute('INSERT OR REPLACE INTO extraction_versions VALUES(?,?)',
                                    (h, EXTRACTION_VERSION))
                count+=1
                if progress is not None: progress(done,total,h,'reindexed')
        return count
    def attachments(self,h):
        return self.db.execute('SELECT filename,mime,length(content) FROM attachment_index WHERE hash=? ORDER BY part',(h,)).fetchall()
    def entities_build(self, progress=None, cancel_event=None):
        """Populate the entity registry from stored records."""
        from . import entities as entity_module
        return entity_module.build(self.db,progress=progress,
                                   cancel_event=cancel_event)

    def health(self):
        from .sync_lock import sync_lock
        with sync_lock(self.root):
            return self._health()
    def _health(self):
        from .catalog import catalog_health
        from .reporting import folder_coverage
        report = diagnose(self.db, self.raw)
        report['catalog'] = catalog_health(self.root)
        report['folder_coverage'] = folder_coverage(self.db)
        return report
    def recover_orphans(self, progress=None, cancel_event=None):
        """Re-ingest valid raw originals left behind by an interrupted ingest.

        Only byte-verified files with a valid hash are recovered; no origin is
        invented, so a recovered message has no mailbox provenance. Altered,
        oversized and unreadable files are left in place for investigation.
        """
        from .sync_lock import sync_lock
        recovered=[]
        with sync_lock(self.root):
            candidates=[self.raw_store.path(h) for h in self.raw_store.digests()]
            total=len(candidates)
            for done,path in enumerate(candidates,1):
                if cancel_event is not None and cancel_event.is_set(): break
                h=path.stem; status='skipped'
                try:
                    if (valid_hash(h) and not path.is_symlink() and path.is_file()
                            and not self.db.execute('SELECT 1 FROM messages WHERE hash=?',(h,)).fetchone()
                            and path.stat().st_size<=64*1024*1024):
                        raw=path.read_bytes()
                        if hashlib.sha256(raw).hexdigest()==h:
                            self._ingest(raw); recovered.append(h); status='recovered'
                except OSError: status='unreadable'
                if progress is not None: progress(done,total,h,status)
        return recovered
    def find(self, query, limit=100):
        limit=max(1,min(int(limit),5000))
        try:
            return self.db.execute('SELECT hash,subject,sender FROM search WHERE search MATCH ? LIMIT ?', (query,limit)).fetchall()
        except sqlite3.OperationalError:
            phrase='"'+query.replace('"','""')+'"'
            try:
                return self.db.execute('SELECT hash,subject,sender FROM search WHERE search MATCH ? LIMIT ?', (phrase,limit)).fetchall()
            except sqlite3.OperationalError:
                return []
    def verify(self):
        return verify_raw(self.db,self.raw_store)
    def export(self, hashes, destination):
        """Write original message files to a user-chosen directory.

        Boundary: the destination is outside the archive and is written as
        plaintext, even when the archive databases are encrypted.
        """
        dest=Path(destination)
        hashes=list(dict.fromkeys(hashes))
        if not hashes: raise ValueError('Select at least one message')
        for h in hashes:
            if not valid_hash(h):
                raise ValueError('Invalid message hash')
            if not self.db.execute('SELECT 1 FROM messages WHERE hash=?',(h,)).fetchone():
                raise ValueError('Unknown message')
        dest.mkdir(mode=0o700,parents=True,exist_ok=False)
        try:
            manifest=[]
            for h in hashes:
                source=self.raw_store.path(h)
                if source.is_symlink(): raise ValueError('Unsafe raw file')
                raw=self.raw_store.read(h)
                if hashlib.sha256(raw).hexdigest()!=h: raise ValueError('Integrity mismatch')
                with os.fdopen(os.open(dest/(h+'.eml'),os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as output:
                    output.write(raw)
                origins=self.db.execute('SELECT account,folder,validity,uid FROM origins WHERE hash=? ORDER BY account,folder,validity,uid',(h,)).fetchall()
                manifest.append({'sha256':h,'file':h+'.eml','origins':origins})
            with os.fdopen(os.open(dest/'manifest.json',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w',encoding='utf-8') as output:
                json.dump(manifest,output,indent=2)
        except Exception:
            shutil.rmtree(dest)
            raise
    def details(self, digest):
        row=self.db.execute('SELECT subject,sender,date,message_id,reply_to,body FROM messages WHERE hash=?',(digest,)).fetchone()
        if row is None: raise ValueError('Unknown message')
        return dict(zip(('subject','sender','date','message_id','reply_to','body'),row))
    def recent(self, limit=100):
        return self.db.execute('SELECT hash,subject,sender FROM messages ORDER BY rowid DESC LIMIT ?', (max(1,min(int(limit),5000)),)).fetchall()
    def timeline(self, sender=None, limit=100, offset=0, order='asc', after=None, before=None,
                 exclude_disabled=False):
        """Chronological view of declared message dates; unparseable dates sort last."""
        return timeline_rows(self.db,sender,limit,offset,order,after,before,exclude_disabled)
    def correspondents(self, limit=100, exclude_disabled=False):
        return correspondent_counts(self.db,limit,exclude_disabled)
    def relationship_graph(self, limit_nodes=30, max_edges=200, after=None, before=None):
        return relationship_graph(self.db, self.root, limit_nodes, max_edges, after, before)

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
    def stats(self):
        return {'messages':self.db.execute('SELECT count(*) FROM messages').fetchone()[0],
                'origins':self.db.execute('SELECT count(*) FROM origins').fetchone()[0]}
    def sync(self, host, user, password, folder='INBOX', oauth_token=None):
        from .sync_lock import sync_lock
        if not self.source_enabled('email', f'{host}|{user}'):
            raise ValueError('Source is disabled; enable it before synchronizing')
        with sync_lock(self.root):
            run=self.begin_import_run('imap', f'{host}|{user}|{folder}')
            try:
                count=self._sync(host, user, password, folder, oauth_token=oauth_token)
            except Exception as exc:
                self.finish_import_run(run,'error',detail=type(exc).__name__)
                raise
            self.finish_import_run(run,'ok',records_seen=count,records_new=count,
                                   records_existing=0,records_failed=0)
            return count
    def mailboxes(self, host, user, password):
        """List selectable mailboxes on the server. Read-only; makes no changes."""
        from .preferences import load
        prefs=load(self.root)
        from .mail_tls import context
        with imaplib.IMAP4_SSL(host, ssl_context=context(),
                               timeout=prefs['network_timeout']) as m:
            m.login(user,normalize_password(host,password))
            status,lines=m.list()
            if status!='OK': raise RuntimeError('List failed')
        return parse_mailbox_list(lines)

    def sync_mailboxes(self, host, user, password, folders=None):
        """Synchronize several mailboxes in one run, reporting per-folder results."""
        targets=(list(folders) if folders is not None
                 else self.mailboxes(host,user,password))
        if not targets: raise ValueError('No selectable mailboxes were found')
        result={'folders':{},'imported':0,'failed':0}
        for folder in targets:
            try:
                # sync() strips one outer quote pair as legacy input syntax, so
                # pass the raw name wrapped once; a name that genuinely contains
                # quotes then survives intact.
                count=self.sync(host,user,password,'"'+folder+'"')
            except Exception as exc:
                result['folders'][folder]={'error':f'{type(exc).__name__}: {exc}'}
                result['failed']+=1
                continue
            result['folders'][folder]={'imported':count}
            result['imported']+=count
        return result

    def _begin_checkpoint(self, account, folder):
        with self.db:
            cursor=self.db.execute(
                'INSERT INTO sync_checkpoints(account_id, folder_name, started_at, '
                'status) VALUES(?,?,?,\'running\')',
                (account, folder, _now_utc()))
        return cursor.lastrowid

    def _finish_checkpoint(self, checkpoint_id, status, last_uid, new,
                           detail=None):
        with self.db:
            self.db.execute(
                'UPDATE sync_checkpoints SET finished_at=?, status=?, '
                'last_seen_uid=?, messages_new=?, detail=? WHERE id=?',
                (_now_utc(), status, int(last_uid or 0), int(new or 0),
                 detail, checkpoint_id))

    def _folder_state(self, account, folder):
        row=self.db.execute(
            'SELECT uidvalidity, last_seen_uid FROM imap_folder_state '
            'WHERE account_id=? AND folder_name=?',(account,folder)).fetchone()
        if not row:
            return None
        return {'uidvalidity':row[0], 'last_seen_uid':int(row[1] or 0)}

    def _reset_folder_state(self, account, folder, validity):
        with self.db:
            self.db.execute(
                'INSERT INTO imap_folder_state(account_id, folder_name, uidvalidity, '
                'last_seen_uid, remote_message_count, local_message_count, '
                'last_synced_at, status) VALUES(?,?,?,0,NULL,NULL,?,\'reset\') '
                'ON CONFLICT(account_id, folder_name) DO UPDATE SET '
                'uidvalidity=excluded.uidvalidity, last_seen_uid=0, status=\'reset\'',
                (account, folder, validity, _now_utc()))

    def _save_folder_state(self, account, folder, validity, last_uid,
                           remote_count, status):
        local=self.db.execute(
            'SELECT count(DISTINCT uid) FROM origins '
            'WHERE account=? AND folder IN (?,?) AND validity=?',
            (account, folder, '"'+folder+'"', validity)).fetchone()[0]
        with self.db:
            self.db.execute(
                'INSERT INTO imap_folder_state(account_id, folder_name, uidvalidity, '
                'last_seen_uid, remote_message_count, local_message_count, '
                'last_synced_at, status) VALUES(?,?,?,?,?,?,?,?) '
                'ON CONFLICT(account_id, folder_name) DO UPDATE SET '
                'uidvalidity=excluded.uidvalidity, last_seen_uid=excluded.last_seen_uid, '
                'remote_message_count=excluded.remote_message_count, '
                'local_message_count=excluded.local_message_count, '
                'last_synced_at=excluded.last_synced_at, status=excluded.status',
                (account, folder, validity, int(last_uid or 0), remote_count,
                 local, _now_utc(), status))

    def _sync_watermark(self, account, folder, quoted, validity):
        """Highest UID already stored for this account, folder and UIDVALIDITY.

        A new UIDVALIDITY means the server renumbered the mailbox, so the
        watermark is dropped and the next run searches everything again.
        """
        row=self.db.execute(
            'SELECT MAX(CAST(uid AS INTEGER)) FROM origins '
            'WHERE account=? AND folder IN (?,?) AND validity=?',
            (account,folder,quoted,validity)).fetchone()
        return row[0] if row and row[0] is not None else None

    def _sync(self, host, user, password, folder, oauth_token=None):
        account=host+'|'+user
        progress={'last_uid':0, 'count':0}
        checkpoint=self._begin_checkpoint(account,folder)
        try:
            return self._sync_mailbox(host,user,password,folder,account,
                                      checkpoint,progress,oauth_token=oauth_token)
        except BaseException:
            # Connection, login, SELECT and UIDVALIDITY failures happen before
            # any fetch, so they must still close the checkpoint they opened.
            self._finish_checkpoint(checkpoint,status='error',
                                    last_uid=progress['last_uid'],
                                    new=progress['count'],
                                    detail='setup or fetch failed')
            raise

    def _sync_mailbox(self, host, user, password, folder, account, checkpoint,
                      progress, oauth_token=None):
        if folder.startswith('"') and folder.endswith('"'):
            folder=folder[1:-1]
        if not folder or any(c in folder for c in '\r\n\x00'):
            raise ValueError('Invalid mailbox name')
        quoted='"'+folder.replace('\\','\\\\').replace('"','\\"')+'"'
        password=normalize_password(host,password)
        from .preferences import load
        prefs=load(self.root)
        from .mail_tls import context
        with imaplib.IMAP4_SSL(host, ssl_context=context(), timeout=prefs['network_timeout']) as m:
            try:
                if oauth_token is not None:
                    # An empty token fails closed; a challenge after the first response
                    # receives an empty response as required by XOAUTH2.
                    from .oauth_local import xoauth2_bytes
                    payload=xoauth2_bytes(user,oauth_token)
                    sent = False
                    def response(_):
                        nonlocal sent
                        if sent:
                            return b''
                        sent = True
                        return payload
                    m.authenticate('XOAUTH2',response)
                else:
                    m.login(user,password)
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                raise MailAuthenticationError('IMAP authentication rejected') from None
            selected=m.select(quoted,readonly=True)
            if selected[0]!='OK': raise RuntimeError('Select failed')
            remote_count=None
            try:
                remote_count=int(selected[1][0])
            except (TypeError, ValueError, IndexError):
                remote_count=None
            resp=m.response('UIDVALIDITY')[1]
            if not resp or resp[0] is None or not resp[0].decode().isdigit(): raise RuntimeError('Missing UIDVALIDITY')
            validity=resp[0].decode()
            state=self._folder_state(account,folder)
            if state and state['uidvalidity'] not in (None,validity):
                logging.getLogger(__name__).warning(
                    'UIDVALIDITY changed for %s on %s (%s -> %s); rescanning',
                    folder,host,state['uidvalidity'],validity)
                self._reset_folder_state(account,folder,validity)
                state=None
            watermark=(state['last_seen_uid'] if state
                       else self._sync_watermark(account,folder,quoted,validity))
            # IMAP sequence numbers are unsigned 32-bit; clamp the lower bound so
            # the highest possible UID cannot produce an invalid range.
            criteria=('ALL' if not watermark
                      else f'UID {min(watermark+1, MAX_IMAP_UID)}:*')
            count=0
            last_uid=watermark or 0
            try:
                status,data=m.uid('search',None,criteria)
                if status!='OK': raise RuntimeError('Search failed')
                for uid in data[0].split():
                    try:
                        uid_value=int(uid)
                    except ValueError:
                        continue
                    if watermark and uid_value<=watermark: continue
                    origin=(account,folder,validity,uid.decode())
                    if self.db.execute('SELECT 1 FROM origins WHERE account=? AND folder IN (?,?) AND validity=? AND uid=?',(origin[0],folder,quoted,validity,uid.decode())).fetchone(): continue
                    status,parts=m.uid('fetch',uid,'(BODY.PEEK[])')
                    if status!='OK': raise RuntimeError('Fetch failed')
                    payload=[p[1] for p in parts if isinstance(p,tuple)]
                    if len(payload)!=1: raise RuntimeError('Unexpected fetch response')
                    self._ingest(payload[0],origin); count+=1
                    last_uid=max(last_uid,uid_value)
                    progress['last_uid']=last_uid
                    progress['count']=count
                    if prefs['batch_limit'] and count>=prefs['batch_limit']: break
            except BaseException:
                # Includes KeyboardInterrupt: an interrupted sync must leave a
                # resumable checkpoint rather than the previous watermark.
                self._save_folder_state(account,folder,validity,last_uid,
                                        remote_count,status='error')
                raise
            self._save_folder_state(account,folder,validity,last_uid,
                                    remote_count,status='ok')
            self._finish_checkpoint(checkpoint,status='ok',last_uid=last_uid,
                                    new=count)
            return count

def _now_utc():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


MAX_IMAP_UID = 4294967295


LIST_RE = None


class MailAuthenticationError(imaplib.IMAP4.error):
    """Authentication failed without retaining provider response text."""


def normalize_password(host, password):
    """Gmail app passwords are shown with spaces that must not be sent."""
    if host.lower() == 'imap.gmail.com':
        return ''.join(password.split())
    return password


def _unquote(value):
    """Decode an IMAP quoted string, handling \\ and \" escapes."""
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        out = []
        index = 0
        while index < len(inner):
            char = inner[index]
            if char == '\\' and index + 1 < len(inner):
                index += 1
                out.append(inner[index])
            else:
                out.append(char)
            index += 1
        return ''.join(out)
    return value


def parse_mailbox_list(lines):
    """Names of selectable mailboxes from an IMAP LIST response."""
    global LIST_RE
    if LIST_RE is None:
        import re
        LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')
    names=[]
    for raw in lines:
        if raw is None: continue
        if isinstance(raw, tuple):
            header, literal = raw
            match=LIST_RE.match(header if isinstance(header,bytes)
                                else str(header).encode())
            if not match: continue
            name=literal.decode('utf-8','replace') if isinstance(literal,bytes) else str(literal)
        else:
            match=LIST_RE.match(raw if isinstance(raw,bytes) else str(raw).encode())
            if not match: continue
            name=_unquote(match.group('name').strip())
        flags=match.group('flags').decode('utf-8','replace').lower()
        if '\\noselect' in flags or '\\nonexistent' in flags:
            continue
        if not name: continue
        names.append(name)
    return names


def capabilities():
    """Report optional capabilities so packaging omissions are visible.

    Each entry names the import name, whether it can be imported, and its
    version when available. Nothing is installed or downloaded here.
    """
    import importlib
    report = {}
    for name in ('sqlcipher3', 'pypdf', 'docx', 'keyring', 'cryptography'):
        entry = {'available': False, 'version': None}
        try:
            module = importlib.import_module(name)
        except Exception:
            report[name] = entry
            continue
        version = getattr(module, '__version__', None)
        if version is None and name == 'cryptography':
            try:
                from importlib.metadata import version as _version
                version = _version('cryptography')
            except Exception:
                version = None
        entry['available'] = True
        entry['version'] = version
        report[name] = entry
    from .documents import ocr_available
    tools = ocr_available()
    report['tesseract'] = {'available': bool(tools.get('tesseract')),
                           'version': None, 'path': tools.get('tesseract')}
    report['pdftoppm'] = {'available': bool(tools.get('pdftoppm')),
                          'version': None, 'path': tools.get('pdftoppm')}
    return {'optional_dependencies': report,
            'encryption': report['sqlcipher3']['available'],
            'document_extraction': report['pypdf']['available'] or report['docx']['available'],
            'ocr': report['tesseract']['available'],
            'pdf_page_rendering': report['pdftoppm']['available'],
            'os_credential_store': report['keyring']['available']}

def main(argv=None):
    import atexit, getpass, sys
    p=argparse.ArgumentParser(); p.add_argument('--archive',default='~/.hb-dispatch'); p.add_argument('--version',action='version',version=f'%(prog)s {__version__}'); sub=p.add_subparsers(dest='cmd',required=True)
    q=sub.add_parser('import'); q.add_argument('files',nargs='+'); q=sub.add_parser('search'); q.add_argument('query'); sub.add_parser('verify'); q=sub.add_parser('export'); q.add_argument('destination'); q.add_argument('hashes',nargs='+'); q=sub.add_parser('sync'); q.add_argument('host'); q.add_argument('user'); q.add_argument('--folder',default='INBOX'); q.add_argument('--all-folders',action='store_true'); sub.add_parser('gui'); q=sub.add_parser('facebook'); fb=q.add_subparsers(dest='fcmd',required=True); fp=fb.add_parser('preview'); fp.add_argument('paths',nargs='+'); fi=fb.add_parser('import'); fi.add_argument('paths',nargs='+'); fl=fb.add_parser('list'); fl.add_argument('--kind'); fl.add_argument('--actor'); fl.add_argument('--limit',type=int,default=100); fs=fb.add_parser('search'); fs.add_argument('query'); fs.add_argument('--limit',type=int,default=100); fb.add_parser('verify'); fb.add_parser('reindex'); q=sub.add_parser('documents'); dc=q.add_subparsers(dest='dcmd',required=True); dp=dc.add_parser('preview'); dp.add_argument('paths',nargs='+'); di=dc.add_parser('import'); di.add_argument('paths',nargs='+'); q=sub.add_parser('summarize'); su=q.add_subparsers(dest='scmd',required=True); sr=su.add_parser('run'); sr.add_argument('hashes',nargs='*'); sr.add_argument('--all',action='store_true'); sr.add_argument('--type',choices=('message','thread'),default='message'); sr.add_argument('--model'); sr.add_argument('--prompt-version'); sr.add_argument('--force',action='store_true'); sl=su.add_parser('list'); sl.add_argument('hash'); sd=su.add_parser('delete'); sd.add_argument('hash'); sd.add_argument('--type'); sd.add_argument('--model'); sd.add_argument('--prompt-version'); q=sub.add_parser('search-all'); q.add_argument('query'); q.add_argument('--limit',type=int,default=100); q.add_argument('--sources',default='email,facebook,document'); sub.add_parser('serve'); sub.add_parser('health'); sub.add_parser('capabilities'); sub.add_parser('imap-presets'); q=sub.add_parser('timeline'); q.add_argument('--limit',type=int,default=100); q.add_argument('--cursor'); q.add_argument('--order',choices=('asc','desc'),default='desc'); q.add_argument('--sources',default='email,facebook,document'); q.add_argument('--sender'); q=sub.add_parser('thread'); q.add_argument('record'); q.add_argument('--json',action='store_true'); q.add_argument('--context',action='store_true'); q.add_argument('--window-days',type=int,default=30); q=sub.add_parser('embeddings'); em=q.add_subparsers(dest='emcmd',required=True); eb=em.add_parser('build'); eb.add_argument('--limit',type=int,default=1000); eb.add_argument('--model'); es=em.add_parser('search'); es.add_argument('query'); es.add_argument('--limit',type=int,default=20); es.add_argument('--model'); em.add_parser('status'); q=sub.add_parser('mcp-serve'); q.add_argument('--audit-log'); q.add_argument('--collection',action='append',default=[]); q.add_argument('--dossier',action='append',type=int,default=[]); q=sub.add_parser('consolidate'); cn=q.add_subparsers(dest='cncmd',required=True); cni=cn.add_parser('inspect'); cni.add_argument('sources',nargs='+'); cnp=cn.add_parser('preview'); cnp.add_argument('sources',nargs='+'); cnp.add_argument('--out'); cne=cn.add_parser('execute'); cne.add_argument('sources',nargs='+'); cne.add_argument('--out',required=True); cne.add_argument('--encrypt',action='store_true'); cne.add_argument('--yes',action='store_true'); q=sub.add_parser('derived'); dv=q.add_subparsers(dest='dvcmd',required=True); dvl=dv.add_parser('list'); dvl.add_argument('--limit',type=int,default=50); dvs=dv.add_parser('show'); dvs.add_argument('research_id',type=int); dvc=dv.add_parser('correct'); dvc.add_argument('research_id',type=int); dvc.add_argument('text'); dvd=dv.add_parser('delete'); dvd.add_argument('research_id',type=int); dve=dv.add_parser('export'); dve.add_argument('research_id',type=int); dve.add_argument('--out'); dcu=dv.add_parser('save'); dcu.add_argument('question'); dcu.add_argument('analysis_file'); dcu.add_argument('--model',default=''); dcu.add_argument('--provider',default=''); q=sub.add_parser('themes'); th=q.add_subparsers(dest='thcmd',required=True); ths=th.add_parser('scan'); ths.add_argument('query'); ths.add_argument('--sources',default='email,facebook,document'); ths.add_argument('--limit',type=int,default=500); ths.add_argument('--after'); ths.add_argument('--before'); q=sub.add_parser('chronology'); q.add_argument('--after'); q.add_argument('--before'); q.add_argument('--sources',default='email,facebook,document'); q.add_argument('--limit',type=int,default=200); q.add_argument('--order',choices=('asc','desc'),default='asc'); q=sub.add_parser('intake'); it=q.add_subparsers(dest='icmd',required=True); its=it.add_parser('survey'); its.add_argument('paths',nargs='+'); its.add_argument('--mode',choices=('Preserve','Reference')); itr=it.add_parser('run'); itr.add_argument('paths',nargs='+'); itr.add_argument('--mode',choices=('Preserve','Reference')); q=sub.add_parser('keychain'); kc=q.add_subparsers(dest='kcmd',required=True); kc.add_parser('status'); kr=kc.add_parser('remember'); kr.add_argument('--yes',action='store_true'); kc.add_parser('forget'); q=sub.add_parser('change-password'); q=sub.add_parser('objects'); oc=q.add_subparsers(dest='ocmd',required=True); oc.add_parser('status'); oc.add_parser('audit'); ov=oc.add_parser('verify'); ov.add_argument('object_id'); ov.add_argument('--record',action='store_true'); orr=oc.add_parser('recover'); orr.add_argument('--dry-run',action='store_true'); orr.add_argument('--prune-orphans',action='store_true'); oi=oc.add_parser('ingest'); oi.add_argument('paths',nargs='+'); oi.add_argument('--kind',default='other',choices=('email','attachment','document','media','export','calendar','contacts','log','other')); oi.add_argument('--origin',default='cli'); oe=oc.add_parser('estimate'); oe.add_argument('paths',nargs='+'); oe.add_argument('--shallow',action='store_true'); ox=oc.add_parser('export'); ox.add_argument('object_id'); ox.add_argument('destination'); ol=oc.add_parser('list'); ol.add_argument('--limit',type=int,default=50); oa=oc.add_parser('attachments'); oa.add_argument('hash');  q=sub.add_parser('import-auto'); q.add_argument('path'); q.add_argument('--preview',action='store_true'); q.add_argument('--only',choices=('ics','vcf','log')); q=sub.add_parser('dossier'); dz=q.add_subparsers(dest='dzcmd',required=True); dz.add_parser('list'); dg=dz.add_parser('show'); dg.add_argument('dossier_id',type=int); dn=dz.add_parser('create'); dn.add_argument('name'); dn.add_argument('--workspace',default='General'); dn.add_argument('--summary',default=''); dd=dz.add_parser('summary'); dd.add_argument('dossier_id',type=int); dd.add_argument('text'); da=dz.add_parser('add'); da.add_argument('dossier_id',type=int); da.add_argument('record_id'); da.add_argument('--source',default='email',choices=('email','facebook','document','journal')); da.add_argument('--quote',default=''); da.add_argument('--note',default=''); da.add_argument('--tags',default=''); du=dz.add_parser('update'); du.add_argument('item_id',type=int); du.add_argument('--quote'); du.add_argument('--note'); du.add_argument('--tags'); dr=dz.add_parser('remove'); dr.add_argument('item_id',type=int); dm=dz.add_parser('move'); dm.add_argument('item_id',type=int); dm.add_argument('position',type=int); de=dz.add_parser('export'); de.add_argument('dossier_id',type=int); de.add_argument('--out',required=True); dv=dz.add_parser('verify'); dv.add_argument('directory'); q=sub.add_parser('entities'); ec=q.add_subparsers(dest='ecmd',required=True); ec.add_parser('build'); el=ec.add_parser('list'); el.add_argument('--limit',type=int,default=50); ea=ec.add_parser('aliases'); ea.add_argument('entity_id',type=int); em=ec.add_parser('merge'); em.add_argument('keep',type=int); em.add_argument('merge',type=int); ev=ec.add_parser('verify'); ev.add_argument('alias_id',type=int); es=ec.add_parser('split'); es.add_argument('alias_id',type=int); es.add_argument('name'); et=ec.add_parser('timeline'); et.add_argument('entity_id',type=int); et.add_argument('--limit',type=int,default=50); q=sub.add_parser('oauth-login'); q.add_argument('provider'); q.add_argument('user'); q.add_argument('--client-id',required=True); q=sub.add_parser('mbox'); mc=q.add_subparsers(dest='mcmd',required=True); mp=mc.add_parser('preview'); mp.add_argument('path'); mi=mc.add_parser('import'); mi.add_argument('path'); me=mc.add_parser('export'); me.add_argument('destination'); me.add_argument('--hash',action='append',default=[]); me.add_argument('--account'); sub.add_parser('reindex'); sub.add_parser('recover-orphans'); q=sub.add_parser('import-history'); q.add_argument('--limit',type=int,default=50); q=sub.add_parser('backup'); q.add_argument('destination'); q=sub.add_parser('verify-backup'); q.add_argument('snapshot'); q=sub.add_parser('restore'); q.add_argument('snapshot'); q=sub.add_parser('schedule'); q.add_argument('args',nargs=argparse.REMAINDER); q=sub.add_parser('migrate'); q.add_argument('--dry-run',action='store_true'); q.add_argument('--no-snapshot',action='store_true')
    sub.add_parser('init-encrypted'); sub.add_parser('encryption-status')
    q=sub.add_parser('migrate-encrypted'); q.add_argument('--destination',required=True); q.add_argument('--backup',required=True)
    a=p.parse_args(argv)
    if a.cmd=='oauth-login':
        from .oauth_local import OAuthError, login, store_refresh_token
        try:
            tokens=login(a.provider,a.client_id)
            stored=False
            if tokens.get('refresh_token'):
                store_refresh_token(a.user,tokens['refresh_token']); stored=True
            print(json.dumps({'provider':tokens.get('provider'),
                              'stored_refresh_token':stored},indent=2)); return 0
        except OAuthError as exc:
            print(f'oauth-login: {exc}',file=sys.stderr); return 1
    if a.cmd=='imap-presets':
        # Reference data: no archive is opened, unlocked or created.
        from .imap_profiles import list_presets
        print(json.dumps(list_presets(),indent=2)); return 0
    from . import encryption
    from .db import EncryptionUnavailable, session_key
    root=Path(a.archive).expanduser().resolve()
    if a.cmd=='init-encrypted':
        password=getpass.getpass('New archive password: ')
        confirm=getpass.getpass('Confirm password: ')
        if password!=confirm:
            print('init-encrypted: passwords do not match',file=sys.stderr); return 1
        try: result=encryption.create(root,password)
        except (encryption.EncryptionError,EncryptionUnavailable,OSError) as exc:
            print(f'init-encrypted: {exc}',file=sys.stderr); return 1
        print(json.dumps(result,indent=2)); return 0
    if a.cmd=='encryption-status':
        print(json.dumps(encryption.status(root),indent=2)); return 0
    if a.cmd=='migrate-encrypted':
        from . import migration
        password=getpass.getpass('New encrypted archive password: ')
        confirm=getpass.getpass('Confirm password: ')
        if password!=confirm:
            print('migrate-encrypted: passwords do not match',file=sys.stderr); return 1
        try:
            result=migration.migrate(root,a.destination,a.backup,password)
        except (migration.MigrationError,encryption.EncryptionError,
                EncryptionUnavailable,OSError,ValueError) as exc:
            print(f'migrate-encrypted: {exc}',file=sys.stderr); return 1
        print(json.dumps(result,indent=2))
        print(result['warning'],file=sys.stderr)
        return 0
    if a.cmd=='consolidate':
        from . import consolidate as consolidate_module
        sources=[Path(s).expanduser() for s in a.sources]
        passwords={}
        for source in sources:
            if (source/'.hb-encryption.json').is_file():
                passwords[str(source)]=getpass.getpass(
                    f'Password for {source.name}: ')
        try:
            if a.cncmd=='inspect':
                print(json.dumps(consolidate_module.inspect(sources,passwords),indent=2))
                return 0
            free=None
            if a.out:
                target=Path(a.out).expanduser()
                probe=target if target.exists() else target.parent
                try: free=shutil.disk_usage(str(probe)).free
                except OSError: free=None
            if a.cncmd=='execute':
                if not a.out:
                    print('consolidate execute: --out is required',file=sys.stderr); return 1
                destination=Path(a.out).expanduser()
                probe=destination if destination.exists() else destination.parent
                try: free=shutil.disk_usage(str(probe)).free
                except OSError: free=None
                password=None
                if a.encrypt:
                    password=getpass.getpass('New password for the consolidated archive: ')
                    if password!=getpass.getpass('Confirm new password: '):
                        print('consolidate execute: passwords do not match',file=sys.stderr); return 1
                plan=consolidate_module.preview(sources,destination,passwords,free_bytes=free)
                shown={key:plan[key] for key in ('messages','objects','estimated_bytes',
                                                 'free_bytes','sufficient','collisions',
                                                 'problems')}
                print(json.dumps(shown,indent=2))
                if plan['problems']:
                    print('consolidate execute: sources are not ready; nothing was written',
                          file=sys.stderr); return 1
                if not a.yes:
                    answer=input('Write a new consolidated archive to '+str(destination)+
                                 '? This never modifies a source. [y/N] ').strip().lower()
                    if answer not in ('y','yes'):
                        print('consolidate execute: not approved; nothing was written',
                              file=sys.stderr); return 1
                def consolidation_progress(stage,source,counts):
                    print(f'{stage} {Path(source).name}: '
                          f'{json.dumps(counts,sort_keys=True)}',file=sys.stderr)
                report=consolidate_module.execute(
                    sources,destination,approve=lambda plan: True,passwords=passwords,
                    encrypt=a.encrypt,password=password,free_bytes=free,
                    progress=consolidation_progress)
                print(json.dumps(report,indent=2))
                return 0 if report['ok'] else 2
            plan=consolidate_module.preview(sources,a.out,passwords,free_bytes=free)
            print(json.dumps(plan,indent=2))
            return 0
        except consolidate_module.ConsolidationError as exc:
            print(f'consolidate: {exc}',file=sys.stderr); return 1
    if a.cmd=='derived':
        from . import derived as derived_module
        from .research import Research
        research=Research(Archive(root))
        try:
            if a.dvcmd=='list':
                print(json.dumps(derived_module.list_derived(research.db,a.limit),indent=2)); return 0
            if a.dvcmd=='show':
                print(json.dumps(derived_module.get(research.db,a.research_id),indent=2)); return 0
            if a.dvcmd=='correct':
                print(json.dumps(derived_module.add_correction(research.db,a.research_id,a.text),indent=2)); return 0
            if a.dvcmd=='delete':
                print(json.dumps(derived_module.delete(research.db,a.research_id),indent=2)); return 0
            if a.dvcmd=='export':
                record=derived_module.get(research.db,a.research_id)
                text=derived_module.export_markdown(record)
                if a.out:
                    Path(a.out).expanduser().write_text(text,encoding='utf-8')
                    print(json.dumps({'exported':str(Path(a.out).expanduser())},indent=2))
                else:
                    print(text)
                return 0
            body=Path(a.analysis_file).expanduser().read_text(encoding='utf-8')
            record=derived_module.save(research.db,a.question,body,model_name=a.model,
                                       provider=a.provider)
        except derived_module.DerivedError as exc:
            print(f'derived: {exc}',file=sys.stderr); return 1
        finally:
            research.close()
        print(json.dumps(record,indent=2)); return 0
    if a.cmd=='themes':
        from . import themes as themes_module
        try:
            report=themes_module.scan(root,a.query,
                                      sources=tuple(s for s in a.sources.split(',') if s),
                                      limit=a.limit,after=a.after,before=a.before)
        except themes_module.ThemeError as exc:
            print(f'themes: {exc}',file=sys.stderr); return 1
        print(json.dumps(report,indent=2)); return 0
    if a.cmd=='chronology':
        from . import derived as derived_module
        try:
            report=derived_module.chronology(root,after=a.after,before=a.before,
                                             sources=tuple(s for s in a.sources.split(',') if s),
                                             limit=a.limit,order=a.order)
        except derived_module.DerivedError as exc:
            print(f'chronology: {exc}',file=sys.stderr); return 1
        print(json.dumps(report,indent=2)); return 0
    if a.cmd=='intake':
        from . import intake as intake_module
        paths=[str(Path(p).expanduser()) for p in a.paths]
        try:
            if a.icmd=='survey':
                print(json.dumps(intake_module.survey(paths,root,a.mode),indent=2)); return 0
            report=intake_module.run(paths,root,storage_mode=a.mode)
        except intake_module.IntakeError as exc:
            print(f'intake: {exc}',file=sys.stderr); return 1
        print(json.dumps(report,indent=2))
        return 0 if report['status']=='ok' else 2
    if a.cmd=='keychain':
        from . import keyring_unlock
        if a.kcmd=='status':
            print(json.dumps(keyring_unlock.status(root),indent=2)); return 0
        if a.kcmd=='forget':
            try:
                print(json.dumps(keyring_unlock.forget(root),indent=2))
            except keyring_unlock.oskeyring.Unavailable as exc:
                print(f'keychain: {exc}',file=sys.stderr); return 1
            return 0
        if not a.yes:
            print('keychain: storing the archive password lets this archive open '
                  'without typing it, for as long as you stay logged in to this '
                  'computer. Re-run with --yes if you accept that.',file=sys.stderr)
            return 1
        password=getpass.getpass('Archive password to remember: ')
        if password!=getpass.getpass('Confirm password: '):
            print('keychain: the passwords do not match',file=sys.stderr); return 1
        try:
            encryption.unlock(root,password)
            print(json.dumps(keyring_unlock.remember(root,password,consent=True),indent=2))
        except (encryption.EncryptionError,keyring_unlock.oskeyring.Unavailable) as exc:
            print(f'keychain: {exc}',file=sys.stderr); return 1
        return 0
    if a.cmd=='change-password':
        from . import keyring_unlock
        if not encryption.is_encrypted_archive(root):
            print('change-password: this archive is not encrypted',file=sys.stderr); return 1
        old=getpass.getpass('Current archive password: ')
        new=getpass.getpass('New archive password: ')
        confirm=getpass.getpass('Confirm new password: ')
        if new!=confirm:
            print('change-password: the new passwords do not match',file=sys.stderr); return 1
        try:
            encryption.change_password(root,old,new)
            stored=keyring_unlock.rotate(root,new)
            # Prove the new password opens the archive before telling the user
            # it worked; the report is read back from disk, never from the
            # password-bearing call.
            encryption.lock(root)
            encryption.unlock(root,new)
            verified=encryption.status(root)
            remembered=stored['stored']
        except encryption.EncryptionError as exc:
            print(f'change-password: {exc}',file=sys.stderr); return 1
        print(json.dumps({'archive':str(root),
                          'encrypted':verified['encrypted'],
                          'descriptor_version':verified['descriptor_version'],
                          'content_key_available':verified['content_key_available'],
                          'keychain_updated':remembered},indent=2))
        return 0
    # Scheduled jobs handle explicit opt-in Keychain unlock inside the scheduler;
    # never route them through the interactive password prompt.
    if a.cmd=='schedule' and next((arg for arg in a.args if arg != '--allow-insecure-credential-fallback'), None) in ('tick','run'):
        from . import schedule
        schedule.main(['--archive',str(root),*a.args])
        return 0
    if a.cmd not in ('serve','verify-backup','restore') and encryption.is_encrypted_archive(root):
        from . import keyring_unlock
        # A remembered password is used first; typing one is the fallback, not
        # the default, once the user has opted in.
        try:
            try: remembered=keyring_unlock.stored_password(root)
            except keyring_unlock.oskeyring.Unavailable: remembered=None
            encryption.unlock(root,remembered if remembered else getpass.getpass('Archive password: '))
        except (encryption.EncryptionError,EncryptionUnavailable) as exc:
            print(f'unlock: {exc}',file=sys.stderr); return 1
    if a.cmd=='migrate':
        from .migrations import report
        print(json.dumps(report(Path(a.archive).expanduser().resolve(),a.dry_run,not a.no_snapshot),indent=2))
        return 0
    if a.cmd in ('backup','verify-backup','restore'):
        from . import backup
        backup_key=None; snapshot_root=None
        try:
            if a.cmd in ('verify-backup','restore'):
                snapshot_root=Path(a.snapshot).expanduser().resolve()
                if encryption.is_encrypted_archive(snapshot_root):
                    try: encryption.unlock(snapshot_root,getpass.getpass('Backup password: '))
                    except (encryption.EncryptionError,EncryptionUnavailable) as exc:
                        print(f'{a.cmd}: {exc}',file=sys.stderr); return 1
                    backup_key=session_key(snapshot_root)
            if a.cmd=='backup': result=backup.backup(a.archive,a.destination)
            elif a.cmd=='verify-backup':
                result=backup.validate_snapshot(snapshot_root,key=backup_key)
            else:
                result=backup.restore(snapshot_root,a.archive,key=backup_key)
        except (ValueError,FileExistsError,OSError,sqlite3.Error) as exc:
            print(f'{a.cmd}: {exc}',file=sys.stderr); return 1
        finally:
            if snapshot_root is not None:
                encryption.lock(snapshot_root)
        print(json.dumps(result))
        if result.get('warning'): print(result['warning'],file=sys.stderr)
        return 0
    if a.cmd=='serve' and encryption.is_encrypted_archive(root):
        from .ipc import IPCServer
        IPCServer(root).serve()
        return 0
    if a.cmd=='serve' and not (root/'archive.sqlite3').is_file():
        # The desktop asks for archive_status before creating anything. Do not
        # instantiate Archive here, because that would silently create the
        # hidden default archive on first launch.
        from .ipc import IPCServer
        IPCServer(root).serve()
        return 0
    if a.cmd=='mcp-serve' and not (root/'archive.sqlite3').is_file():
        # The MCP server is read-only: it must never create or migrate an
        # archive, so a missing database is an error rather than a new folder.
        print('mcp-serve: no archive.sqlite3 in that folder',file=sys.stderr)
        return 1
    ar=Archive(a.archive)
    atexit.register(ar.db.close)
    if a.cmd=='import':
        def progress(done,total,path,status): print(f'[{done}/{total}] {path} {status}',file=sys.stderr)
        result=ar.import_files(a.files,progress=progress)
        for h in result['hashes']: print(h)
        if result['errors']: print(json.dumps(result['errors'],indent=2),file=sys.stderr)
        return int(bool(result['errors']) or result['cancelled'])
    elif a.cmd=='import-history':
        keys=('id','source','source_key','started_at','finished_at','status','files_seen',
              'records_seen','records_new','records_existing','records_failed','detail')
        print(json.dumps([dict(zip(keys,row)) for row in ar.import_history(a.limit)],indent=2))
    elif a.cmd=='reindex': print(ar.reindex())
    elif a.cmd=='recover-orphans': print(json.dumps(ar.recover_orphans()))
    elif a.cmd=='mbox':
        from . import mbox as mbox_module
        try:
            if a.mcmd=='preview':
                print(json.dumps(mbox_module.preview(a.path),indent=2)); return 0
            if a.mcmd=='export':
                exported=mbox_module.export_mbox(ar,a.destination,
                                                 hashes=a.hash or None,
                                                 account=a.account)
                print(json.dumps(exported,indent=2))
                print('WARNING: an exported MBOX file contains plaintext message '
                      'content and is not protected by database encryption.',
                      file=sys.stderr)
                return 0 if not exported['skipped'] and not exported['cancelled'] else 1
            def _report(done, imported, existing, failed):
                print(f'mbox: message {done} imported={imported} '
                      f'existing={existing} failed={failed}', file=sys.stderr)
            result=mbox_module.import_mbox(ar,a.path,progress=_report)
        except mbox_module.MboxError as exc:
            print(f'mbox: {exc}',file=sys.stderr); return 1
        print(json.dumps(result,indent=2))
        return 0 if not result['failed'] else 1
    elif a.cmd=='embeddings':
        from . import embeddings as embedding_module
        from .preferences import load as load_prefs
        prefs=load_prefs(ar.root)
        client=embedding_module.OllamaEmbeddings(
            prefs.get('ai_endpoint','http://localhost:11434'),
            a.model or prefs.get('ai_embedding_model','nomic-embed-text'))
        try:
            if a.emcmd=='status':
                print(json.dumps({'table': embedding_module.table_available(ar.root),
                                  'endpoint': client.endpoint, 'model': client.model}, indent=2)); return 0
            if a.emcmd=='search':
                print(json.dumps(embedding_module.search(ar.root,client,a.query,a.limit),indent=2)); return 0
            rows=ar.db.execute(
                'SELECT hash, COALESCE(subject,\'\'), COALESCE(body,\'\') FROM messages '
                'ORDER BY sort_ts IS NULL, sort_ts DESC LIMIT ?',(max(1,a.limit),)).fetchall()
            records=[(digest,'email',(subject+'. '+body)[:4000]) for digest,subject,body in rows]
            print(json.dumps(embedding_module.store(ar.root,client,records,a.model),indent=2)); return 0
        except embedding_module.EmbeddingUnavailable as exc:
            print(f'embeddings: {exc}',file=sys.stderr); return 1
    elif a.cmd=='objects':
        from . import objects as object_module
        from .encryption import objects_codec
        try:
            store=object_module.ObjectStore(ar.root,codec=objects_codec(ar.root))
        except object_module.ObjectLocked as exc:
            print(f'objects: {exc}',file=sys.stderr); return 1
        try:
            if a.ocmd=='status':
                print(json.dumps(store.status(),indent=2)); return 0
            if a.ocmd=='audit':
                report=store.audit()
                print(json.dumps(report,indent=2))
                return 0 if not (report['missing'] or report['corrupt'] or report['orphaned']) else 1
            if a.ocmd=='verify':
                result=store.verify(a.object_id,record=a.record)
                print(json.dumps(result,indent=2)); return 0 if result['ok'] else 1
            if a.ocmd=='recover':
                print(json.dumps(store.recover(dry_run=a.dry_run,
                                               prune_orphans=a.prune_orphans),indent=2)); return 0
            if a.ocmd=='ingest':
                out=[]
                for path in a.paths:
                    out.append(store.put_path(path,kind=a.kind,origin=a.origin))
                print(json.dumps(out,indent=2)); return 0
            if a.ocmd=='estimate':
                print(json.dumps(store.estimate(a.paths,deep=not a.shallow),indent=2)); return 0
            if a.ocmd=='export':
                print(json.dumps(store.export(a.object_id,a.destination),indent=2)); return 0
            if a.ocmd=='attachments':
                from . import preserve as preserve_module
                print(json.dumps(preserve_module.attachments_for(ar.root,a.hash),
                                 indent=2)); return 0
            if a.ocmd=='list':
                rows=store.db.execute(
                    'SELECT b.object_id,b.size,b.mime,b.codec,count(s.id) '
                    'FROM objects b LEFT JOIN object_sources s ON s.object_id=b.object_id '
                    'GROUP BY b.object_id ORDER BY b.created_at DESC LIMIT ?',
                    (max(1,a.limit),)).fetchall()
                print(json.dumps([{'object_id':r[0],'size':r[1],'mime':r[2],
                                   'codec':r[3],'references':r[4]} for r in rows],indent=2))
                return 0
        except (object_module.ObjectError, OSError) as exc:
            print(f'objects: {exc}',file=sys.stderr); return 1
        finally:
            store.close()
    elif a.cmd=='mcp-serve':
        from . import mcp_server
        if not (ar.root/'archive.sqlite3').is_file():
            print('mcp-serve: no archive.sqlite3 in that folder',file=sys.stderr)
            return 1
        return mcp_server.run(ar.root, a.audit_log, a.collection, a.dossier)
    elif a.cmd=='import-auto':
        from . import importers as importers_module
        chosen=importers_module.builtin_importers()
        if a.only:
            chosen=[importer for importer in chosen if importer.name==a.only]
        ctx=importers_module.ArchiveContext(ar.root)
        result=importers_module.auto_import(a.path,ctx,chosen,dry_run=a.preview)
        print(json.dumps(result,indent=2))
        return 0 if not any(entry.get('errors') for entry in result['reports']) else 1
    elif a.cmd=='dossier':
        from . import dossier as dossier_module
        from .research import Research
        research=Research(ar)
        try:
            if a.dzcmd=='list':
                print(json.dumps(dossier_module.list_dossiers(research.db),indent=2)); return 0
            if a.dzcmd=='show':
                print(json.dumps(dossier_module.get(research.db,a.dossier_id),indent=2)); return 0
            if a.dzcmd=='create':
                print(json.dumps(dossier_module.create(research.db,a.name,a.workspace,a.summary),indent=2)); return 0
            if a.dzcmd=='summary':
                print(json.dumps(dossier_module.set_summary(research.db,a.dossier_id,a.text),indent=2)); return 0
            if a.dzcmd=='add':
                print(json.dumps(dossier_module.add_item(research.db,a.dossier_id,a.source,a.record_id,a.quote,a.note,a.tags),indent=2)); return 0
            if a.dzcmd=='update':
                print(json.dumps(dossier_module.update_item(research.db,a.item_id,a.quote,a.note,a.tags),indent=2)); return 0
            if a.dzcmd=='remove':
                dossier_module.remove_item(research.db,a.item_id); print('removed',a.item_id); return 0
            if a.dzcmd=='move':
                print(json.dumps(dossier_module.move_item(research.db,a.item_id,a.position),indent=2)); return 0
            if a.dzcmd=='export':
                print(json.dumps(dossier_module.export(research.db,a.dossier_id,ar.root,a.out),indent=2)); return 0
            if a.dzcmd=='verify':
                print(json.dumps(dossier_module.verify_manifest(a.directory),indent=2)); return 0
        except ValueError as exc:
            print(f'dossier: {exc}',file=sys.stderr); return 1
        finally:
            research.close()
    elif a.cmd=='entities':
        from . import entities as entity_module
        from .dispatch import Archive as _Archive  # noqa: F401  (self)
        try:
            if a.ecmd=='build':
                print(json.dumps(ar.entities_build(),indent=2)); return 0
            if a.ecmd=='list':
                print(json.dumps(entity_module.list_entities(ar.db,a.limit),indent=2)); return 0
            if a.ecmd=='aliases':
                print(json.dumps(entity_module.aliases(ar.db,a.entity_id),indent=2)); return 0
            if a.ecmd=='merge':
                print(json.dumps(entity_module.merge(ar.db,a.keep,a.merge),indent=2)); return 0
            if a.ecmd=='verify':
                entity_module.verify_alias(ar.db,a.alias_id); print('verified',a.alias_id); return 0
            if a.ecmd=='split':
                print(entity_module.split_alias(ar.db,a.alias_id,a.name)); return 0
            if a.ecmd=='timeline':
                print(json.dumps(entity_module.timeline(ar.db,a.entity_id,a.limit),indent=2)); return 0
        except ValueError as exc:
            print(f'entities: {exc}',file=sys.stderr); return 1
    elif a.cmd=='timeline':
        from .unified import timeline_page
        chosen=[x.strip() for x in a.sources.split(',') if x.strip()]
        try:
            page=timeline_page(ar.root,a.cursor,a.limit,a.order,tuple(chosen),a.sender)
        except ValueError as exc:
            print(f'timeline: {exc}',file=sys.stderr); return 1
        print(json.dumps(page,indent=2)); return 0
    elif a.cmd=='thread':
        from . import threads as thread_module
        try:
            result=thread_module.context(ar.db,ar.root,a.record,a.window_days) if a.context else thread_module.tree(ar.db,a.record,a.window_days,ar.raw)
        except ValueError as exc:
            print(f'thread: {exc}',file=sys.stderr); return 1
        if a.json:
            print(json.dumps(result,indent=2))
        else:
            print(thread_module.render_text(result['thread'] if a.context else result))
            for entry in (result.get('related') or []):
                print(f"  ~ {entry['date']} {entry['source']} {entry['title']}")
            print(json.dumps((result['thread'] if a.context else result)['link_types']))
        return 0
    elif a.cmd=='capabilities':
        print(json.dumps(capabilities(),indent=2)); return 0
    elif a.cmd=='health':
        diagnosis=ar.health(); print(json.dumps(diagnosis,indent=2))
        catalog=diagnosis.get('catalog') or {}
        return int(not diagnosis['sqlite_ok'] or any(diagnosis[k] for k in ('foreign_key_errors','index_missing','index_extra','index_duplicate_rows','raw_missing','raw_unindexed','raw_invalid')) or (catalog.get('available') and not catalog['consistent']))
    elif a.cmd=='search': print(json.dumps(ar.find(a.query),indent=2))
    elif a.cmd=='search-all':
        from .unified import search_unified
        sources=tuple(x.strip() for x in a.sources.split(',') if x.strip()) or ('email','facebook')
        print(json.dumps(search_unified(ar.root,a.query,a.limit,sources),indent=2))
    elif a.cmd=='verify':
        bad=ar.verify(); print(json.dumps(bad)); return int(bool(bad))
    elif a.cmd=='facebook':
        from .facebook import preview, import_files
        if a.fcmd=='preview': print(json.dumps(preview(a.paths,ar.root),indent=2))
        elif a.fcmd=='import': print(json.dumps(import_files(a.paths,ar.root),indent=2))
        elif a.fcmd=='verify':
            from .catalog import catalog_health
            report=catalog_health(ar.root); print(json.dumps(report,indent=2))
            return int(report.get('available') and not report['consistent'])
        elif a.fcmd=='reindex':
            from .catalog import Catalog
            c=Catalog(ar.root)
            try: indexed=c.reindex()
            finally: c.close()
            print(json.dumps({'records_reindexed':indexed}))
        else:
            from .catalog import Catalog
            c=Catalog(ar.root)
            try:
                rows=c.list_records('facebook',a.kind,a.actor,a.limit) if a.fcmd=='list' else c.search_records(a.query,'facebook',a.limit)
            finally:
                c.close()
            print(json.dumps([dict(zip(('record_id','source_key','record_kind','actor','occurred_at','body'),r)) for r in rows],indent=2))
    elif a.cmd=='documents':
        from .documents import preview, import_files
        if a.dcmd=='preview': print(json.dumps(preview(a.paths),indent=2))
        else: print(json.dumps(import_files(a.paths,ar.root),indent=2))
    elif a.cmd=='summarize':
        from .summarize import Summarizer, OllamaError
        s=Summarizer(ar.root)
        try:
            if a.scmd=='run':
                if not s.enabled(): print('summarize: AI is disabled; set ai.enabled and ai.backend=ollama in preferences', file=sys.stderr); return 1
                def progress(done,total,digest,status): print(f'[{done}/{total}] {digest[:12]} {status}', file=sys.stderr)
                try:
                    if a.all:
                        result=s.summarize_all(a.type, model=a.model, prompt_version=a.prompt_version, force=a.force, progress=progress)
                    else:
                        if not a.hashes: print('summarize: specify message hashes or --all', file=sys.stderr); return 2
                        result=s.summarize_batch(a.hashes, a.type, model=a.model, prompt_version=a.prompt_version, force=a.force, progress=progress)
                except OllamaError as e:
                    print(f'summarize: Ollama error: {e} (is Ollama running at {s.prefs["ai_endpoint"]}?)', file=sys.stderr); return 2
                print(json.dumps(result,indent=2))
            elif a.scmd=='list': print(json.dumps(s.list_summaries(a.hash),indent=2))
            elif a.scmd=='delete': print(json.dumps(s.delete(a.hash, a.type, a.model, a.prompt_version),indent=2))
        finally:
            s.close()
    elif a.cmd=='export':
        print('export: exported messages and evidence are plaintext',file=sys.stderr)
        ar.export(a.hashes,a.destination)
    elif a.cmd=='sync':
        password=getpass.getpass()
        if a.all_folders:
            report=ar.sync_mailboxes(a.host,a.user,password)
            print(json.dumps(report,indent=2))
            return 0 if not report['failed'] else 1
        else:
            print(ar.sync(a.host,a.user,password,a.folder))
    elif a.cmd=='serve':
        from .ipc import IPCServer
        IPCServer(ar.root).serve()
    elif a.cmd=='schedule':
        from . import schedule
        schedule.main(['--archive',str(ar.root),*a.args])
    elif a.cmd=='gui':
        from .tk.app import launch
        launch(ar)
    return 0
if __name__=='__main__': raise SystemExit(main())
