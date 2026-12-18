"""Derived compact views. Never store manually edited duplicate facts."""
from datetime import date
import hashlib
import os
import re

from .store import conflict_targets, temporal_state
from .filesystem import BankFiles


BOOT_LIMIT = 8192
ACTIVE_LIMIT = 2048
CHILD_LIMIT = 2048
# Required constraints for child sessions (docs/protocol/DELEGATION.md); missing keys are skipped.
CHILD_KEYS = ('preferences.child_sessions', 'preferences.workflow')
GENERATOR_VERSION = 9
STAMP = '<!-- memory-engine:v2 sha256={digest} -->\n'
_OWNER_TITLE_RE = re.compile(
    r'^(?:identitas(?:\s+dan\s+alias)?|profil|identity(?:\s+and\s+aliases)?|profile)(?:\s+of)?\s+(.+)$',
    re.IGNORECASE,
)


def resolve_owner_name(active_documents) -> str:
    """Resolve owner name from active identity.aliases fact (or env/User fallback)."""
    for doc in active_documents:
        m = doc.metadata
        if m.get('key') == 'identity.aliases' and m.get('scope', 'global') == 'global':
            explicit_owner = str(m.get('owner_name') or '').strip()
            if explicit_owner:
                return explicit_owner
            title = str(m.get('title') or '').strip()
            match = _OWNER_TITLE_RE.match(title)
            if match and match.group(1).strip():
                return match.group(1).strip()
            aliases = m.get('aliases') or []
            if aliases and str(aliases[0]).strip():
                return str(aliases[0]).strip()
    return (os.environ.get('MYSELF_OWNER_NAME') or '').strip() or 'User'


def boot_usage(text, limit=BOOT_LIMIT):
    """Core context size meter; report-only, never written into boot so core hash stays stable."""
    used = len(text.encode())
    sections = [(part.splitlines()[0][3:].strip(), len(part.encode()))
                for part in re.split(r'(?m)^(?=## )', text)[1:]]
    average = round(sum(size for _, size in sections) / len(sections)) if sections else 0
    # Warn when remaining capacity is below two average sections rather than a fixed percentage.
    return {'bytes': used, 'limit': limit, 'remaining': limit - used,
            'percent': round(used * 100 / limit, 1), 'average_section': average,
            'warning': limit - used < 2 * average,
            'largest': sorted(sections, key=lambda item: -item[1])[:3]}


def format_boot_usage(usage):
    number = lambda value: f'{value:,}'
    percent = f"{usage['percent']:g}"
    line = (f"boot: {number(usage['bytes'])}/{number(usage['limit'])} bytes ({percent}%)"
            f" · remaining {number(usage['remaining'])}")
    if usage['warning']:
        line += (f" · warning: remaining < 2 average sections (~{number(usage['average_section'])} bytes)"
                 '\nlargest: ' + ' · '.join(f'{title} {number(size)}' for title, size in usage['largest']))
    return line


def build_views(root, documents, states, today: date):
    active = [d for d in documents if states.get(d.id) == 'active']
    active.sort(key=lambda d: (d.metadata.get('boot_order', 100), d.metadata['key']))
    core = [d for d in active if d.metadata.get('pinned') and
            temporal_state(d.metadata, today) not in ('future', 'out_of_period')]
    pending = conflict_targets(documents, states, today)
    proposal_ids = {identifier for d in core for identifier in
                    pending.get((d.metadata['scope'], d.metadata['key']), [])}
    core_digest = hashlib.sha256(''.join(f'{d.id}:{d.digest}\n' for d in core + sorted(
        (d for d in documents if d.id in proposal_ids), key=lambda d: d.id)).encode()).hexdigest()
    owner = resolve_owner_name(active)
    boot = [f'<!-- core-sources-sha256={core_digest} -->', f'# Core context: {owner}', '',
            f'> Derived view, checked {today.isoformat()}. Edit sources via myself.py memory, not this file.',
            '> Check date is not a re-confirmation date for all facts. Required rules: ../AGENTS.md.', '']
    for doc in core:
        m = doc.metadata
        when = m.get('observed_at') or 'unknown source date'
        freshness = temporal_state(m, today)
        boot.extend([f"## {m['title']}", '', m['summary'], '',
                     f"Source: [{m['key']}](../{doc.path}) · {m['basis']} · {when} · {freshness}.", ''])
        proposals = pending.get((m['scope'], m['key']))
        if proposals:
            boot.extend([f'Disputed: {len(proposals)} proposals, including {proposals[0]}. '
                         'Do not pick a value by writer order; read proposals and reconcile.', ''])
    text = '\n'.join(boot)
    if len(text.encode()) > BOOT_LIMIT:
        raise ValueError(f'Core context exceeds {BOOT_LIMIT} bytes; shorten source summaries before continuing\n'
                         + format_boot_usage(boot_usage(text)))
    # Validate all views before replacing any file on disk.
    outputs = {root / 'views/boot.md': text}
    current = [d for d in active if d.metadata['kind'] == 'state' and
               temporal_state(d.metadata, today) not in ('future', 'out_of_period')]
    state_lines = ['# Last known active state', '',
                   f'> Checked {today.isoformat()}; each status reflects its source date rather than live confirmation.', '']
    for doc in current:
        m = doc.metadata
        when = m.get('observed_at') or 'unknown source date'
        title = ' '.join(str(m['title']).split())
        summary = ' '.join(str(m.get('summary') or m['title']).split())
        line = (f"- **{title}** ({when}; {temporal_state(m, today)}): "
                f"{summary} [{m['key']}](../{doc.path})\n")
        if len(('\n'.join(state_lines) + line).encode()) > ACTIVE_LIMIT - 300:
            continue
        state_lines.append(line.rstrip())
    state_lines.extend(['', 'Details and sources: `python3 myself.py context "project or task status"`.',
                        'Current schedule/tasks: run `python3 myself.py router today`. Never mark done without evidence.', ''])
    outputs[root / 'views/active_state.md'] = '\n'.join(state_lines)
    by_key = {d.metadata['key']: d for d in active if d.metadata['scope'] == 'global' and
              temporal_state(d.metadata, today) not in ('future', 'out_of_period')}
    child = ['# Child session constraints', '',
             f'> Derived view, checked {today.isoformat()}. For sessions spawned by a parent agent; '
             'not a replacement for the briefing. Delegation rules: `docs/protocol/DELEGATION.md`.', '']
    for key in CHILD_KEYS:
        if key in by_key:
            m = by_key[key].metadata
            child.extend([f"## {m['title']}", '', m.get('summary') or m['title'], '',
                          f"Source: [{m['key']}](../{by_key[key].path}) · {m['basis']} · "
                          f"{m.get('observed_at') or 'unknown source date'}.", ''])
    child.extend(['## Report', '',
                  'Write results, evidence, constraints, and memory proposals (key, text, basis, source) to the path from the parent. '
                  'Do not write memory without explicit --delegated authorization.', ''])
    outputs[root / 'views/child.md'] = '\n'.join(child)
    if len(outputs[root / 'views/child.md'].encode()) > CHILD_LIMIT:
        raise ValueError(f'views/child.md exceeds {CHILD_LIMIT} bytes; shorten its source summaries')
    if len(outputs[root / 'views/active_state.md'].encode()) > ACTIVE_LIMIT:
        raise ValueError('views/active_state.md exceeds the 2 KB limit')
    mappings = {
        'profile.md': (f'{owner} Profile', lambda d: d.metadata['topic'] in ('identity', 'personal')),
        'preferences.md': (f'{owner} Preferences', lambda d: d.metadata['kind'] == 'preference'),
        'projects.md': ('Project Index', lambda d: d.metadata['key'].startswith('project.')),
        'finance.md': ('Financial Memory', lambda d: d.metadata['topic'] == 'finance'),
        'interests.md': (f'{owner} Interests', lambda d: d.metadata['topic'] == 'interests'),
        'pending_questions.md': ('Open Questions', lambda d: d.metadata['key'] == 'personal.pending_questions'),
    }
    for filename, (title, predicate) in mappings.items():
        lines = [f'# {title}', '', '> Compatibility index generated from canonical sources.',
                 '> Session start: read [core context](boot.md); open details on demand.', '']
        for doc in active:
            if predicate(doc):
                lines.append(f"- [{doc.metadata['title']}](../{doc.path}) — `{doc.metadata['key']}`.")
        lines.extend(['', 'Search: `python3 myself.py context "question"`.',
                      'Updates: see protocol `docs/protocol/PROTOCOL.md`.', ''])
        outputs[root / 'views' / filename] = '\n'.join(lines)
    outputs[root / 'views/log_history.md'] = '\n'.join([
        '# Interaction History Index', '',
        '> Events are stored per file under episodes/YYYY/MM/. No monolithic log needs to be loaded.', '',
        '- Search history: `python3 myself.py memory search "topic" --history`.',
        '- Trace changes for one record: `python3 myself.py memory history <key>`.',
        '- [Migrated episodes](../episodes/).',
        '- [Legacy archive](../history/archive/).',
        '- [Migration audit and original sources](../sources/migrations/).', '',
        'Record new events with `remember --kind event`; changing facts/preferences use `revise`.', ''])
    outputs = {path: STAMP.format(digest=hashlib.sha256(content.encode()).hexdigest()) + content
               for path, content in outputs.items()}
    if len(outputs[root / 'views/boot.md'].encode()) > BOOT_LIMIT:
        raise ValueError(f'Core context exceeds {BOOT_LIMIT} bytes including generator stamp\n'
                         + format_boot_usage(boot_usage(outputs[root / 'views/boot.md'])))
    if len(outputs[root / 'views/active_state.md'].encode()) > ACTIVE_LIMIT:
        raise ValueError('views/active_state.md exceeds the 2 KB limit including generator stamp')
    if len(outputs[root / 'views/child.md'].encode()) > CHILD_LIMIT:
        raise ValueError(f'views/child.md exceeds {CHILD_LIMIT} bytes including generator stamp')
    return outputs


def render_views(root, documents, states, today: date):
    outputs = build_views(root, documents, states, today)
    files = BankFiles(root)
    marker = root / 'views/.managed'
    try:
        files.read(marker)
        managed = True
    except FileNotFoundError:
        managed = False
    existing_outputs = {}
    for path in outputs:
        try:
            existing = files.read(path)[0].decode('utf-8')
        except FileNotFoundError:
            continue
        existing_outputs[path] = existing
        match = re.match(r'\A<!-- memory-engine:v2 sha256=([0-9a-f]{64}) -->\n', existing)
        if match:
            valid = hashlib.sha256(existing[match.end():].encode()).hexdigest() == match[1]
        else:
            valid = not managed
        if not valid:
            raise ValueError(f'View edited outside generator: {path}. Edit source via memory.py or restore before syncing.')
    for path, content in outputs.items():
        if existing_outputs.get(path) != content:
            files.write(path, content)
    if not managed:
        files.write(marker, 'memory-engine-v2\n')
    return {**outputs, marker: 'memory-engine-v2\n'}
