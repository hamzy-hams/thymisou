"""Read-only full audit. Never repairs the live index or canonical documents."""
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from .store import URI_RE, build_chunk_rows, effective_states, revision_bounds, temporal_state
from .views import build_views
from .evidence import verified_snapshot
from .hygiene import find_aup_sensitive_terms


def _strip_code_from_markdown(text: str) -> str:
    """Exclude fenced code blocks and inline code spans when scanning prose links."""
    kept: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        m = re.match(r'^\s{0,3}(`{3,}|~{3,})', line)
        if m:
            tok = m[1]
            if fence is None:
                fence = tok
            elif tok[0] == fence[0] and len(tok) >= len(fence):
                fence = None
            continue
        if fence is None:
            kept.append(re.sub(r'`[^`\n]*`', '', line))
    return '\n'.join(kept)


def _project_repo_map(root: Path) -> dict[str, Path]:
    if os.environ.get('MYSELF_IGNORE_LOCAL_TOOLS', '').strip().casefold() in ('1', 'true', 'yes'):
        return {}
    catalog = root / 'rules' / 'tools.local.json'
    if not catalog.is_file():
        catalog = root / 'memory' / 'tools.local.json'
    if not catalog.is_file():
        return {}
    try:
        data = json.loads(catalog.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    raw_projects = data.get('project_catalogs')
    if not isinstance(raw_projects, dict):
        return {}
    mapping: dict[str, Path] = {}
    for key, entry in raw_projects.items():
        if not isinstance(entry, dict) or not entry.get('repo_path'):
            continue
        repo = Path(str(entry['repo_path'])).expanduser()
        mapping[str(key).casefold()] = repo
        mapping[repo.name.casefold()] = repo
        aliases = entry.get('aliases')
        if isinstance(aliases, (list, tuple)):
            for alias in aliases:
                if isinstance(alias, str) and alias.strip():
                    mapping[alias.strip().casefold()] = repo
    return mapping


def audit(store, deletion_impact=None):
    with store.lock():
        report = {'errors': [], 'missing_sources': [], 'unverifiable_sources': [], 'legacy_external_sources': [],
                  'session_references': [], 'verified_repo_sources': [],
                  'changed_sources': [], 'broken_links': [], 'active_broken_links': [],
                  'historical_broken_links': [], 'verified_archived_sources': [],
                  'unresolved_changed_sources': [], 'unresolved_missing_sources': [], 'unindexed': [],
                  'orphan_index_paths': [], 'changed_hashes': [], 'stale_views': [],
                  'metadata_mismatches': [], 'chunk_mismatches': [], 'filter_mismatches': [],
                  'conflicts': [], 'aup_sensitive_terms': [], 'sqlite': 'missing', 'fts': 'unchecked'}
        repo_map = _project_repo_map(store.root)
        documents = []
        try:
            for path, _, managed in store._paths():
                try:
                    documents.append(store._read(path, managed))
                except (ValueError, OSError, UnicodeError) as exc:
                    report['errors'].append(f'{path}: {exc}')
        except (ValueError, OSError) as exc:
            report['errors'].append(str(exc))
        states = {}
        try:
            states = effective_states(documents, store.today)
        except ValueError as exc:
            report['errors'].append(str(exc))
        by_id = {d.id: d for d in documents if d.id}
        source_hash_cache = {}
        snapshot_cache = {}
        archived_labels = set()
        archived_missing_messages = set()
        for doc in documents:
            directory = (store.root / doc.path).parent
            for source in doc.metadata.get('sources', []):
                label = f'{doc.path}: {source}'
                scheme_match = re.match(r'^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$', source)
                if scheme_match:
                    scheme = scheme_match.group(1).casefold()
                    rest = scheme_match.group(2).split('#', 1)[0].lstrip('/')
                    if scheme in ('conversation', 'agy', 'session', 'chat', 'user'):
                        report['session_references'].append(label)
                        continue
                    if scheme == 'repo' and '/' in rest:
                        repo_key, rel_sub = rest.split('/', 1)
                        repo_root = repo_map.get(repo_key.casefold())
                        if repo_root is not None and rel_sub and repo_root.exists():
                            try:
                                resolved_repo = repo_root.resolve()
                                resolved_target = (resolved_repo / rel_sub).resolve()
                                in_repo = resolved_target.is_relative_to(resolved_repo)
                            except OSError:
                                in_repo = False
                            if in_repo and resolved_target.exists():
                                report['verified_repo_sources'].append(label)
                            else:
                                report['missing_sources'].append(label)
                            continue
                    report['unverifiable_sources'].append(label)
                    continue
                target = directory / source.split('#', 1)[0]
                expected = doc.metadata.get('source_digests', {}).get(source)
                snapshot = None
                if expected:
                    try:
                        if expected not in snapshot_cache:
                            snapshot_cache[expected] = verified_snapshot(store.files, expected)
                        snapshot = snapshot_cache[expected]
                    except (ValueError, OSError) as exc:
                        report['errors'].append(f'{label}: {exc}')
                origin_state = 'available'
                missing_message = None
                try:
                    absolute = Path(os.path.abspath(target))
                    if not absolute.is_relative_to(store.root):
                        if not absolute.is_symlink() and absolute.is_file():
                            report['legacy_external_sources'].append(label)
                            if expected:
                                raw_ext = absolute.read_bytes()
                                if hashlib.sha256(raw_ext).hexdigest() != expected:
                                    report['changed_sources'].append(label)
                                    origin_state = 'changed'
                        else:
                            report['missing_sources'].append(label)
                            origin_state = 'missing'
                    else:
                        relative = absolute.relative_to(store.root)
                        if str(relative) not in source_hash_cache:
                            raw, _ = store.files.read(relative)
                            source_hash_cache[str(relative)] = hashlib.sha256(raw).hexdigest()
                        if expected and source_hash_cache[str(relative)] != expected:
                            report['changed_sources'].append(label)
                            origin_state = 'changed'
                except (ValueError, OSError) as exc:
                    missing_message = label + f' ({exc})'
                    report['missing_sources'].append(missing_message)
                    origin_state = 'missing'
                if snapshot and origin_state in ('changed', 'missing'):
                    archived_labels.add(label)
                    if missing_message is not None:
                        archived_missing_messages.add(missing_message)
                    report['verified_archived_sources'].append({
                        'reference': label, 'snapshot': snapshot, 'sha256': expected,
                        'origin_state': origin_state, 'record_status': states.get(doc.id, 'reference')})
            if states.get(doc.id) == 'disputed':
                report['conflicts'].append(doc.id)
            if states.get(doc.id) == 'active':
                combined_text = ' '.join([
                    str(doc.metadata.get('title', '')),
                    str(doc.metadata.get('summary', '')),
                    ' '.join(doc.metadata.get('aliases', []) or []),
                    doc.body,
                ])
                flagged = find_aup_sensitive_terms(combined_text)
                if flagged:
                    report['aup_sensitive_terms'].append(f"{doc.path}: {', '.join(flagged)}")
            for target in doc.metadata.get('conflicts_with', []):
                if target not in by_id:
                    report['errors'].append(f'{doc.path}: missing conflicts_with target: {target}')
            # Absolute machine paths are pointers, not bank-owned resources.
            prose = _strip_code_from_markdown(doc.body)
            for link in re.findall(r'\[[^\]]*\]\(([^\s)]+)\)', prose):
                if link.startswith(('#', '/', '~')) or URI_RE.match(link):
                    continue
                target = directory / link.split('#', 1)[0]
                try:
                    relative = Path(os.path.abspath(target)).relative_to(store.root)
                except ValueError:
                    continue  # Links into project repositories remain external pointers.
                try:
                    resolved = store.files.read_alias(relative) if relative.parts else relative
                except ValueError as exc:
                    report['errors'].append(f'{doc.path}: {exc}')
                    continue
                if resolved != relative:
                    target = store.root / resolved
                if target.is_symlink() or not target.exists():
                    label = f'{doc.path}: {link}'
                    report['broken_links'].append(label)
                    bucket = ('historical_broken_links' if states.get(doc.id) in
                              ('superseded', 'retracted', 'historical') else 'active_broken_links')
                    report[bucket].append(label)
        try:
            store.files.stat('.index/memory.sqlite3')
            conn = sqlite3.connect(f'file:/proc/self/fd/{store._index_fd}/memory.sqlite3?mode=ro', uri=True)
            try:
                report['sqlite'] = conn.execute('PRAGMA integrity_check').fetchone()[0]
                indexed = dict(conn.execute('SELECT path,digest FROM documents'))
                current = {d.path: d.digest for d in documents}
                report['unindexed'] = sorted(current.keys() - indexed.keys())
                report['orphan_index_paths'] = sorted(indexed.keys() - current.keys())
                report['changed_hashes'] = sorted(p for p in current.keys() & indexed.keys()
                                                 if current[p] != indexed[p])
                cached = dict(conn.execute('SELECT path,metadata_json FROM documents'))
                for doc in documents:
                    if doc.path in cached and json.loads(cached[doc.path]) != doc.metadata:
                        report['metadata_mismatches'].append(doc.path)
                try:
                    bounds = revision_bounds(documents)
                    filters = {row[0]: row[1:] for row in conn.execute(
                        'SELECT path,scope,kind,basis,status,superseded_from,valid_from,valid_until FROM documents')}
                    for doc in documents:
                        m = doc.metadata
                        expected = (m.get('scope', 'global'), m['kind'], m['basis'], m['status'],
                                    bounds.get(doc.id), m.get('valid_from'), m.get('valid_until'))
                        if doc.path in filters and filters[doc.path] != expected:
                            report['filter_mismatches'].append(doc.path)
                except ValueError as exc:
                    report['errors'].append(f'filters: {exc}')
                def expected_chunks():
                    for doc in sorted(documents, key=lambda d: d.path):
                        yield from build_chunk_rows(doc)
                actual = conn.execute('SELECT document_path,ordinal,title,body,aliases,topic,line_start '
                                      'FROM chunks ORDER BY document_path,ordinal')
                mismatches = set()
                expected_iterator = iter(expected_chunks())
                expected, found = next(expected_iterator, None), next(actual, None)
                while expected is not None or found is not None:
                    if found is None or (expected is not None and expected[:2] < found[:2]):
                        mismatches.add(expected[0])
                        expected = next(expected_iterator, None)
                    elif expected is None or found[:2] < expected[:2]:
                        mismatches.add(found[0])
                        found = next(actual, None)
                    else:
                        if expected != found:
                            mismatches.add(expected[0])
                        expected, found = next(expected_iterator, None), next(actual, None)
                report['chunk_mismatches'] = sorted(mismatches)
                # FTS integrity command writes. Run it against a disposable backup, never live DB.
                with tempfile.TemporaryDirectory(prefix='memory-audit-') as folder:
                    clone = sqlite3.connect(str(Path(folder) / 'index.sqlite3'))
                    try:
                        conn.backup(clone)
                        clone.execute("INSERT INTO search(search,rank) VALUES('integrity-check',1)")
                        report['fts'] = 'ok'
                    finally:
                        clone.close()
            finally:
                conn.close()
        except (ValueError, OSError, sqlite3.Error) as exc:
            report['errors'].append(f'index: {exc}')
        if states or not by_id:
            try:
                outputs = build_views(store.root, documents, states, store.today)
                for path, text in outputs.items():
                    rel_view = str(path.relative_to(store.root))
                    try:
                        if store.files.read(path)[0].decode() != text:
                            report['stale_views'].append(rel_view)
                    except FileNotFoundError:
                        report['stale_views'].append(rel_view)
                    except (ValueError, OSError, UnicodeError) as exc:
                        report['errors'].append(f'views ({rel_view}): {exc}')
            except (ValueError, OSError) as exc:
                report['errors'].append(f'views: {exc}')
        report['documents'] = len(documents)
        report['records'] = len(by_id)
        report['active'] = sum(s == 'active' for s in states.values())
        report['needs_review'] = [d.id for d in documents if states.get(d.id) == 'active' and
                                  temporal_state(d.metadata, store.today) == 'needs_review']
        if deletion_impact:
            selected = [d for d in documents if d.metadata.get('key') == deletion_impact or d.id == deletion_impact]
            keys = {(d.metadata['key'], d.metadata['scope']) for d in selected}
            chain = [d for d in documents if (d.metadata.get('key'), d.metadata.get('scope')) in keys]
            paths = {d.path for d in chain}
            report['deletion_impact'] = {'canonical_paths': sorted(paths),
                'sources': sorted({s for d in chain for s in d.metadata['sources']}),
                'note': 'Read-only. Revisions, shared sources, snapshots and backups need separate review; no deletion performed.'}
        report['unresolved_changed_sources'] = [label for label in report['changed_sources']
                                                if label not in archived_labels]
        report['unresolved_missing_sources'] = [label for label in report['missing_sources']
                                                if label not in archived_missing_messages]
        failures = ('errors', 'unresolved_missing_sources', 'unresolved_changed_sources', 'unindexed', 'orphan_index_paths',
                    'metadata_mismatches', 'chunk_mismatches', 'filter_mismatches',
                    'changed_hashes', 'stale_views', 'conflicts')
        report['ok'] = report['sqlite'] == 'ok' and report['fts'] == 'ok' and not any(report[k] for k in failures)
        # Broken prose links are warnings: legacy records intentionally link into archived layouts.
        return report


_COMPACT_COUNT_FIELDS = (
    'verified_archived_sources',
    'session_references',
    'verified_repo_sources',
    'legacy_external_sources',
    'changed_sources',
    'missing_sources',
    'broken_links',
    'historical_broken_links',
)


def summarize_audit(report: dict) -> dict:
    """Summarize audit/doctor report for compact default CLI output."""
    out = {
        'ok': report.get('ok'),
        'mode': 'compact',
        'sqlite': report.get('sqlite'),
        'fts': report.get('fts'),
        'documents': report.get('documents'),
        'records': report.get('records'),
        'active': report.get('active'),
        'errors': report.get('errors', []),
        'conflicts': report.get('conflicts', []),
        'needs_review': report.get('needs_review', []),
        'unresolved_missing_sources': report.get('unresolved_missing_sources', []),
        'unresolved_changed_sources': report.get('unresolved_changed_sources', []),
        'unindexed': report.get('unindexed', []),
        'orphan_index_paths': report.get('orphan_index_paths', []),
        'changed_hashes': report.get('changed_hashes', []),
        'stale_views': report.get('stale_views', []),
        'metadata_mismatches': report.get('metadata_mismatches', []),
        'chunk_mismatches': report.get('chunk_mismatches', []),
        'filter_mismatches': report.get('filter_mismatches', []),
        'active_broken_links': report.get('active_broken_links', []),
        'aup_sensitive_terms': report.get('aup_sensitive_terms', []),
    }
    unverifiable = report.get('unverifiable_sources', [])
    if len(unverifiable) <= 15:
        out['unverifiable_sources'] = unverifiable
    else:
        out['unverifiable_sources_count'] = len(unverifiable)
        out['unverifiable_sources_sample'] = unverifiable[:10]
    if 'deletion_impact' in report:
        out['deletion_impact'] = report['deletion_impact']
    out['counts'] = {key: len(report.get(key, [])) for key in _COMPACT_COUNT_FIELDS}
    out['hint'] = 'Compact default output; pass --full for the complete source/reference list.'
    return out


def summarize_harmonize(report: dict) -> dict:
    """Summarize harmonize output for compact default CLI output."""
    safe_migs = report.get('safe_scope_migrations', [])
    frag = report.get('fragmented_project_states', {})
    frag_summary = {
        scope: {
            'count': len(items),
            'keys': [item.get('key') for item in items[:10]],
        }
        for scope, items in frag.items()
    }
    return {
        'ok': report.get('ok'),
        'mode': 'compact',
        'applied': report.get('applied'),
        'migrated_chains': report.get('migrated_chains', 0),
        'migrated_documents': report.get('migrated_documents', 0),
        'pending_scope_migrations': report.get('pending_scope_migrations', 0),
        'safe_scope_migrations_count': len(safe_migs),
        'safe_scope_migrations': safe_migs[:10],
        'scope_key_collisions': report.get('scope_key_collisions', []),
        'fragmented_project_states_scopes': len(frag),
        'fragmented_project_states_items': sum(len(items) for items in frag.values()),
        'fragmented_project_states': frag_summary,
        'superseded_count': report.get('superseded_count', 0),
        'hint': 'Compact default output; pass --full for the complete list.',
    }
