"""Markdown revision storage, validation, and FTS5 index with zero external dependencies."""
from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import unicodedata
import uuid

from .filesystem import BankFiles
from .passages import CHUNK_VERSION, chunks, has_phrase


KINDS = {'fact', 'preference', 'inference', 'state', 'decision', 'event', 'reference'}
BASES = {'explicit', 'observed', 'reported', 'inferred', 'legacy'}
STATUSES = {'active', 'historical', 'retracted', 'disputed'}
STOPWORDS = set('apa apakah aku kamu saya yang dan dengan untuk dari ini itu di ke '
                'ada bagaimana gimana dong tolong tentang masih sudah belum sekarang cara seperti '
                'the a an is are what how my me of for to do does please'.split())
UNSET = object()
WORD_RE = re.compile(r'[^\W_]+')
URI_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*:')
_SCOPE_STRIP_PREFIXES = ('project:', 'projects:', 'projects/')
_SCOPE_NS_PREFIXES = ('desktop:', 'environment:', 'device:', 'course:')
_GENERIC_SCOPE_PARTS = frozenset({'home', 'users', 'documents', 'projects', 'research', 'tmp', 'var', 'local'})
REVISE_SHRINK_MIN_CHARS = 200
REVISE_SHRINK_MIN_RATIO = 0.5


def _project_alias_map(root: Path | None = None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if os.environ.get('MYSELF_IGNORE_LOCAL_TOOLS', '').strip().casefold() in ('1', 'true', 'yes'):
        return mapping
    from .tools_catalog import load_catalog
    _, _, raw_projects = load_catalog(root)
    if not isinstance(raw_projects, dict):
        return mapping
    counts: dict[str, list[str]] = {}
    for pkey, entry in raw_projects.items():
        if not isinstance(entry, dict):
            continue
        canonical = str(entry.get('key') or pkey).strip().casefold()
        if not canonical:
            continue
        tokens = [canonical, *(entry.get('aliases') or ()), *(entry.get('scope_aliases') or ())]
        repo_path = entry.get('repo_path')
        if isinstance(repo_path, str) and repo_path.strip():
            raw_repo = repo_path.strip()
            repo_name = Path(raw_repo).name
            if repo_name and repo_name.casefold() not in _GENERIC_SCOPE_PARTS:
                tokens.append(repo_name)
            if raw_repo.startswith(('/', '~/')):
                norm_repo = os.path.normpath(raw_repo).casefold()
                if norm_repo and norm_repo != '/':
                    counts.setdefault(norm_repo, []).append(canonical)
                if raw_repo.startswith('~/'):
                    exp_repo = os.path.normpath(os.path.expanduser(raw_repo)).casefold()
                    if exp_repo and exp_repo != '/':
                        counts.setdefault(exp_repo, []).append(canonical)
        for tok in tokens:
            t_cf = str(tok).strip().casefold()
            if not t_cf:
                continue
            for variant in {
                t_cf,
                t_cf.replace(' ', '-'),
                t_cf.replace(' ', '_'),
                t_cf.replace('-', '_'),
                t_cf.replace('_', '-'),
            }:
                if variant and ' ' not in variant:
                    counts.setdefault(variant, []).append(canonical)
    for tok, targets in counts.items():
        unique = sorted(set(targets))
        if len(unique) == 1:
            mapping.setdefault(tok, unique[0])
    return mapping


def _lookup_alias(token: str, alias_map: dict[str, str]) -> str | None:
    return (
        alias_map.get(token)
        or alias_map.get(token.replace('_', '-'))
        or alias_map.get(token.replace('-', '_'))
    )


def _resolve_alias_clause(clause: str, alias_map: dict[str, str]) -> str | None:
    if not clause:
        return None
    if clause.startswith('/'):
        return alias_map.get(os.path.normpath(clause))
    if clause.startswith('~/'):
        return alias_map.get(os.path.normpath(os.path.expanduser(clause)))
    for pref in _SCOPE_STRIP_PREFIXES:
        if clause.startswith(pref):
            slug = clause[len(pref):].strip()
            if not slug:
                return None
            clause = slug
            break
    direct = _lookup_alias(clause, alias_map)
    if direct:
        return direct
    if '/' in clause:
        parts = [p.strip() for p in clause.split('/')]
        if len(parts) > 1 and all(parts):
            resolved = [_lookup_alias(p, alias_map) for p in parts]
            if all(resolved) and len(set(resolved)) == 1:
                return resolved[0]
    return None


def canonicalize_scope(raw_scope: str | None, *, key: str = '', root: Path | None = None,
                       alias_map: dict[str, str] | None = None) -> str:
    """Normalize duplicate project scopes and project-prefixed keys into canonical `project:<key>`."""
    scope = (raw_scope or '').strip() or 'global'
    low = scope.casefold()
    if alias_map is None:
        alias_map = _project_alias_map(root)

    if ',' in low or ';' in low:
        clauses = [c.strip() for c in re.split(r'[,;]', low) if c.strip()]
        if clauses:
            resolved = [_resolve_alias_clause(c, alias_map) for c in clauses]
            if all(resolved) and len(set(resolved)) == 1:
                return f'project:{resolved[0]}'

    for pref in _SCOPE_STRIP_PREFIXES:
        if low.startswith(pref):
            slug = low[len(pref):].strip()
            if not slug:
                return 'global'
            canonical = _resolve_alias_clause(low, alias_map) or slug
            return f'project:{canonical}'

    direct = _resolve_alias_clause(low, alias_map)
    if direct:
        return f'project:{direct}'

    if low in ('global', 'personal') and key:
        k_low = key.strip().casefold()
        if k_low.startswith('project.'):
            parts = k_low.split('.')
            if len(parts) >= 2 and parts[1]:
                canonical = _lookup_alias(parts[1], alias_map)
                if canonical:
                    return f'project:{canonical}'
    return scope


def _active_temporal_sql(alias: str = '') -> str:
    prefix = f'{alias}.' if alias else ''
    return (f'({prefix}superseded_from IS NULL OR {prefix}superseded_from>?) '
            f'AND ({prefix}valid_from IS NULL OR {prefix}valid_from<=?) '
            f'AND ({prefix}valid_until IS NULL OR {prefix}valid_until>=?)')


def _scope_tokens(raw_scope) -> tuple[set[str], set[str]]:
    """Extract normalized exact clauses and canonical slugs from a scope string or sequence."""
    if not raw_scope:
        return set(), set()
    items = [raw_scope] if isinstance(raw_scope, str) else list(raw_scope)
    exact_clauses: set[str] = set()
    slugs: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            continue
        for part in re.split(r'[,;]', item):
            clause = part.strip().casefold()
            if not clause:
                continue
            exact_clauses.add(clause)
            if clause.startswith('/'):
                p = Path(clause)
                segs = [seg for seg in p.parts if seg != '/']
                if not (len(segs) == 2 and segs[0] in ('home', 'users')):
                    name = p.name.strip()
                    if name and name not in _GENERIC_SCOPE_PARTS:
                        slugs.add(name)
                continue
            matched_prefix = False
            for pref in _SCOPE_STRIP_PREFIXES:
                if clause.startswith(pref):
                    stripped = clause[len(pref):].strip()
                    if stripped:
                        slugs.add(stripped)
                    matched_prefix = True
                    break
            if not matched_prefix:
                for pref in _SCOPE_NS_PREFIXES:
                    if clause.startswith(pref):
                        slugs.add(pref[:-1])
                        rest = clause[len(pref):].strip()
                        if rest and rest not in _GENERIC_SCOPE_PARTS:
                            slugs.add(rest)
                        matched_prefix = True
                        break
            if matched_prefix:
                continue
            if '/' in clause:
                for seg in clause.split('/'):
                    s = seg.strip()
                    if s and s not in _GENERIC_SCOPE_PARTS:
                        slugs.add(s)
            elif ' ' not in clause and ':' not in clause:
                slugs.add(clause)
            elif ' ' in clause and ':' not in clause and len(clause.split()) <= 4:
                for word in re.findall(r'[a-z0-9][a-z0-9_-]*', clause):
                    if len(word) >= 3 and word not in _GENERIC_SCOPE_PARTS and word not in STOPWORDS:
                        slugs.add(word)
    return exact_clauses, slugs


def _scope_matches(doc_scope: str, target_exact: set[str], target_slugs: set[str]) -> bool:
    if not doc_scope:
        return False
    if doc_scope.strip().casefold() == 'global':
        return True
    doc_exact, doc_slugs = _scope_tokens(doc_scope)
    if (doc_exact & target_exact) or (doc_slugs & target_slugs):
        return True
    for ds in doc_slugs:
        for ts in target_slugs:
            if len(ts) >= 3 and ds.startswith(ts + '-'):
                return True
            if len(ds) >= 3 and ts.startswith(ds + '-'):
                return True
    return False


def build_chunk_rows(doc: 'Document') -> list[tuple]:
    """Build deterministic chunk rows shared between FTS indexing and audit."""
    m = doc.metadata
    title = m.get('title') or next(
        (x.lstrip('# ').strip() for x in doc.body.splitlines() if x.startswith('#')), doc.path)
    aliases_text = ' '.join(m.get('aliases', []))
    topic = m.get('topic', '')
    return [(doc.path, ordinal, title, body, aliases_text, topic, line)
            for ordinal, (line, body) in enumerate(split_chunks(doc.body, doc.body_line))]


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def atomic_write(path: Path, text: str) -> None:
    """Atomically replace a single file so readers never observe partial writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    stream = None
    try:
        stream = os.fdopen(fd, 'w', encoding='utf-8')
        with stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if stream is None:
            os.close(fd)
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass


def bounded(text: str, size: int) -> str:
    if len(text.encode('utf-8')) <= size:
        return text
    suffix = '\n[Excerpt truncated; open source for full text.]'
    if size < len(suffix.encode()):
        return ''
    return text.encode()[:size - len(suffix.encode())].decode('utf-8', 'ignore') + suffix


def encode_record(metadata: dict, body: str) -> str:
    # JSON is a subset of YAML 1.2 and never executes YAML tags or constructors.
    return '---\n' + json.dumps(metadata, ensure_ascii=False, indent=2) + '\n---\n\n' + body.rstrip() + '\n'


@dataclass
class Document:
    path: str
    digest: str
    metadata: dict
    body: str
    body_line: int
    stat: tuple = ()

    @property
    def id(self):
        return self.metadata.get('id')


def read_document(root: Path, path: Path, managed: bool, files: BankFiles | None = None) -> Document:
    raw, after = (files or BankFiles(root)).read(path)
    text = raw.decode('utf-8')
    body_line = 1
    if managed:
        match = re.match(r'\A---\n(\{.*?\})\n---\n', text, re.S)
        if not match:
            raise ValueError(f'Invalid JSON frontmatter: {path}')
        metadata = json.loads(match[1])
        validate_metadata(metadata, str(path))
        body = text[match.end():]
        body_line = text[:match.end()].count('\n') + 1
    else:
        historical = (path.is_relative_to(root / 'history') or path.is_relative_to(root / 'archive')
                      or str(path.relative_to(root)) == 'memory/claude_sources.md')
        metadata = {'kind': 'reference', 'basis': 'legacy' if historical else 'reported',
                    'status': 'historical' if historical else 'active',
                    'topic': path.parent.name, 'sources': []}
        body = text
    return Document(str(path.relative_to(root)), hashlib.sha256(raw).hexdigest(),
                    metadata, body, body_line, stat_key(after))


def stat_key(stat):
    # Include ctime/inode so mtime-restored edits and atomic replacements are still detected.
    return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino, stat.st_dev)


def validate_metadata(meta: dict, label: str) -> None:
    if not isinstance(meta, dict):
        raise ValueError(f'Metadata must be an object: {label}')
    for key in ('id', 'key', 'scope', 'title', 'topic', 'recorded_at'):
        if not isinstance(meta.get(key), str) or not meta[key].strip():
            raise ValueError(f'{label}: {key} must be a non-empty string')
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+', meta['id']):
        raise ValueError(f'Invalid ID: {label}')
    for key, values in (('kind', KINDS), ('basis', BASES), ('status', STATUSES)):
        if not isinstance(meta.get(key), str) or meta[key] not in values:
            raise ValueError(f'{label}: invalid {key}')
    if not isinstance(meta.get('sources'), list) or not meta['sources'] or not all(
            isinstance(x, str) and x.strip() for x in meta['sources']):
        raise ValueError(f'{label}: at least one source must be recorded')
    for key in ('aliases',):
        if not isinstance(meta.get(key, []), list) or not all(
                isinstance(x, str) for x in meta.get(key, [])):
            raise ValueError(f'{label}: {key} must be a list of strings')
    for key in ('observed_at', 'valid_from', 'valid_until', 'review_after'):
        if meta.get(key) is not None:
            if not isinstance(meta[key], str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', meta[key]):
                raise ValueError(f'{label}: {key} must be an ISO date or null')
            date.fromisoformat(meta[key])
    stamp = datetime.fromisoformat(meta['recorded_at'])
    if stamp.tzinfo is None:
        raise ValueError(f'{label}: recorded_at requires a timezone')
    if meta.get('valid_from') and meta.get('valid_until') and meta['valid_from'] > meta['valid_until']:
        raise ValueError(f'{label}: inverted validity range')
    if not isinstance(meta.get('pinned', False), bool):
        raise ValueError(f'{label}: pinned must be a boolean')
    if meta.get('pinned') and not isinstance(meta.get('summary'), str):
        raise ValueError(f'{label}: pinned core memory requires a summary')
    if meta.get('supersedes') is not None and not isinstance(meta['supersedes'], str):
        raise ValueError(f'{label}: supersedes must be a single ID or null')
    if meta['kind'] == 'inference' and meta['basis'] != 'inferred':
        raise ValueError(f'{label}: kind inference requires basis inferred')
    if meta.get('pinned') and not meta['summary'].strip():
        raise ValueError(f'{label}: core summary cannot be empty')
    if not isinstance(meta.get('boot_order', 100), int) or isinstance(meta.get('boot_order', 100), bool):
        raise ValueError(f'{label}: boot_order must be an integer')
    if 'actor' in meta and (not isinstance(meta['actor'], str) or not meta['actor'].strip()):
        raise ValueError(f'{label}: actor must be a string')
    if 'conflicts_with' in meta and (not isinstance(meta['conflicts_with'], list) or
            not all(isinstance(x, str) and x for x in meta['conflicts_with'])):
        raise ValueError(f'{label}: conflicts_with must be a list of IDs')
    if meta.get('summary') is not None and not isinstance(meta['summary'], str):
        raise ValueError(f'{label}: summary must be a string or null')
    if not isinstance(meta.get('source_digests', {}), dict) or any(
            not isinstance(k, str) or not isinstance(v, str) or not re.fullmatch('[0-9a-f]{64}', v)
            for k, v in meta.get('source_digests', {}).items()):
        raise ValueError(f'{label}: invalid source_digests')
    if 'conflict' in meta and (not isinstance(meta['conflict'], dict) or
                               not isinstance(meta['conflict'].get('key'), str) or
                               not meta['conflict']['key'].strip()):
        raise ValueError(f'{label}: conflict requires an object with target key')


def revision_bounds(documents: list[Document]) -> dict[str, str | None]:
    records = {}
    for doc in documents:
        if doc.id:
            if doc.id in records:
                raise ValueError(f'Duplicate ID: {doc.id}')
            records[doc.id] = doc
    replaced = {}
    for doc in records.values():
        previous = doc.metadata.get('supersedes')
        if not previous:
            continue
        if previous not in records:
            raise ValueError(f'{doc.id}: predecessor {previous} not found')
        old = records[previous]
        if any(doc.metadata[k] != old.metadata[k] for k in ('key', 'scope')):
            raise ValueError(f'{doc.id}: revision must keep the same key and scope')
        if old.metadata['basis'] == 'explicit' and doc.metadata['basis'] == 'inferred':
            raise ValueError(f'{doc.id}: inference cannot supersede an explicit statement')
        if previous in replaced:
            raise ValueError(f'Branched revision for {previous}; reconciliation required')
        replaced[previous] = doc.id
    # Memoized iterative traversal: O(records + edges), including long histories.
    bounds = {}
    for identifier in records:
        trail, seen, cursor = [], set(), identifier
        while cursor not in bounds:
            if cursor in seen:
                raise ValueError(f'Revision cycle: {identifier}')
            seen.add(cursor)
            trail.append(cursor)
            if cursor not in replaced:
                bounds[cursor] = None
                break
            cursor = replaced[cursor]
        for current in reversed(trail):
            successor = replaced.get(current)
            if successor:
                start = records[successor].metadata.get('valid_from') or ''
                downstream = bounds[successor]
                bounds[current] = min(start, downstream) if downstream is not None else start
    heads = {}
    for identifier, doc in records.items():
        if identifier not in replaced and doc.metadata['status'] != 'historical':
            key = (doc.metadata['scope'], doc.metadata['key'])
            if key in heads:
                raise ValueError(f'Two active heads for {key}: {heads[key]}, {identifier}')
            heads[key] = identifier
    return bounds


def effective_states(documents: list[Document], today: date | None = None) -> dict[str, str]:
    bounds = revision_bounds(documents)
    day = today.isoformat() if today else None
    return {doc.id: 'superseded' if bounds[doc.id] is not None and
            (day is None or bounds[doc.id] <= day) else doc.metadata['status']
            for doc in documents if doc.id}


def conflict_targets(documents, states, today=None):
    """A pending proposal disputes a key, without silently accepting the first writer's value."""
    by_id = {doc.id: doc for doc in documents if doc.id}
    targets = {}
    for doc in documents:
        if states.get(doc.id) != 'disputed':
            continue
        m = doc.metadata
        if today and temporal_state(m, today) in ('future', 'out_of_period'):
            continue
        keys = set()
        if m.get('conflict'):
            keys.add((m['scope'], m['conflict']['key']))
        for identifier in m.get('conflicts_with', []):
            if identifier in by_id:
                target = by_id[identifier].metadata
                keys.add((target['scope'], target['key']))
        for key in keys:
            targets.setdefault(key, []).append(doc.id)
    return {key: sorted(set(values)) for key, values in targets.items()}


def temporal_state(metadata: dict, today: date) -> str:
    day = today.isoformat()
    if metadata.get('valid_from') and metadata['valid_from'] > day:
        return 'future'
    if metadata.get('valid_until') and metadata['valid_until'] < day:
        return 'out_of_period'
    if metadata.get('review_after') and metadata['review_after'] < day:
        return 'needs_review'
    return 'current'


def split_chunks(body: str, first_line: int, max_chars: int = 2600):
    return chunks(body, first_line, max_chars)


def default_directory(today: date, kind: str, key: str, topic: str = '') -> Path:
    if kind == 'event':
        return Path('episodes') / today.strftime('%Y/%m')
    if kind == 'preference' or key.startswith('preferences.'):
        return Path('facts/preferences')
    if key.startswith('project.') or topic in ('project', 'projects'):
        return Path('projects')
    if topic == 'identity' or key.startswith('identity.'):
        return Path('facts/identity')
    if topic == 'finance' or key.startswith('finance.'):
        return Path('facts/finance')
    if topic == 'interests' or key.startswith('interests.'):
        return Path('facts/interests')
    if topic == 'environment' or key.startswith('environment.'):
        return Path('facts/environment')
    if topic == 'personal' or key.startswith('personal.'):
        return Path('facts/personal')
    return Path('facts/learned')



def normalize(text: str) -> str:
    folded = text.casefold()
    if folded.isascii():
        return folded
    return ''.join(ch for ch in unicodedata.normalize('NFKD', folded) if not unicodedata.combining(ch))


class RevisionConflict(ValueError):
    def __init__(self, proposal):
        self.proposal = proposal
        super().__init__(f"Base revision changed; conflict proposal {proposal['id']} saved at "
                         f"{proposal['path']}. Re-read and reconcile; do not overwrite the source.")


class Store:
    def __init__(self, root: Path, today: date | None = None, lock_timeout=30):
        self.root = root.resolve()
        self.today = today or datetime.now().astimezone().date()
        self.index = self.root / '.index'
        self.files = BankFiles(self.root)
        self.lock_timeout = lock_timeout
        self.metrics = {}

    @contextmanager
    def lock(self):
        with self.files.parent('.index/write.lock', create=True) as (directory, name):
            os.fchmod(directory, 0o700)
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                         0o600, dir_fd=directory)
            try:
                import stat
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError('Lock must be a regular file')
                os.fchmod(fd, 0o600)
                deadline = time.monotonic() + self.lock_timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            owner = os.pread(fd, 512, 0).decode('utf-8', 'replace')
                            raise ValueError(f'Lock timeout exceeded; last holder: {owner}')
                        time.sleep(0.02)
                self._index_fd = directory
                os.ftruncate(fd, 0)
                os.write(fd, json.dumps({'pid': os.getpid(), 'operation': 'memory',
                                         'started_at': now_iso()}).encode())
                self.metrics = {'canonical_reads': 0, 'files_statted': 0, 'sql_writes': 0}
                try:
                    yield
                finally:
                    del self._index_fd
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _paths(self):
        for directory in ('facts', 'projects', 'episodes', 'rules', 'reference'):
            for relative, stamp in self.files.walk_markdown(directory):
                self.metrics['files_statted'] = self.metrics.get('files_statted', 0) + 1
                yield relative, stamp, directory in ('facts', 'projects', 'episodes')
        for relative, stamp in self.files.walk_markdown('history', max_depth=0):
            self.metrics['files_statted'] = self.metrics.get('files_statted', 0) + 1
            yield relative, stamp, False
        for directory in ('history/archive', 'history/imports', 'history/handovers', 'history/plans'):
            for relative, stamp in self.files.walk_markdown(directory):
                self.metrics['files_statted'] = self.metrics.get('files_statted', 0) + 1
                yield relative, stamp, False
        for relative, stamp in self.files.walk_markdown('memory', max_depth=0):
            self.metrics['files_statted'] = self.metrics.get('files_statted', 0) + 1
            yield relative, stamp, False
        for rel in ('router/memory_schedule.md', 'data/memory_schedule.md'):
            relative = rel
            try:
                stamp = self.files.stat(relative)
            except FileNotFoundError:
                if rel == 'router/memory_schedule.md':
                    relative = 'personal_app/data/memory_schedule.md'
                    try:
                        stamp = self.files.stat(relative)
                    except FileNotFoundError:
                        continue
                else:
                    continue
            self.metrics['files_statted'] = self.metrics.get('files_statted', 0) + 1
            yield relative, stamp, False
            return

    def _read(self, path, managed=True):
        self.metrics['canonical_reads'] = self.metrics.get('canonical_reads', 0) + 1
        return read_document(self.root, self.root / path, managed, files=self.files)

    def load(self) -> list[Document]:
        return [self._read(path, managed) for path, _, managed in self._paths()]

    def _cached_documents(self, conn):
        return [Document(row['path'], row['digest'], json.loads(row['metadata_json']), '', 1,
                         tuple(json.loads(row['stat_json'])))
                for row in conn.execute('SELECT path,digest,metadata_json,stat_json FROM documents')]

    def _load_cached(self, conn):
        cached = {row['path']: row['stat_json'] for row in conn.execute('SELECT path,stat_json FROM documents')}
        changed, paths = {}, set()
        dumps = json.dumps
        for path, stamp, managed in self._paths():
            paths.add(path)
            if path not in cached or cached[path] != dumps(stat_key(stamp)):
                changed[path] = self._read(path, managed)
        if not changed and paths == cached.keys():
            return None
        documents = {d.path: d for d in self._cached_documents(conn) if d.path in paths}
        documents.update(changed)
        return list(documents.values())

    def _trace(self, sql):
        if sql.lstrip().split(' ', 1)[0].upper() in ('UPDATE', 'INSERT', 'DELETE', 'REPLACE'):
            self.metrics['sql_writes'] = self.metrics.get('sql_writes', 0) + 1

    def connect(self, name='memory.sqlite3'):
        # Pin the index directory throughout SQLite access; reject existing symlink sidecars.
        for suffix in ('', '-journal', '-wal', '-shm'):
            try:
                self.files.stat('.index/' + name + suffix)
            except FileNotFoundError:
                pass
        conn = sqlite3.connect(f'/proc/self/fd/{self._index_fd}/{name}', timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys = ON')
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1, 2, 3):
                raise ValueError('Unsupported index version; run rebuild')
            if version != 3:
                columns = {r[1] for r in conn.execute('PRAGMA table_info(documents)')}
                if columns:
                    additions = {'stat_json': "TEXT NOT NULL DEFAULT '[]'",
                                 'scope': "TEXT NOT NULL DEFAULT 'global'",
                                 'kind': "TEXT NOT NULL DEFAULT 'reference'",
                                 'basis': "TEXT NOT NULL DEFAULT 'reported'",
                                 'status': "TEXT NOT NULL DEFAULT 'active'",
                                 'superseded_from': 'TEXT', 'valid_from': 'TEXT', 'valid_until': 'TEXT'}
                    for column, definition in additions.items():
                        if column not in columns:
                            conn.execute(f'ALTER TABLE documents ADD COLUMN {column} {definition}')
                    # New auxiliary indexes need contents even when canonical digests did not change.
                    conn.execute("UPDATE documents SET stat_json='[]',digest=''")
                    conn.commit()
                conn.executescript(Path(__file__).with_name('schema.sql').read_text())
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=self._index_fd)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        except BaseException:
            conn.close()
            raise
        return conn

    @staticmethod
    def _meta(conn, key, default=None):
        row = conn.execute('SELECT value FROM index_meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def _set_meta(conn, key, value):
        conn.execute('INSERT OR REPLACE INTO index_meta VALUES(?,?)',
                     (key, json.dumps(value, ensure_ascii=False)))

    def _ensure_views(self, conn, documents=None, states=None):
        from .views import GENERATOR_VERSION, render_views
        generation = self._meta(conn, 'generation')
        manifest = self._meta(conn, 'views', {})
        fresh = (manifest.get('generation') == generation and
                 manifest.get('day') == self.today.isoformat() and manifest.get('generator') == GENERATOR_VERSION)
        if fresh:
            for path, stamp in manifest.get('files', {}).items():
                try:
                    if list(stat_key(self.files.stat(path))) != stamp:
                        fresh = False
                        break
                except FileNotFoundError:
                    fresh = False
                    break
        if fresh and manifest.get('files'):
            return
        documents = documents if documents is not None else self._cached_documents(conn)
        states = states if states is not None else effective_states(documents, self.today)
        outputs = render_views(self.root, documents, states, self.today)
        manifest = {'generation': generation, 'day': self.today.isoformat(), 'generator': GENERATOR_VERSION,
                    'files': {str(p.relative_to(self.root)): list(stat_key(self.files.stat(p)))
                              for p in outputs}}
        conn.set_trace_callback(self._trace)
        try:
            with conn:
                self._set_meta(conn, 'views', manifest)
        finally:
            conn.set_trace_callback(None)

    def _sync(self, conn, documents, states, render=True):
        old = {row['path']: row for row in conn.execute('SELECT * FROM documents')}
        paths = {doc.path for doc in documents}
        bounds = revision_bounds(documents)
        changed, external = 0, []
        old_chunk_version = self._meta(conn, 'chunk_version')
        if isinstance(old_chunk_version, int) and old_chunk_version > CHUNK_VERSION:
            raise ValueError('Index passage version is newer than this engine; update/restart agent, do not downgrade index')
        reindex_chunks = old_chunk_version != CHUNK_VERSION
        conn.set_trace_callback(self._trace)
        try:
            with conn:
                if reindex_chunks:
                    conn.execute('DELETE FROM chunks')
                replaced_paths = {d.path for d in documents if d.path in old and old[d.path]['digest'] != d.digest}
                # Delete the entire changed set first: moves/swaps may reuse another row's unique record_id.
                for path in (old.keys() - paths) | replaced_paths:
                    conn.execute('DELETE FROM documents WHERE path=?', (path,))
                for doc in documents:
                    m = doc.metadata
                    fields = (json.dumps(doc.stat), json.dumps(m, ensure_ascii=False),
                              m.get('scope', 'global'), m['kind'], m['basis'], m['status'],
                              bounds.get(doc.id), m.get('valid_from'), m.get('valid_until'))
                    previous = old.get(doc.path)
                    if previous and previous['digest'] == doc.digest:
                        names = ('stat_json', 'metadata_json', 'scope', 'kind', 'basis', 'status',
                                 'superseded_from', 'valid_from', 'valid_until')
                        if tuple(previous[k] for k in names) != fields:
                            conn.execute('UPDATE documents SET stat_json=?,metadata_json=?,scope=?,kind=?,basis=?,'
                                         'status=?,superseded_from=?,valid_from=?,valid_until=? WHERE path=?',
                                         (*fields, doc.path))
                        if reindex_chunks:
                            self._index_chunks(conn, doc)
                        continue
                    changed += 1
                    if previous and previous['digest']:
                        external.append({'path': doc.path, 'previous_digest': previous['digest'],
                                         'digest': doc.digest})
                    conn.execute('INSERT INTO documents(path,digest,record_id,stat_json,metadata_json,scope,kind,'
                                 'basis,status,superseded_from,valid_from,valid_until) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                                 (doc.path, doc.digest, doc.id, *fields))
                    self._index_chunks(conn, doc)
                    terms = {term for alias in m.get('aliases', [])
                             for term in WORD_RE.findall(normalize(alias)) if term not in STOPWORDS}
                    conn.executemany('INSERT OR IGNORE INTO aliases VALUES(?,?)',
                                     ((term, doc.path) for term in terms))
                    conn.executemany('INSERT OR IGNORE INTO provenance VALUES(?,?)',
                                     ((doc.path, source) for source in m.get('sources', [])))
                generation = hashlib.sha256(''.join(f'{d.path}:{d.digest}\n'
                                            for d in sorted(documents, key=lambda d: d.path)).encode()).hexdigest()
                self._set_meta(conn, 'generation', generation)
                self._set_meta(conn, 'counts', {'documents': len(documents), 'records': len(states)})
                self._set_meta(conn, 'chunk_version', CHUNK_VERSION)
                self._set_meta(conn, 'last_sync_at', time.time())
                if external or old.keys() - paths:
                    self._set_meta(conn, 'last_external_changes', {'recorded_at': now_iso(),
                                   'changed': external, 'deleted': sorted(old.keys() - paths)})
        finally:
            conn.set_trace_callback(None)
        if render:
            self._ensure_views(conn, documents, states)
        return {'documents': len(documents), 'records': len(states), 'changed': changed,
                'deleted': len(old.keys() - paths), 'external_changes': external,
                'chunks_reindexed': reindex_chunks}

    def _index_chunks(self, conn, doc):
        conn.executemany(
            'INSERT INTO chunks(document_path,ordinal,title,body,aliases,topic,line_start) VALUES(?,?,?,?,?,?,?)',
            build_chunk_rows(doc),
        )

    @contextmanager
    def ready(self, full=False, render=True, trust_index_seconds: float = 0):
        with self.lock():
            started = time.perf_counter()
            conn = self.connect()
            try:
                fast_path = False
                if trust_index_seconds > 0 and not full and self._meta(conn, 'chunk_version') == CHUNK_VERSION:
                    from .views import GENERATOR_VERSION
                    last_sync = self._meta(conn, 'last_sync_at')
                    manifest = self._meta(conn, 'views', {})
                    if (isinstance(last_sync, (int, float))
                            and 0 <= time.time() - float(last_sync) <= trust_index_seconds
                            and manifest.get('day') == self.today.isoformat()
                            and manifest.get('generator') == GENERATOR_VERSION
                            and self._meta(conn, 'generation')
                            and (self.root / 'views/boot.md').is_file()):
                        fast_path = True
                if fast_path:
                    documents = None
                    states = {}
                    stats = dict(self._meta(conn, 'counts', {}), changed=0, deleted=0,
                                 external_changes=[], fast_path=True)
                else:
                    documents = (self.load() if full or self._meta(conn, 'chunk_version') != CHUNK_VERSION
                                 else self._load_cached(conn))
                    if documents is not None:
                        states = effective_states(documents, self.today)
                        stats = self._sync(conn, documents, states, render=render)
                    else:
                        states = {}
                        stats = dict(self._meta(conn, 'counts', {}), changed=0, deleted=0, external_changes=[])
                        if render:
                            self._ensure_views(conn)
                        if trust_index_seconds > 0:
                            with conn:
                                self._set_meta(conn, 'last_sync_at', time.time())
                self.metrics.update(stats)
                yield conn, documents, states, stats
            finally:
                self.metrics['elapsed_ms'] = round((time.perf_counter() - started) * 1000, 3)
                conn.close()

    def sync(self):
        with self.ready() as (_, _, _, stats):
            return stats

    @staticmethod
    def _compact_item(result: dict) -> dict:
        item = {
            'id': result.get('id'),
            'key': result.get('key'),
            'title': result.get('title'),
            'path': result.get('path'),
            'line': result.get('line'),
            'digest': result.get('digest'),
            'status': result.get('status'),
            'freshness': result.get('freshness'),
            'observed_at': result.get('observed_at'),
            'summary': result.get('summary'),
        }
        if 'body' in result:
            item['body'] = result['body']
        if result.get('content_truncated'):
            item['content_truncated'] = True
        if result.get('requires_reconciliation'):
            item['requires_reconciliation'] = True
            item['unresolved_conflicts'] = result.get('unresolved_conflicts', [])
        return item

    def recent(self, *, since: str | None = None, limit: int = 30, scope: str | None = None) -> list[dict]:
        """Return active memory records ordered by recorded_at DESC, optionally filtered by --since."""
        from datetime import datetime, timedelta, timezone
        cutoff_iso = None
        if since and since.strip().lower() != 'all':
            s = since.strip()
            m = re.fullmatch(r'(\d+)\s*([hdw])', s, re.IGNORECASE)
            if m:
                n = int(m.group(1))
                unit = m.group(2).lower()
                delta = timedelta(hours=n) if unit == 'h' else timedelta(days=n * (7 if unit == 'w' else 1))
                cutoff_iso = (datetime.now(timezone.utc) - delta).isoformat()
            else:
                cutoff_iso = s
        with self.ready() as (conn, _, _, _):
            rows = conn.execute("SELECT path, metadata_json FROM documents").fetchall()
        items = []
        for r in rows:
            try:
                meta = json.loads(r['metadata_json'] or '{}')
            except Exception:
                continue
            if meta.get('status') != 'active' or meta.get('kind') == 'reference':
                continue
            rec_at = str(meta.get('recorded_at') or '')
            if cutoff_iso and rec_at < cutoff_iso:
                continue
            if scope and meta.get('scope') != scope:
                continue
            items.append({
                'id': meta.get('id'),
                'key': meta.get('key'),
                'title': meta.get('title'),
                'scope': meta.get('scope'),
                'topic': meta.get('topic'),
                'kind': meta.get('kind'),
                'basis': meta.get('basis'),
                'status': meta.get('status'),
                'recorded_at': rec_at,
                'observed_at': meta.get('observed_at'),
                'path': r['path'],
                'summary': meta.get('summary'),
            })
        items.sort(key=lambda x: x['recorded_at'], reverse=True)
        return items[:max(1, int(limit))]

    def search(self, query: str, limit=8, history=False, scope=None, *, detail='snippet',
               compact=False, **filters):
        with self.ready() as (conn, _, _, _):
            rows = self._search(conn, query, limit, history, scope, detail=detail, **filters)
            return [self._compact_item(r) for r in rows] if compact else rows

    def search_many(self, queries: list[str] | tuple[str, ...], limit=3, history=False, scope=None,
                    *, detail='brief', compact=False, deduplicate=True, **filters) -> dict[str, list[dict]]:
        if not isinstance(queries, (list, tuple)) or not queries or len(queries) > 32 or not all(
                isinstance(q, str) and q.strip() for q in queries):
            raise ValueError('queries must be a list of 1-32 non-empty query strings')
        with self.ready() as (conn, _, _, _):
            grouped, seen = {}, set()
            total_selected = 0
            for q in queries:
                rows = self._search(conn, q, limit, history, scope, detail=detail, **filters)
                chosen = []
                for r in rows:
                    identity = r['id'] or r['path']
                    if deduplicate and identity in seen:
                        continue
                    seen.add(identity)
                    chosen.append(self._compact_item(r) if compact else r)
                grouped[q] = chosen
                total_selected += len(chosen)
            self.metrics['queries_count'] = len(queries)
            self.metrics['results_selected'] = total_selected
            return grouped

    def context(self, query: str, limit=8, history=False, scope=None, include_core=True,
                known_core=None, expand_queries=(), queries=(), trust_index_seconds: float = 0, **filters):
        if not isinstance(expand_queries, (list, tuple)) or len(expand_queries) > 32 or not all(
                isinstance(q, str) for q in expand_queries):
            raise ValueError('expand_queries must be a list of at most 32 query strings')
        if not isinstance(queries, (list, tuple)) or len(queries) > 32 or not all(
                isinstance(q, str) for q in queries):
            raise ValueError('queries must be a list of at most 32 query strings')
        with self.ready(trust_index_seconds=trust_index_seconds) as (conn, _, _, _):
            primary_queries = [q for q in ([query] if query else []) + list(queries) if q]
            if not primary_queries:
                primary_queries = ['']
            results, seen = [], set()
            for idx, q in enumerate(primary_queries):
                sub_queries = (q, *expand_queries) if idx == 0 else (q,)
                q_count = 0
                for question in sub_queries:
                    for result in self._search(conn, question, limit, history, scope, **filters):
                        identity = result['id'] or result['path']
                        if identity not in seen:
                            seen.add(identity)
                            if len(primary_queries) > 1:
                                result = dict(result, matched_query=q)
                            results.append(result)
                            q_count += 1
                            if q_count >= limit:
                                break
                    if q_count >= limit:
                        break
            boot = self.files.read('views/boot.md')[0].decode()
            boot_match = re.match(r'<!-- memory-engine:v2 sha256=([0-9a-f]{64}) -->', boot)
            if not boot_match:
                raise ValueError('Invalid views/boot.md stamp; run sync')
            self.core_revision = boot_match[1]
            self.metrics['core_revision'] = self.core_revision
            core = boot if include_core and known_core != self.core_revision else ''
            self.metrics['expansions'] = len(expand_queries)
            self.metrics['queries_count'] = len([q for q in primary_queries if q])
            total_cap = limit * max(1, len(primary_queries))
            self.metrics['results_selected'] = min(len(results), total_cap)
            return core, results[:total_cap]

    def _search(self, conn, query, limit, history, scope, *, kind=None,
                basis=None, status=None, source=None, as_of=None, detail='snippet'):
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError('limit must be between 1 and 100')
        day_date = date.fromisoformat(as_of) if as_of else self.today
        day = day_date.isoformat()
        if detail not in ('metadata', 'snippet', 'brief'):
            raise ValueError('detail must be metadata, snippet, or brief')
        normalized_query = normalize(query)
        raw_query_words = WORD_RE.findall(normalized_query)
        original_terms = set(raw_query_words) - STOPWORDS
        terms = [t for t in dict.fromkeys(raw_query_words) if t not in STOPWORDS][:24]
        if not terms:
            return []
        placeholders = ','.join('?' for _ in terms)
        aliases = conn.execute('SELECT DISTINCT d.metadata_json FROM aliases a JOIN documents d '
                               'ON d.path=a.document_path WHERE a.term IN (' + placeholders + ') '
                               "AND d.status='active' AND " + _active_temporal_sql('d'), (*terms, day, day, day))
        for row in aliases:
            for alias in json.loads(row[0]).get('aliases', []):
                terms.extend(t for t in WORD_RE.findall(normalize(alias)) if t not in STOPWORDS)
        terms = list(dict.fromkeys(terms))[:64]
        expression = ' OR '.join('"' + t.replace('"', '""') + '"' for t in terms)
        effective = "CASE WHEN d.superseded_from IS NOT NULL AND d.superseded_from<=? THEN 'superseded' ELSE d.status END"
        where, params = ['search MATCH ?'], [day, expression]
        if not history and status is None:
            where.extend(["d.status IN ('active','historical')", _active_temporal_sql('d')])
            params.extend((day, day, day))
        if scope:
            alias_map = _project_alias_map(self.root)
            raw_items = [scope] if isinstance(scope, str) else list(scope)
            expanded_scopes = list(raw_items)
            for item in raw_items:
                if not isinstance(item, str) or not item.strip():
                    continue
                c_item = canonicalize_scope(item, root=self.root, alias_map=alias_map)
                if c_item != item:
                    expanded_scopes.append(c_item)
                for part in re.split(r'[,;]', item):
                    p = part.strip()
                    if p:
                        c_part = canonicalize_scope(p, root=self.root, alias_map=alias_map)
                        if c_part != p:
                            expanded_scopes.append(c_part)
            target_exact, target_slugs = _scope_tokens(expanded_scopes)
            if target_exact or target_slugs:
                all_scopes = [r[0] for r in conn.execute("SELECT DISTINCT scope FROM documents WHERE scope != 'global'")]
                matched_scopes = [
                    s for s in all_scopes
                    if _scope_matches(s, target_exact, target_slugs)
                    or _scope_matches(
                        canonicalize_scope(s, root=self.root, alias_map=alias_map),
                        target_exact,
                        target_slugs,
                    )
                ]
                if len(matched_scopes) <= 500:
                    if matched_scopes:
                        scope_placeholders = ','.join('?' for _ in matched_scopes)
                        where.append(f"d.scope IN ('global',{scope_placeholders})")
                        params.extend(matched_scopes)
                    else:
                        where.append("d.scope='global'")
                else:
                    conn.create_function('_scope_match', 1,
                                         lambda s: 1 if _scope_matches(s, target_exact, target_slugs) else 0,
                                         deterministic=True)
                    where.append("(d.scope='global' OR _scope_match(d.scope))")
        for field, value, choices in (('kind', kind, KINDS), ('basis', basis, BASES),
                                      ('status', status, STATUSES | {'superseded'})):
            if value is not None:
                if value not in choices:
                    raise ValueError(f'Invalid {field} filter')
                where.append((effective if field == 'status' else 'd.' + field) + '=?')
                if field == 'status':
                    params.append(day)
                params.append(value)
        if source:
            where.append('EXISTS(SELECT 1 FROM provenance p WHERE p.document_path=d.path AND p.source=?)')
            params.append(source)
        sql = ('SELECT c.*,d.record_id,d.digest,d.metadata_json,' + effective + ' AS effective,'
               'bm25(search,4.0,1.0,3.0,2.0) AS score FROM search JOIN chunks c ON c.id=search.rowid '
               'JOIN documents d ON d.path=c.document_path WHERE ' + ' AND '.join(where) +
               ' ORDER BY score,c.id LIMIT 300 OFFSET ?')
        results, offset = [], 0
        seen_query_terms = set()
        minimum = len(original_terms) if len(original_terms) <= 2 else math.ceil(len(original_terms) / 2)
        doc_meta_cache: dict[str, tuple[dict, str, int]] = {}
        while True:
            rows = conn.execute(sql, (*params, offset)).fetchall()
            self.metrics['fts_candidates'] = self.metrics.get('fts_candidates', 0) + len(rows)
            for row in rows:
                doc_path = row['document_path']
                cached_doc = doc_meta_cache.get(doc_path)
                if cached_doc is None:
                    meta = json.loads(row['metadata_json'])
                    temporal = temporal_state(meta, day_date)
                    alias_matches = sum(
                        has_phrase(normalized_query, normalize(alias))
                        for alias in meta.get('aliases', []) if len(alias) >= 3
                    )
                    cached_doc = (meta, temporal, alias_matches)
                    doc_meta_cache[doc_path] = cached_doc
                else:
                    meta, temporal, alias_matches = cached_doc
                effective_status = row['effective']
                historical = effective_status == 'historical' or meta['kind'] == 'event'
                tier = 3 if effective_status in ('superseded', 'retracted', 'disputed') else 2 if historical else (
                    0 if row['record_id'] else 1)
                norm_title = normalize(row['title'])
                norm_body = normalize(row['body'])
                norm_aliases = normalize(row['aliases'])
                title_words = set(WORD_RE.findall(norm_title))
                haystack_words = title_words | set(WORD_RE.findall(norm_body)) | set(WORD_RE.findall(norm_aliases))
                matched_terms = original_terms & haystack_words
                seen_query_terms.update(matched_terms)
                overlap = len(matched_terms)
                if not alias_matches and overlap == 0:
                    continue
                title_terms = original_terms & title_words
                # Partial recall needs an anchor. A lone generic body token
                # ("page number" for "passport number") is not useful evidence.
                if not alias_matches and not title_terms and overlap < minimum:
                    continue
                body_phrase = has_phrase(norm_body, normalized_query)
                title_phrase = has_phrase(norm_title, normalized_query)
                result = {'id': row['record_id'], 'key': meta.get('key'), 'title': row['title'],
                          'path': doc_path, 'line': row['line_start'], 'digest': row['digest'],
                          'summary': meta.get('summary'), 'basis': meta['basis'], 'kind': meta['kind'],
                          'scope': meta.get('scope', 'global'), 'status': effective_status,
                          'freshness': temporal, 'observed_at': meta.get('observed_at'),
                          'recorded_at': meta.get('recorded_at'), 'actor': meta.get('actor', 'unknown'),
                          'sources': meta.get('sources', []),
                          'match': {'matched_terms': sorted(matched_terms),
                                    'missing_terms': sorted(original_terms - matched_terms),
                                    'title_terms': sorted(title_terms), 'alias': bool(alias_matches),
                                    'phrase': body_phrase,
                                    'partial': bool(original_terms - matched_terms),
                                    'note': 'Text match, not factual certainty.'},
                          '_rank': (int(effective_status == 'historical') if not history else 0,
                                    -alias_matches, -overlap, -int(title_phrase),
                                    -len(title_terms), tier, -int(meta['kind'] == 'state'),
                                    row['score'], -int(body_phrase),
                                    doc_path, row['ordinal'])}
                if detail == 'snippet':
                    result['body'] = row['body']
                elif detail == 'brief':
                    raw = meta.get('summary') or row['body']
                    result['body'] = bounded(raw, 1200)
                    result['content_origin'] = 'summary' if meta.get('summary') else 'passage'
                    result['content_truncated'] = result['body'] != raw
                    # Do not forward a second unbounded copy of a long summary.
                    if result.get('summary'):
                        result['summary'] = result['body']
                results.append(result)
            if len(rows) < 300:
                break
            offset += 300
        # Do not turn an unknown specific term into a result for a different
        # entity (e.g. "passport number" -> "student number"). Expansion is explicit.
        missing = original_terms - seen_query_terms
        self.metrics['unmatched_query_terms'] = sorted(missing)
        if missing and len(original_terms) <= 2:
            return []
        results.sort(key=lambda x: x['_rank'])
        unique = {}
        for result in results:
            identity = result['id'] or result['path']
            if identity not in unique:
                result.pop('_rank')
                unique[identity] = result
        selected = list(unique.values())[:limit]
        if selected:
            pending = self._pending_conflicts(conn, day)
            for result in selected:
                proposals = pending.get((result['scope'], result['key']))
                if proposals:
                    result.update(unresolved_conflicts=proposals, requires_reconciliation=True)
        self.metrics['results_selected'] = len(selected)
        return selected

    def _pending_conflicts(self, conn, day):
        rows = conn.execute("SELECT path,record_id,metadata_json FROM documents WHERE status='disputed' AND "
                            + _active_temporal_sql(), (day, day, day)).fetchall()
        documents, states, target_ids = [], {}, []
        for row in rows:
            meta = json.loads(row['metadata_json'])
            documents.append(Document(row['path'], '', meta, '', 1))
            states[row['record_id']] = 'disputed'
            target_ids.extend(meta.get('conflicts_with', []))
        if target_ids:
            unique_targets = list(dict.fromkeys(target_ids))
            placeholders = ','.join('?' for _ in unique_targets)
            for target_row in conn.execute(
                    f'SELECT path,metadata_json FROM documents WHERE record_id IN ({placeholders})',
                    unique_targets):
                documents.append(Document(target_row['path'], '', json.loads(target_row['metadata_json']), '', 1))
        return conflict_targets(documents, states)

    def show(self, identifier: str, history=False):
        if '/' in identifier or identifier.endswith('.md'):
            try:
                resolved = str(self.files.read_alias(identifier))
            except ValueError:
                resolved = identifier
        else:
            resolved = identifier
        with self.ready(render=False) as (conn, _, _, _):
            pending = self._pending_conflicts(conn, self.today.isoformat())
            rows = conn.execute('SELECT path,digest,record_id,status,superseded_from FROM documents '
                                "WHERE record_id=? OR json_extract(metadata_json,'$.key')=? OR path=?",
                                (identifier, identifier, identifier)).fetchall()
            if not rows and resolved!=identifier:
                rows=conn.execute('SELECT path,digest,record_id,status,superseded_from FROM documents WHERE path=?',(resolved,)).fetchall()
            if not rows and resolved in ('data/memory_schedule.md', 'personal_app/data/memory_schedule.md') and str(self.files.read_alias('router/memory_schedule.md'))==resolved:
                rows=conn.execute('SELECT path,digest,record_id,status,superseded_from FROM documents WHERE path=?',('router/memory_schedule.md',)).fetchall()
            results = []
            for row in rows:
                doc = self._read(row['path'], row['record_id'] is not None)
                if doc.digest != row['digest']:
                    raise ValueError(f'Source changed after sync; retry: {doc.path}')
                bound = row['superseded_from']
                state = 'superseded' if bound is not None and bound <= self.today.isoformat() else row['status']
                if not history and (state not in ('active', 'disputed') or
                        temporal_state(doc.metadata, self.today) in ('future', 'out_of_period')):
                    continue
                results.append({'path': doc.path, 'digest': doc.digest, 'metadata': doc.metadata,
                                'effective_status': state, 'freshness': temporal_state(doc.metadata, self.today),
                                'body_line': doc.body_line, 'body': doc.body})
                from .evidence import record_snapshots
                snapshots, evidence_errors = record_snapshots(self.files, doc.metadata)
                if snapshots:
                    results[-1]['source_snapshots'] = snapshots
                if evidence_errors:
                    results[-1]['evidence_errors'] = evidence_errors
                physical=str(self.files.read_alias(doc.path))
                if physical!=doc.path:results[-1]['resolved_path']=physical
                proposals = pending.get((doc.metadata.get('scope', 'global'), doc.metadata.get('key')))
                if proposals:
                    results[-1].update(unresolved_conflicts=proposals, requires_reconciliation=True)
            if not results:
                raise ValueError(f'Memory not found: {identifier}')
            return sorted(results, key=lambda r: (r['metadata'].get('recorded_at', ''),
                                                  r['metadata'].get('id', r['path'])))

    def read(self, identifier, **options):
        from .reading import read
        return read(self, identifier, **options)

    def _sources(self, sources, directory, inherited=None):
        normalized, hashes = [], {}
        if not isinstance(sources, list) or not sources:
            raise ValueError('At least one source must be recorded')
        for source in sources:
            if not isinstance(source, str) or not source.strip():
                raise ValueError('Source must be a non-empty string')
            if URI_RE.match(source):
                if source.lower().startswith(('file:', 'data:')):
                    raise ValueError('file:/data: URIs are not allowed as new evidence')
                if source not in normalized:
                    normalized.append(source)
                continue
            path, sep, anchor = source.partition('#')
            absolute = Path(os.path.abspath(self.root / directory / path))
            relative = absolute.relative_to(self.root)
            if not relative.parts:
                raise ValueError(
                    f'New source outside allowed evidence paths: {source} '
                    '(use a URI such as conversation:<id> or https://..., or a path under sources/, facts/, projects/, episodes/, rules/, reference/, history/, memory/, knowledge/)'
                )
            canonical = self.files.read_alias(relative)
            if canonical != relative:
                relative = canonical
                absolute = self.root / relative
            if relative.parts[0] not in ('sources', 'facts', 'projects', 'episodes', 'rules', 'reference', 'history', 'memory', 'knowledge') and str(relative) not in ('router/memory_schedule.md', 'personal_app/data/memory_schedule.md', 'data/memory_schedule.md'):
                raise ValueError(
                    f'New source outside allowed evidence paths: {source} '
                    '(use a URI such as conversation:<id> or https://..., or a path under sources/, facts/, projects/, episodes/, rules/, reference/, history/, memory/, knowledge/)'
                )
            stored = os.path.relpath(absolute, self.root / directory) + (sep + anchor if sep else '')
            from .evidence import preserve_evidence, verified_snapshot
            try:
                raw, _ = self.files.read(relative)
            except FileNotFoundError:
                # A source moved out of the bank stays citable only through its archived snapshot.
                old_digest = (inherited or {}).get(stored)
                if not old_digest or verified_snapshot(self.files, old_digest) is None:
                    raise
                raw = None
            if stored not in normalized:
                normalized.append(stored)
            hashes[stored] = old_digest if raw is None else preserve_evidence(self.files, raw)
        return normalized, hashes

    def remember(self, *, key, title, text, topic, kind, basis, sources, scope='global',
                 previous=None, expected_digest=None, observed_at=None, valid_from=UNSET, valid_until=UNSET,
                 review_after=None, aliases=None, pinned=None, summary=None, retract=False,
                 boot_order=100, actor=None, conflicts_with=None, strict_state=False, allow_shrink=False):
        if previous is not None and (not isinstance(previous, str) or not previous.strip()):
            raise ValueError('previous must be a valid ID or None')
        if previous and (not isinstance(expected_digest, str) or not re.fullmatch('[0-9a-f]{64}', expected_digest)):
            raise ValueError('Revision requires --expected-digest from a prior show read')
        if aliases is not None and (not isinstance(aliases, (list, tuple)) or not all(isinstance(x, str) for x in aliases)):
            raise ValueError('aliases must be a list of strings')
        with self.lock():
            documents = self.load()
            chain_states = effective_states(documents)
            today_states = effective_states(documents, self.today)
            base = next((d for d in documents if d.id == previous), None) if previous else None
            alias_map = _project_alias_map(self.root)
            if previous is None:
                scope = canonicalize_scope(scope, key=key, root=self.root, alias_map=alias_map)
            heads = [doc for doc in documents if doc.metadata.get('key') == key and
                     doc.metadata.get('scope') == scope and chain_states.get(doc.id) not in ('superseded', 'historical')]
            state_warnings = []
            target_scope = canonicalize_scope(scope, key=key, root=self.root, alias_map=alias_map)
            promotes_to_state = previous is None or (base is not None and base.metadata.get('kind') != 'state')
            if promotes_to_state and kind == 'state' and not retract and not conflicts_with and str(target_scope).startswith('project:'):
                existing_states = [
                    doc for doc in documents
                    if doc.id and today_states.get(doc.id) == 'active'
                    and doc.metadata.get('kind') == 'state'
                    and doc.metadata.get('key') != key
                    and temporal_state(doc.metadata, self.today) not in ('future', 'out_of_period')
                    and canonicalize_scope(
                        doc.metadata.get('scope'),
                        key=doc.metadata.get('key', ''),
                        root=self.root,
                        alias_map=alias_map,
                    ) == target_scope
                ]
                if existing_states:
                    sample = ', '.join(f"{d.id} ({d.metadata.get('key')})" for d in existing_states[:3])
                    msg = (f"Scope {target_scope} already has active state records [{sample}]; "
                           f"prefer `revise` on the primary project state or use kind=fact/decision/event to avoid state fragmentation.")
                    if strict_state:
                        raise ValueError(msg)
                    state_warnings.append(msg)
            valid_from = base.metadata.get('valid_from') if valid_from is UNSET and base else (
                None if valid_from is UNSET else valid_from)
            valid_until = base.metadata.get('valid_until') if valid_until is UNSET and base else (
                None if valid_until is UNSET else valid_until)
            pinned = False if retract else (base.metadata.get('pinned', False) if base and pinned is None
                                           else bool(pinned))
            directory = Path(base.path).parent if base else default_directory(self.today, kind, key, topic)
            sources, source_digests = self._sources(
                sources, directory, base.metadata.get('source_digests') if base else None)
            identifier = uuid.uuid4().hex
            if review_after is None and kind in ('inference', 'state'):
                review_after = (self.today + timedelta(days=30 if kind == 'inference' else 7)).isoformat()
            from .hygiene import sanitize_aup_aliases, sanitize_aup_text
            title = sanitize_aup_text(title)
            summary = sanitize_aup_text(summary)
            aliases = sanitize_aup_aliases(aliases)
            text = sanitize_aup_text(text)
            if actor is not None and not isinstance(actor, str):
                raise ValueError('actor must be a string')
            clean_actor = (actor if actor is not None else os.environ.get('MEMORY_ACTOR') or '').strip() or 'unknown'
            meta = dict(id=identifier, key=key, scope=scope, title=title, topic=topic,
                        kind=kind, basis=basis, status='retracted' if retract else 'disputed' if conflicts_with else 'active',
                        recorded_at=now_iso(), observed_at=observed_at, valid_from=valid_from,
                        valid_until=valid_until, review_after=review_after, supersedes=previous,
                        sources=sources, source_digests=source_digests, aliases=aliases or [], pinned=pinned,
                        summary=summary, boot_order=boot_order, actor=clean_actor)
            if conflicts_with:
                meta['conflicts_with'] = conflicts_with
                if any(not any(d.id == target for d in documents) for target in conflicts_with):
                    raise ValueError('conflicts_with must reference existing record IDs')
            validate_metadata(meta, identifier)
            if not isinstance(text, str) or not text.strip():
                raise ValueError('Memory body cannot be empty')
            if previous:
                if base is None:
                    raise ValueError('Base ID not found; read source/audit before reconciling')
                if len(heads) != 1 or heads[0].id != previous or base.digest != expected_digest:
                    return self._conflict(documents, meta, text, directory, expected_digest, heads)
                old = base.metadata
                if old['basis'] == 'explicit' and basis == 'inferred':
                    raise ValueError('Inference cannot supersede an explicit statement')
                if old.get('pinned') and pinned and not summary:
                    raise ValueError('Revising a pinned core memory requires a new --summary')
                old_body = (base.body or '').strip()
                new_body = text.strip()
                if (not retract and not allow_shrink
                        and len(old_body) >= REVISE_SHRINK_MIN_CHARS
                        and len(new_body) < len(old_body) * REVISE_SHRINK_MIN_RATIO):
                    pct = int(round((len(new_body) / len(old_body)) * 100)) if old_body else 0
                    raise ValueError(
                        f'Revision body shrunk sharply ({len(old_body)} -> {len(new_body)} chars, {pct}% of previous revision {base.id}); '
                        f'read the full record via `myself.py memory show {base.id}` before revising so other sections are not lost, '
                        f'or pass `--allow-shrink` if the reduction is intentional.'
                    )
            elif heads:
                raise ValueError(f'Key already exists: {heads[0].id}; use revise with the base revision ID')
            relative = directory / (identifier + '.md')
            result = self._commit(documents, meta, text, relative)
            if state_warnings:
                result['warnings'] = state_warnings
            return result

    def _conflict(self, documents, proposed, text, directory, expected, heads):
        identifier = uuid.uuid4().hex
        target_dir = Path('episodes') / self.today.strftime('%Y/%m')
        sources = []
        for source in proposed['sources']:
            if URI_RE.match(source):
                sources.append(source)
            else:
                path, sep, anchor = source.partition('#')
                sources.append(os.path.relpath(self.root / directory / path, self.root / target_dir) +
                               (sep + anchor if sep else ''))
        source_digests = {new: proposed['source_digests'][old]
                          for old, new in zip(proposed['sources'], sources) if old in proposed['source_digests']}
        meta = dict(id=identifier, key='conflict.' + identifier, scope=proposed['scope'],
                    title='Conflict proposal: ' + proposed['title'], topic='conflicts', kind='event',
                    basis='reported', status='disputed', recorded_at=now_iso(), sources=sources,
                    source_digests=source_digests,
                    actor=proposed['actor'], conflict={'key': proposed['key'], 'expected_id': proposed['supersedes'],
                    'expected_digest': expected, 'current': [{'id': d.id, 'digest': d.digest} for d in heads],
                    'proposed_metadata': proposed, 'source_directory': str(directory)})
        relative = target_dir / (identifier + '.md')
        result = self._commit(documents, meta, text, relative)
        raise RevisionConflict(result)

    def _commit(self, documents, meta, text, relative):
        from .views import build_views
        validate_metadata(meta, meta['id'])
        encoded = encode_record(meta, text)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        proposed = Document(str(relative), digest, meta, text, 1)
        combined = documents + [proposed]
        states = effective_states(combined, self.today)
        try:
            build_views(self.root, combined, states, self.today)
        except ValueError:
            if not meta.get('conflict'):
                raise
            # Never lose a stale writer's evidence because a derived view is full.
            # The source is preserved, then the normal saved-ID error reports the pending view.
        try:
            self.files.write(relative, encoded)
        except OSError as exc:
            # Directory fsync can fail after replace has already published a complete source.
            try:
                published = hashlib.sha256(self.files.read(relative)[0]).hexdigest() == digest
            except (OSError, ValueError):
                published = False
            if published:
                raise ValueError(f"Record {meta['id']} saved at {relative}, but I/O finalization "
                                 f'failed: {exc}. Verify durability then run sync; do not add a duplicate.') from exc
            raise
        try:
            new_doc = self._read(str(relative))
            documents.append(new_doc)
            conn = self.connect()
            try:
                self._sync(conn, documents, states)
            finally:
                conn.close()
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise ValueError(f"Record {meta['id']} saved at {relative}, but index/views update failed: "
                             f'{exc}. Run sync; do not add a duplicate record.') from exc
        return {'id': meta['id'], 'digest': digest, 'path': str(relative), 'supersedes': meta.get('supersedes')}

    def audit(self, deletion_impact=None):
        from .diagnostics import audit
        return audit(self, deletion_impact)

    def doctor(self):
        self.sync()
        return self.audit()

    def harmonize(self, *, apply: bool = False) -> dict:
        """Audit and optionally migrate duplicate scopes & detect fragmented project states."""
        from .evidence import preserve_evidence
        from .views import build_views
        with self.lock():
            documents = self.load()
            states = effective_states(documents, self.today)
            managed_docs = [d for d in documents if d.id]
            alias_map = _project_alias_map(self.root)

            # Group revision chains by (scope, key)
            chains: dict[tuple[str, str], list[Document]] = {}
            for doc in managed_docs:
                chains.setdefault((doc.metadata.get('scope', 'global'), doc.metadata['key']), []).append(doc)

            active_heads = {
                (doc.metadata.get('scope', 'global'), doc.metadata['key']): doc.id
                for doc in managed_docs
                if states.get(doc.id) not in ('superseded', 'historical')
            }

            safe_migrations = []
            collisions = []
            planned_targets: set[tuple[str, str]] = set(active_heads.keys())

            for (old_scope, key), chain_docs in sorted(chains.items()):
                target_scope = canonicalize_scope(old_scope, key=key, root=self.root, alias_map=alias_map)
                if target_scope == old_scope:
                    continue
                has_non_historical = any(states.get(d.id) not in ('superseded', 'historical') for d in chain_docs)
                target_pair = (target_scope, key)
                if has_non_historical and target_pair in planned_targets:
                    collisions.append({
                        'key': key,
                        'from_scope': old_scope,
                        'to_scope': target_scope,
                        'existing_head_id': active_heads.get(target_pair),
                        'chain_ids': [d.id for d in chain_docs],
                    })
                    continue
                if has_non_historical:
                    planned_targets.add(target_pair)
                    active_heads[target_pair] = next(
                        (d.id for d in chain_docs if states.get(d.id) not in ('superseded', 'historical')),
                        chain_docs[-1].id,
                    )
                safe_migrations.append({
                    'key': key,
                    'from_scope': old_scope,
                    'to_scope': target_scope,
                    'document_ids': [d.id for d in chain_docs],
                    'paths': [d.path for d in chain_docs],
                })

            migrated_doc_count = 0
            if apply and safe_migrations:
                sim_docs = [
                    Document(
                        d.path,
                        d.digest,
                        copy.deepcopy(d.metadata) if d.id else d.metadata,
                        d.body,
                        d.body_line,
                        d.stat,
                    )
                    for d in documents
                ]
                sim_managed = [d for d in sim_docs if d.id]
                sim_by_id = {d.id: d for d in sim_managed}
                new_digest_by_rel: dict[str, str] = {}
                planned_writes: dict[str, str] = {}

                for item in safe_migrations:
                    for doc_id in item['document_ids']:
                        sdoc = sim_by_id[doc_id]
                        sdoc.metadata['scope'] = item['to_scope']
                        validate_metadata(sdoc.metadata, sdoc.id)
                        encoded = encode_record(sdoc.metadata, sdoc.body)
                        sdoc.digest = hashlib.sha256(encoded.encode('utf-8')).hexdigest()
                        new_digest_by_rel[sdoc.path] = sdoc.digest
                        planned_writes[sdoc.path] = encoded
                        migrated_doc_count += 1

                # Fixed-point cascade refresh of source_digests across multi-hop chains (C -> B -> A).
                max_iters = len(sim_managed) + 1
                for iteration in range(max_iters):
                    progressed = False
                    for sdoc in sim_managed:
                        src_digests = sdoc.metadata.get('source_digests')
                        if not isinstance(src_digests, dict) or not src_digests:
                            continue
                        doc_dir = (self.root / sdoc.path).parent
                        changed_ref = False
                        for src_ref in list(src_digests.keys()):
                            if URI_RE.match(src_ref):
                                continue
                            rel_part = src_ref.split('#', 1)[0]
                            try:
                                rel_candidate = Path(os.path.abspath(doc_dir / rel_part)).relative_to(self.root)
                                target_rel = str(self.files.read_alias(rel_candidate))
                            except ValueError:
                                continue
                            if (
                                target_rel != sdoc.path
                                and target_rel in new_digest_by_rel
                                and src_digests[src_ref] != new_digest_by_rel[target_rel]
                            ):
                                src_digests[src_ref] = new_digest_by_rel[target_rel]
                                changed_ref = True
                        if changed_ref:
                            validate_metadata(sdoc.metadata, sdoc.id)
                            encoded = encode_record(sdoc.metadata, sdoc.body)
                            sdoc.digest = hashlib.sha256(encoded.encode('utf-8')).hexdigest()
                            new_digest_by_rel[sdoc.path] = sdoc.digest
                            planned_writes[sdoc.path] = encoded
                            progressed = True
                    if not progressed:
                        break
                    if iteration == max_iters - 1:
                        raise ValueError('Circular source_digests reference detected during harmonization')

                # Validate derived views in memory before mutating any canonical files on disk.
                sim_states = effective_states(sim_docs, self.today)
                build_views(self.root, sim_docs, sim_states, self.today)

                for rel_path, encoded in planned_writes.items():
                    raw_old, _ = self.files.read(rel_path)
                    preserve_evidence(self.files, raw_old)
                    self.files.write(Path(rel_path), encoded)

                documents = self.load()
                states = effective_states(documents, self.today)
                conn = self.connect()
                try:
                    self._sync(conn, documents, states)
                finally:
                    conn.close()

            # Compute active state fragmentation per canonical project scope
            states_by_project: dict[str, list[dict]] = {}
            for doc in documents:
                if (
                    not doc.id
                    or states.get(doc.id) != 'active'
                    or doc.metadata.get('kind') != 'state'
                    or temporal_state(doc.metadata, self.today) in ('future', 'out_of_period')
                ):
                    continue
                c_scope = canonicalize_scope(
                    doc.metadata.get('scope'),
                    key=doc.metadata.get('key', ''),
                    root=self.root,
                    alias_map=alias_map,
                )
                if c_scope.startswith('project:'):
                    states_by_project.setdefault(c_scope, []).append({
                        'id': doc.id,
                        'key': doc.metadata.get('key'),
                        'scope': doc.metadata.get('scope'),
                        'title': doc.metadata.get('title'),
                        'observed_at': doc.metadata.get('observed_at'),
                        'path': doc.path,
                    })
            fragmented_states = {
                scope: sorted(items, key=lambda x: (x.get('observed_at') or '', x['key']))
                for scope, items in sorted(states_by_project.items())
                if len(items) > 1
            }
            superseded_count = sum(1 for d in documents if d.id and states.get(d.id) == 'superseded')

            return {
                'ok': True,
                'applied': bool(apply),
                'migrated_chains': len(safe_migrations) if apply else 0,
                'migrated_documents': migrated_doc_count,
                'pending_scope_migrations': 0 if apply else len(safe_migrations),
                'safe_scope_migrations': safe_migrations,
                'scope_key_collisions': collisions,
                'fragmented_project_states': fragmented_states,
                'superseded_count': superseded_count,
            }

    def rebuild(self):
        with self.lock():
            documents = self.load()
            states = effective_states(documents, self.today)
            temporary = '.rebuild-' + uuid.uuid4().hex + '.sqlite3'
            conn = None
            try:
                conn = self.connect(temporary)
                stats = self._sync(conn, documents, states)
                if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Replacement index failed integrity check')
                conn.execute("INSERT INTO search(search,rank) VALUES('integrity-check',1)")
                conn.commit()
            except BaseException:
                if conn is not None:
                    conn.close()
                try:
                    os.unlink(temporary, dir_fd=self._index_fd)
                except FileNotFoundError:
                    pass
                raise
            conn.close()
            # Ensure the replacement is durable before publishing its name.
            fd = os.open(temporary, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=self._index_fd)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            for suffix in ('-wal', '-shm', '-journal'):
                try:
                    self.files.stat('.index/memory.sqlite3' + suffix)
                except FileNotFoundError:
                    continue
                raise ValueError('Stale SQLite sidecar files still exist; check recovery before rebuild')
            os.replace(temporary, 'memory.sqlite3', src_dir_fd=self._index_fd, dst_dir_fd=self._index_fd)
            os.fsync(self._index_fd)
            return stats
