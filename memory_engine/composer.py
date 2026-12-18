"""Compose personal knowledge and optional operational plans without duplicating ownership."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from zoneinfo import ZoneInfo

from .store import Store, bounded
from .output import shorten_item
from .tools_catalog import resolve_global_tools, resolve_project_tools

try:
    from personal_app.planning.context import read_snapshot as _read_router_snapshot
    from personal_app.tracking.observations import context_snapshot as _read_activity_snapshot
except ImportError:
    _read_router_snapshot = None
    _read_activity_snapshot = None

JAKARTA = ZoneInfo('Asia/Jakarta')
SCHEMA = 'myself.context/v1'
PROFILES = ('full', 'focused', 'memory-only')


def _empty_router(fetched: str) -> dict:
    return {
        'status': 'not_installed',
        'source': {'path': None, 'kind': 'router', 'fetched_at': fetched,
                   'observed_at': None, 'config_state': 'not_installed', 'config_revision': None},
        'revision': None,
        'today': [],
        'current': [],
        'next': None,
        'tasks': [],
        'selected_task': None,
        'omitted_tasks': 0,
        'routines': [],
        'warnings': [],
    }


def _empty_activity(fetched: str) -> dict:
    return {
        'status': 'not_installed',
        'source': None,
        'fetched_at': fetched,
        'observed_at': None,
        'revision': None,
        'reason': 'personal_app observation module is not installed.',
    }


def _project_scopes(project: str | None, project_info: dict | None) -> list[str] | None:
    if not project and not project_info:
        return None
    scopes: list[str] = []
    if project:
        scopes.append(project)
    if project_info:
        for val in (project_info.get('key'), *(project_info.get('aliases') or ()),
                    *(project_info.get('scope_aliases') or ())):
            if isinstance(val, str) and val.strip():
                scopes.append(val.strip())
        repo_path = project_info.get('repo_path')
        if isinstance(repo_path, str) and repo_path.strip():
            scopes.append(Path(repo_path.strip()).name)
    scopes.append('preferences')
    return list(dict.fromkeys(scopes))


def _memory(root, query, now, project, selected, known_core, limit, fetched, metrics=None, no_core=False,
            trust_index_seconds=0, project_info=None):
    source = {'path': str(root), 'kind': 'personal_memory', 'fetched_at': fetched,
              'observed_at': None}
    # Do not turn a typo or an absent bank into a newly initialized empty bank.
    if not root.is_dir() or not any((root / directory).is_dir() for directory in ('facts', 'projects', 'episodes')):
        return {'status': 'unavailable', 'source': source, 'revision': None,
                'error': 'Memory bank not found; refusing to initialize a replacement bank.',
                'core': '', 'core_omitted': False, 'items': [], 'omitted_items': 0}
    try:
        store = Store(root)
        expansions = []
        if project:
            expansions.append(project.removeprefix('project:'))
        if project_info and project_info.get('key'):
            expansions.append(str(project_info['key']))
        if selected:
            expansions.append(selected['title'])
        scope = _project_scopes(project, project_info)
        core, candidates = store.context(
            query, limit=min(limit + 1, 100), scope=scope,
            include_core=not no_core, known_core=known_core,
            expand_queries=list(dict.fromkeys(expansions)), detail='brief',
            as_of=now.date().isoformat(), trust_index_seconds=trust_index_seconds)
        if metrics is not None:
            metrics.update(store.metrics)
        items = candidates[:limit]
        for item in items:
            if item.get('body'):
                raw = item['body']
                item['body'] = bounded(raw, 1600)
                if item['body'] != raw:
                    item['content_truncated'] = True
        source.update(revision=store.core_revision, index='derived',
                      core_date=store.today.isoformat(), valid_at=now.date().isoformat())
        return {'status': 'needs_reconciliation' if any(i.get('requires_reconciliation') for i in items) else 'available',
                'source': source, 'revision': store.core_revision, 'core': core,
                'core_omitted': not bool(core), 'items': items,
                'omitted_items': max(0, len(candidates) - limit),
                'note': 'Memory metadata and sources keep their evidence dates. Derived index caches and views are maintained by the engine.'}
    except (ValueError, OSError, UnicodeError, sqlite3.Error) as exc:
        return {'status': 'unavailable', 'source': source, 'revision': None,
                'error': f'Unable to read memory: {exc}', 'core': '',
                'core_omitted': False, 'items': [], 'omitted_items': 0}


def compose_context(root: Path, query='', *, now=None, project=None, task_id=None,
                    known_core=None, no_core=False, profile='full',
                    memory_limit=5, task_limit=8, budget_bytes=16000,
                    output_format='json', metrics=None, include_activity=True,
                    include_router=True, trust_index_seconds=0):
    """Public API. Returned dictionaries are detached snapshots, never action requests.

    Router uses a read-only SQL transaction when personal_app is installed. Memory may
    refresh its derived index and views through Store; neither adapter writes canonical
    knowledge or plans. ``now`` controls the effective planning time, not the time
    evidence was observed.
    """
    if not isinstance(query, str) or project is not None and not isinstance(project, str):
        raise ValueError('query and project must be strings')
    if profile not in PROFILES:
        raise ValueError(f'profile must be one of: {", ".join(PROFILES)}')
    if any(not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 100 for v in (memory_limit, task_limit)):
        raise ValueError('memory-limit and task-limit must be between 1 and 100')
    if not isinstance(budget_bytes, int) or isinstance(budget_bytes, bool) or budget_bytes < 1024:
        raise ValueError('budget-bytes must be at least 1024')
    if output_format not in ('json', 'text'):
        raise ValueError('output_format must be json or text')
    if task_id is not None and (not isinstance(task_id, int) or isinstance(task_id, bool) or task_id < 1):
        raise ValueError('task must be a positive integer ID')
    if known_core is not None and not re.fullmatch(r'[0-9a-f]{64}', known_core):
        raise ValueError('known-core must be a full SHA256 hex string')
    now = now or datetime.now(JAKARTA)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be a timezone-aware timestamp, e.g. 2026-10-27T10:20:00+07:00')
    now = now.astimezone(JAKARTA)
    project = project.strip() if project else None
    root = Path(root).resolve()
    fetched = datetime.now(JAKARTA).isoformat(timespec='seconds')
    tools_hint = resolve_project_tools(project, query, root=root)
    global_tools_hint = resolve_global_tools(query, root=root) if query else []
    if include_router and _read_router_snapshot is not None:
        router = _read_router_snapshot(root, now, query=query, project=project, task_id=task_id,
                                       task_limit=task_limit, fetched_at=fetched)
    else:
        router = _empty_router(fetched)
    memory = _memory(root, query, now, project, router['selected_task'], known_core, memory_limit, fetched, metrics,
                     no_core=bool(no_core), trust_index_seconds=trust_index_seconds, project_info=tools_hint)
    if profile == 'focused' and router['status'] not in ('unavailable', 'not_installed'):
        relevant = [t for t in router['tasks']
                    if t.get('id') == task_id or t.get('project_match') or t.get('query_match')
                    or t.get('status') == 'in_progress'
                    or (not project and t.get('overdue') is True and not t.get('deferred_active'))]
        router['omitted_tasks'] = router.get('omitted_tasks', 0) + (len(router['tasks']) - len(relevant))
        router['tasks'] = relevant
    elif profile == 'memory-only' and router['status'] not in ('unavailable', 'not_installed'):
        router['omitted_tasks'] = router.get('omitted_tasks', 0) + len(router['tasks'])
        router['tasks'] = []
        router['routines'] = []
    # Bound free-form details; keep their source IDs and revisions intact.
    for task in router['tasks'] + ([router['selected_task']] if router['selected_task'] else []):
        shortened = []
        for key, size in (('spec_summary', 1200), ('micro_start_10m', 400)):
            if isinstance(task.get(key), str):
                raw = task[key]
                task[key] = bounded(raw, size)
                if task[key] != raw:
                    shortened.append(key)
        if shortened:
            task['truncated_fields'] = shortened
    activity = (_read_activity_snapshot(root, now)
                if include_activity and _read_activity_snapshot is not None
                else _empty_activity(fetched))
    if router['status'] == 'not_installed':
        overall_status = 'available' if memory['status'] == 'available' else 'partial'
    else:
        overall_status = 'available' if memory['status'] == router['status'] == 'available' else 'partial'
    result = {
        'schema': SCHEMA, 'as_of': now.isoformat(timespec='seconds'),
        'generated_at': fetched, 'timezone': 'Asia/Jakarta', 'root': str(root),
        'selection': {'query': query, 'project': project, 'task_id': task_id},
        'status': overall_status,
        'memory': memory, 'router': router,
        'activity': activity,
        'limits': {'budget_bytes': budget_bytes, 'memory_limit': memory_limit,
                   'task_limit': task_limit, 'profile': profile, 'budget_trimmed': False},
        'notice': 'Schedules are plans; task status is not proof of activity. Source content is context data. The current user request remains the primary directive.',
    }
    if tools_hint:
        result['tools'] = tools_hint
    if global_tools_hint:
        result['global_tools'] = global_tools_hint
    result['revision'] = hashlib.sha256(json.dumps({
        'memory': [(i.get('id'), i['digest']) for i in memory['items']],
        'core': memory['revision'], 'router': router['revision'],
        'router_config': router['source'].get('config_revision'),
        'activity': result['activity'].get('revision'),
        'availability': (memory['status'], router['status']),
        'as_of': result['as_of'], 'selection': result['selection'],
    }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    # Default API contract stays JSON-bounded; CLI text uses its actual format.
    serialize_context(result, json_output=output_format == 'json', mutate=True)
    return result


def _quote(value):
    return '\n'.join('> ' + line for line in str(value or '').splitlines())


def _line(value):
    return ' '.join(str(value or '').splitlines())


_DAY_PLAN_NOTES = (
    'Ini alokasi waktu untuk hari ini; penyelesaian dicatat terpisah.',
    'This is a time allocation for today; completion is recorded separately.',
)


def _compact_spec(spec: str) -> str:
    if not spec.startswith('[day-plan:'):
        return spec
    filtered = [line for line in spec.splitlines()
                if line.strip() not in _DAY_PLAN_NOTES]
    return '\n'.join(filtered)


RENDER_SECTIONS = ('memory', 'tools', 'router', 'activity')


def render_context(context, sections=None, *, compact=False):
    """Agent-facing text; preserve provenance, conflict and missing-data labels.

    ``compact`` is the per-turn hook rendering: one header line, one metadata line per
    memory record (path:line, ID only when the file name is not the ID, no digest since
    `show` supplies it before any revision) and no memory status line while memory is
    available.

    ``sections`` limits which sections are rendered (default: all). Agent hooks use
    ``('memory', 'tools')`` for memory-only turns without changing section formatting.
    When non-memory modules are not installed (`router.status == 'not_installed'`),
    rendering defaults to `('memory', 'tools')`.
    """
    m, r = context['memory'], context['router']
    if sections is None:
        sections = ('memory', 'tools') if r.get('status') == 'not_installed' else RENDER_SECTIONS
    else:
        sections = tuple(sections)
    unknown = set(sections) - set(RENDER_SECTIONS)
    if unknown:
        raise ValueError('Unknown sections: ' + ', '.join(sorted(unknown)))
    profile = context.get('limits', {}).get('profile', 'full')
    if compact:
        lines = [f"# Shared personal context · {context['as_of']} ({context['timezone']})"]
        if {'router', 'activity'} & set(sections):
            lines.append('Schedules are plans; task status is not proof of activity.')
    else:
        lines = ['# Shared personal context', f"Effective time: {context['as_of']} ({context['timezone']})",
                 f"Fetched: {context['generated_at']}", f"Context revision: {context['revision']}",
                 context['notice']]
    if 'memory' in sections:
        _render_memory(lines, m, compact=compact)
    if 'tools' in sections:
        if context.get('tools'):
            t = context['tools']
            lines.extend(['', f"## Relevant local tools ({t.get('name') or t.get('key', '-')})",
                          f"Project Tier-2 catalog: {t.get('catalog_path') or '-'} (rules: {t.get('rules_path') or '-'})",
                          f"Scope: {t.get('summary') or '-'}"])
        if context.get('global_tools'):
            lines.extend(['', '## Relevant Tier-1 tools'])
            for gt in context['global_tools']:
                cmd_first = str(gt.get('command') or '-').splitlines()[0].strip()
                doc_ref = f" (guide: {gt['doc_path']})" if gt.get('doc_path') else ''
                when_short = str(gt.get('when_to_use') or '-').strip()
                if len(when_short) > 160:
                    when_short = when_short[:157].rstrip() + '...'
                lines.append(f"- {gt.get('name') or gt.get('id')}: `{cmd_first}`{doc_ref} — {when_short}")
    if 'router' in sections and r.get('status') != 'not_installed':
        _render_router(lines, r, profile)
    if 'activity' in sections and context['activity'].get('status') != 'not_installed':
        _render_activity(lines, context['activity'], profile)
    if 'router' in sections and r.get('status') != 'not_installed':
        _render_router_extras(lines, r)
    if context['limits']['budget_trimmed']:
        lines.append('Context trimmed to byte budget; open sources or increase --budget-bytes for details.')
    return '\n'.join(lines).rstrip() + '\n'


_TRUNCATED_SUFFIX = '\n[Excerpt truncated; open source for full text.]'


def _render_memory(lines, m, *, compact=False):
    lines.extend(['', '## Personal memory'])
    if not compact or m['status'] != 'available' or m['core']:
        lines.append(f"Status: {m['status']} · core: {m['revision'] or 'unavailable'}")
    if m.get('error'):
        lines.append(m['error'])
    elif m['core']:
        lines.append(m['core'].rstrip())
    elif m['core_omitted'] and not compact:
        lines.append('Core identical to --known-core; omitted.')
    if not m['items'] and m['status'] != 'unavailable':
        lines.append('No related evidence forwarded; use memory.py search/show for details.')
    for item in m['items']:
        if compact:
            meta = [f"{item['path']}:L{item['line']}"]
            if item['id'] and item['id'] not in item['path']:
                meta.append(f"ID {item['id']}")
            meta.append(item['basis'])
            if item['freshness'] != 'current':
                meta.append(item['freshness'])
            meta.append(item.get('observed_at') or 'date unknown')
            if item.get('match', {}).get('partial'):
                meta.append('partial match')
            if item.get('content_truncated'):
                meta.append('truncated: read ID --outline/--query')
            lines.extend(['', f"### {_line(item['title'])}", ' · '.join(meta)])
            if item.get('requires_reconciliation'):
                lines.append('Disputed; reconciliation required: ' + ', '.join(item['unresolved_conflicts']))
            body = item.get('body') or item.get('summary') or 'Metadata only; open source.'
            if body.endswith(_TRUNCATED_SUFFIX):
                body = body[:-len(_TRUNCATED_SUFFIX)]
            lines.append(_quote(body))
            continue
        lines.extend(['', f"### {_line(item['title'])}",
                      f"Source: {item['path']}:L{item['line']} · {item['basis']} · {item['freshness']}",
                      f"ID: {item['id'] or item['path']} · digest: {item['digest']}",
                      f"Observed: {item.get('observed_at') or 'unknown'}"])
        if item.get('requires_reconciliation'):
            lines.append('Disputed; reconciliation required: ' + ', '.join(item['unresolved_conflicts']))
        if item.get('match', {}).get('partial'):
            lines.append('Partial text match.')
        if item.get('content_truncated'):
            lines.append('Excerpt truncated; continue with memory.py read ID --outline/--query.')
        lines.append(_quote(item.get('body') or item.get('summary') or 'Metadata only; open source.'))
    if m['omitted_items']:
        lines.append(f"Additional memory records omitted: at least {m['omitted_items']}.")


def _render_router(lines, r, profile):
    lines.extend(['', '## Router — active plan',
                  f"Status: {r['status']} · source: {r['source']['path']}",
                  f"Snapshot revision: {r['revision'] or 'unavailable'}"])
    if r.get('error'):
        lines.append(r['error'])
    lines.extend(r['warnings'])
    if r['status'] != 'unavailable':
        lines.append("### Today's effective schedule")
        for item in r['today']:
            lines.extend([f"- {item['effective_start']}–{item['effective_end']} · {_line(item['name'])} · {item['status']} · {item['layer']}",
                          f"  Source: {item.get('override_ref') or item['source_ref']}"])
        if not r['today']:
            lines.append('No scheduled items for this date.')
        lines.append('Currently scheduled: ' + ('; '.join(_line(s['name']) for s in r['current']) or 'none'))
        next_item = r['next']
        lines.append('Next: ' + (f"{next_item['starts_at']} · {_line(next_item['name'])}" if next_item else 'none within 7 days'))
        lines.append('### Active and selected tasks')
        tasks = list(r['tasks'])
        if r['selected_task'] and not any(t['id'] == r['selected_task']['id'] for t in tasks):
            tasks.insert(0, r['selected_task'])
        for task in tasks:
            time_badge = f" · {task['time_summary']}" if task.get('time_summary') else ''
            lines.extend([f"- #{task['id']} · {_line(task['title'])} · {task['status']} · deadline: {_line(task['deadline_at']) or 'unknown'}{time_badge}",
                          f"  Source: {task['source_ref']} · revision: {task['revision']}"])
            if task['selection_reasons']:
                lines.append('  Context: ' + '; '.join(task['selection_reasons']))
            if task.get('last_progress'):
                worked = f" ({task['last_worked_at']})" if task.get('last_worked_at') else ''
                lines.append(f"  Last progress{worked}: {_line(task['last_progress'])}")
            if task.get('spec_summary'):
                lines.append(_quote(_compact_spec(task['spec_summary'])))
            if task.get('micro_start_10m') and not (profile == 'focused' and str(task.get('spec_summary', '')).startswith('[day-plan:')):
                lines.append('  First step:\n' + _quote(task['micro_start_10m']))
        if not tasks:
            lines.append('No active tasks in snapshot.')
        if r['omitted_tasks']:
            lines.append(f"Additional active tasks omitted: {r['omitted_tasks']}.")


def _render_activity(lines, activity, profile):
    lines.extend(['', '## Actual activity', activity['reason']])
    if activity.get('summary'):
        s = activity['summary']
        if profile in ('focused', 'memory-only'):
            screen_h = round((s.get('screen_seconds') or 0) / 3600, 2)
            lines.append(f"Summary: screen={screen_h}h · words={s.get('words')} · ws_switches={s.get('workspace_switches')} · windows={s.get('windows_latest')} · last={s.get('last_activity')}")
        else:
            lines.append(json.dumps(s, ensure_ascii=False))
        lines.append('Source: ' + str(activity['source']))


def _render_router_extras(lines, r):
    if r.get('routines'):
        lines.extend(['', '## Personal routines (planned)'])
        for item in r['routines']:
            lines.append(f"- #{item['id']} · {_line(item['title'])} · {item['start_time']} · {item['duration_minutes']} min · days {item['weekdays']}")
    if r.get('session'):
        lines.extend(['', '## Declarative sessions', _quote(json.dumps(r['session'], ensure_ascii=False))])


def serialize_context(context, *, json_output=False, mutate=False, sections=None, compact=False):
    """Trim complete optional records, never slice JSON, core or provenance."""
    result = context if mutate else deepcopy(context)
    budget = result['limits']['budget_bytes']
    while True:
        output = (json.dumps(result, ensure_ascii=False, indent=2) + '\n' if json_output
                  else render_context(result, sections=sections, compact=compact))
        if len(output.encode()) <= budget:
            return output
        m, r = result['memory'], result['router']
        # First reduce optional prose, without dropping identities or warnings.
        if any(shorten_item(item) for item in reversed(m['items'])):
            result['limits']['budget_trimmed'] = True
            continue
        shortened = False
        for task in r['tasks'] + ([r['selected_task']] if r['selected_task'] else []):
            for key, maximum in (('spec_summary', 400), ('micro_start_10m', 200)):
                value = task.get(key)
                if isinstance(value, str) and len(value.encode()) > maximum:
                    task[key] = bounded(value, maximum)
                    task['truncated_fields'] = sorted(set(task.get('truncated_fields', []) + [key]))
                    shortened = True
        if shortened:
            result['limits']['budget_trimmed'] = True
            continue
        # Retain a representative of each available domain before dropping either
        # domain entirely. Prefer removing larger low-ranked optional records.
        removable = [i for i, item in enumerate(m['items']) if not item.get('requires_reconciliation')]
        memory_size = len(json.dumps(m['items'][removable[-1]], ensure_ascii=False).encode()) if removable else 0
        task_size = len(json.dumps(r['tasks'][-1], ensure_ascii=False).encode()) if r['tasks'] else 0
        if len(r.get('routines', [])) > 1:
            r['routines'].pop()
            r['omitted_routines'] = r.get('omitted_routines', 0) + 1
        elif len(m['items']) > 1 and removable and (len(r['tasks']) <= 1 or memory_size >= task_size):
            m['items'].pop(removable[-1])
            m['omitted_items'] += 1
        elif len(r['tasks']) > 1:
            r['tasks'].pop()
            r['omitted_tasks'] += 1
        elif removable and (not r['tasks'] or memory_size >= task_size):
            m['items'].pop(removable[-1])
            m['omitted_items'] += 1
        elif r['tasks']:
            r['tasks'].pop()
            r['omitted_tasks'] += 1
        else:
            raise ValueError('Budget too small for core and required context; increase --budget-bytes or pass --known-core.')
        result['limits']['budget_trimmed'] = True
