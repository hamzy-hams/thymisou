"""Unified CLI interface for Gemini, Codex, Claude, and terminal users."""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from .argparse_help import HelpfulArgumentParser
from .brand import cli_prog
from .diagnostics import summarize_audit, summarize_harmonize
from .filesystem import V1_FAIL_MESSAGE, bank_root, check_v1_allowed
from .store import BASES, KINDS, STATUSES, Store, URI_RE, default_directory
from .output import pack_search
from .telemetry import receipt, source_refs, append_trace, trace_path, parameters
from .views import boot_usage, format_boot_usage
from .session import CHILD_VIEW, CHILD_WRITE_REFUSED, child_actor, is_child, session_role

PROFILES = {'quick': (3, 10000, 1), 'standard': (5, 16000, 2), 'deep': (12, 32000, 4)}
_BANK_MARKERS = ('facts', 'projects', 'episodes', 'views', '.index', 'memory', 'rules', 'reference', 'history', 'data', '.myself-layout', 'AGENTS.md')
_MEMORY_CHOICE_HINTS = {
    'list': 'search (or doctor / audit)',
    'status': 'doctor or audit',
    'add': 'remember',
    'create': 'remember',
    'edit': 'revise',
    'update': 'revise',
    'delete': 'retract',
    'remove': 'retract',
}
_SEARCH_FLAG_HINTS = {
    'focused': "quick|standard|deep ('focused'/'full' are --profile values for `myself.py context`)",
    'full': "deep (or use `myself.py context --profile full`)",
    '--q': '-q / --query',
    '--project': '--scope project:<name>',
}
_WRITE_FLAG_HINTS = {
    'rule': 'preference, decision, or fact',
    '--note': '--text "..." or --stdin (main body), plus --summary "..." if pinned',
    '--reason': '--text "..." or --stdin (on remember/revise; retract accepts --reason)',
    '--body': '--text "..." or --stdin',
    '--content': '--text "..." or --stdin',
    '--file': '--text-file <path>',
    '--project': '--scope project:<name>',
    '--type': '--kind <fact|preference|decision|state|event|inference|question>',
    '--category': '--topic <topic>',
    '--confidence': '--basis <explicit|observed|reported|inferred|legacy>',
    '--digest': '--expected-digest <sha256-from-show>',
    '--id': 'positional <identifier> argument without --id flag',
    '--force-shrink': '--allow-shrink',
}


def _require_initialized_bank(root: Path) -> None:
    resolved = Path(root).resolve()
    if not resolved.is_dir() or not any((resolved / marker).exists() for marker in _BANK_MARKERS):
        raise ValueError(
            f'Directory is not an initialized memory bank: {resolved} '
            '(run `myself.py init` to create a new bank, or check --root)'
        )


def build_parser(prog: str = 'myself.py memory'):
    parser = HelpfulArgumentParser(
        prog=prog,
        description='Cross-agent shared memory: canonical Markdown + local SQLite/FTS5 index',
        skip_value_flags=('--root',),
        extra_choice_hints=_MEMORY_CHOICE_HINTS,
    )
    parser.add_argument('--root', type=Path, default=bank_root(), help='Memory bank root directory')
    commands = parser.add_subparsers(dest='command', required=True)
    _ADMIN_HELP = {
        'sync': 'Sync Markdown changes into the SQLite index and refresh views/',
        'rebuild': 'Rebuild the SQLite index and views/ from all canonical sources',
        'rebuild-index': 'Alias for rebuild: rebuild the SQLite index from canonical sources',
        'doctor': 'Sync index and audit bank integrity (compact by default; --full for complete lists)',
        'boot': 'Print views/boot.md (or views/child.md in child sessions)',
    }
    for name in ('sync', 'rebuild', 'rebuild-index', 'doctor', 'boot'):
        sub = commands.add_parser(name, help=_ADMIN_HELP[name])
        if name == 'doctor':
            sub.add_argument('--full', '--verbose', dest='full', action='store_true',
                             help='Show complete verified/historical source lists (default is compact)')
        if name != 'boot':
            sub.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')
    audit = commands.add_parser(
        'audit',
        help='Read-only bank integrity audit without mutating the index (compact by default; --full for complete lists)',
    )
    audit.add_argument('--deletion-impact', metavar='KEY_OR_ID', help='Analyze deletion impact for a given key or ID')
    audit.add_argument('--full', '--verbose', dest='full', action='store_true',
                       help='Show complete verified/historical source lists (default is compact)')
    audit.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')
    harmonize = commands.add_parser(
        'harmonize',
        help='Audit or migrate duplicate scopes to canonical form and detect fragmented project states (compact by default; --full for complete lists)',
    )
    harmonize.add_argument('--apply', action='store_true', help='Apply safe canonical scope migrations to Markdown files and sync index')
    harmonize.add_argument('--full', '--verbose', dest='full', action='store_true',
                           help='Show complete scope migration and state fragmentation lists (default is compact)')
    harmonize.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')
    for name in ('search', 'context'):
        sub = commands.add_parser(
            name,
            help='Search memory via FTS5 (supports multi-query -q and scope/kind/basis/status filters)' if name == 'search' else argparse.SUPPRESS,
            extra_flag_hints=_SEARCH_FLAG_HINTS,
        )
        sub.add_argument('query', nargs='?', default='', help='Primary search query (optional when using -q or filters)')
        sub.add_argument('-q', '--query', dest='queries', action='append', default=[],
                         help='Additional query for multi-search in one invocation (each gets its own limit quota)')
        sub.add_argument('--history', action='store_true', help='Include older revisions and out-of-period records')
        sub.add_argument('--scope', help='Filter by scope (e.g. global, project:app, device:laptop)')
        sub.add_argument('--profile', choices=PROFILES, help='Default: standard; quick for child sessions')
        sub.add_argument('--limit', type=int, help='Maximum results per query (1-100)')
        sub.add_argument('--budget-bytes', type=int, help='Maximum output size in bytes (>=1024)')
        sub.add_argument('--max-expansions', type=int, help='Maximum query expansions (0-32)')
        sub.add_argument('--expand-query', action='append', default=[], help='Additional expansion query (repeatable)')
        sub.add_argument('--known-core', help='SHA256 of core context already loaded in the active session')
        sub.add_argument('--no-core', action='store_true', help='Skip resending boot.md when already loaded')
        sub.add_argument(
            '--detail',
            choices=('metadata', 'snippet', 'brief', 'full'),
            default='metadata',
            help='Detail level: metadata, snippet, or brief (full aliases to brief)',
        )
        sub.add_argument('--kind', choices=sorted(KINDS), help='Filter by memory kind')
        sub.add_argument('--basis', choices=sorted(BASES), help='Filter by evidence basis')
        sub.add_argument('--status', choices=sorted(STATUSES | {'superseded'}), help='Filter by revision status')
        sub.add_argument('--source', help='Filter by exact provenance string as shown by show')
        sub.add_argument('--as-of', help='Effective date YYYY-MM-DD (not recording date)')
        sub.add_argument('--stats', action='store_true', help='Emit JSON retrieval metrics to stderr')
        sub.add_argument('--json', action='store_true', help='JSON output')
        sub.add_argument('--trace-file', help='Retrieval metadata JSONL path under history/evaluations/<SESSION>/')
    for name in ('show', 'history'):
        sub = commands.add_parser(
            name,
            help='Read full memory document and digest for revision (accepts multiple IDs/keys)' if name == 'show'
                 else 'Show complete revision history for a single ID or key',
        )
        if name == 'show':
            sub.add_argument('identifiers', nargs='+', metavar='identifier', help='One or more memory IDs or keys')
        else:
            sub.add_argument('identifier', help='Memory ID or key')
        sub.add_argument('--json', action='store_true', help='Compatibility flag; output is always a JSON list')
        sub.add_argument('--stats', action='store_true', help='Emit JSON retrieval metrics to stderr')
        sub.add_argument('--trace-file', help='Retrieval metadata JSONL path')
    sub = commands.add_parser('read', help='Read bounded Markdown passages; use show for full revision reads')
    sub.add_argument('identifier', help='Memory ID or key')
    selection = sub.add_mutually_exclusive_group()
    selection.add_argument('--outline', action='store_true', help='Show heading structure only')
    selection.add_argument('--section', help='Read a specific heading section')
    selection.add_argument('--query', help='Extract the passage best matching query terms')
    selection.add_argument('--line', type=int, help='Read starting from a specific line number')
    sub.add_argument('--offset', type=int, default=0, help='Character offset within --line to resume long lines')
    sub.add_argument('--history', action='store_true', help='Allow reading historical revisions')
    sub.add_argument('--budget-bytes', type=int, default=8000, help='Maximum output size in bytes (default 8000)')
    sub.add_argument('--json', action='store_true', help='Output is always memory.read/v1 JSON')
    sub.add_argument('--stats', action='store_true', help='Emit JSON retrieval metrics to stderr')
    sub.add_argument('--trace-file', help='Retrieval metadata JSONL path')

    rec = commands.add_parser('recent', help='List recently recorded/revised active memories')
    rec.add_argument('--since', default='24h', help='Relative window (e.g. 24h, 7d) or ISO-8601 timestamp (default: 24h)')
    rec.add_argument('--limit', type=int, default=30, help='Maximum records to return (default: 30)')
    rec.add_argument('--scope', help='Filter by exact scope (e.g. global, project:cbi)')
    rec.add_argument('--json', action='store_true', help='JSON output')

    rem = commands.add_parser(
        'remember',
        help="Atomically save a new memory record (supports --stdin <<'EOF')",
        extra_flag_hints=_WRITE_FLAG_HINTS,
    )
    rem.add_argument('--key', required=True, help='Unique memory key (e.g. project.x, preferences.y)')
    rem.add_argument('--title', required=True, help='Short record title')
    rem.add_argument('--topic', required=True, help='Grouping topic/folder (e.g. learned, workflow)')
    rem.add_argument('--kind', choices=sorted(KINDS), required=True, help='Memory kind')
    rem.add_argument('--basis', choices=sorted(BASES), required=True, help='Evidence basis')
    rem.add_argument('--source', '--origin', dest='source', action='append', required=True,
                     help='Bank-relative path (optional #Lline) or URI such as conversation:...')
    rem_text = rem.add_mutually_exclusive_group(required=True)
    rem_text.add_argument('--text', help='Memory body text (use "-" or --stdin to read from stdin/heredoc)')
    rem_text.add_argument('--text-file', type=Path, help='UTF-8 file path (use "-" for stdin)')
    rem_text.add_argument('--stdin', action='store_true', help="Read body text directly from stdin (safe for <<'EOF' heredocs)")
    rem.add_argument('--scope', default=None, help='Memory scope (default: global; e.g. project:app)')
    rem.add_argument('--observed-at', default=date.today().isoformat(), help='Observation date YYYY-MM-DD (leave empty if unknown)')
    rem.add_argument('--valid-from', help='Validity start date YYYY-MM-DD')
    rem.add_argument('--valid-until', help='Validity end date YYYY-MM-DD')
    rem.add_argument('--review-after', help='Suggested review date YYYY-MM-DD')
    rem.add_argument('--alias', '--aliases', dest='alias', action='append',
                     help='Search aliases (repeatable or comma-separated)')
    rem.add_argument('--pin', action=argparse.BooleanOptionalAction, default=None, help='Pin to views/boot.md (requires --summary)')
    rem.add_argument('--summary', help='Short summary (required when --pin is active)')
    rem.add_argument('--actor', help='Author identity; defaults to MEMORY_ACTOR or unknown')
    rem.add_argument('--conflicts-with', action='append', help='Disputed record IDs')
    rem.add_argument('--strict-state', action='store_true',
                     help='Reject creating a new kind=state when the project scope already has another active state')
    rem.add_argument('--delegated', action='store_true',
                     help='Child session: write was explicitly mandated by the parent agent')
    rem.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')

    rev = commands.add_parser(
        'revise',
        help='Create a new revision for an existing memory record (requires --expected-digest from show)',
        extra_flag_hints=_WRITE_FLAG_HINTS,
    )
    rev.add_argument('identifier', help='Exact revision ID (or unambiguous active key when --expected-digest matches)')
    rev.add_argument('--expected-digest', required=True, help='Full SHA256 digest from prior show output')
    rev.add_argument('--title', help='Update record title; defaults to preserving the previous revision title')
    rev.add_argument('--topic', help='Update record topic; defaults to preserving the previous revision topic')
    rev.add_argument('--kind', choices=sorted(KINDS), help='Change memory kind')
    rev.add_argument('--basis', choices=sorted(BASES),
                     help='Evidence basis for revision; defaults to inheriting the previous basis')
    rev.add_argument('--source', '--origin', dest='source', action='append',
                     help='Append new sources onto previous revision sources (inherits old sources unless --replace-sources is set)')
    rev.add_argument('--add-source', '--add-origin', dest='add_source', action='append', default=[],
                     help='Alias of --source: append new sources onto the previous revision sources')
    rev.add_argument('--replace-sources', action='store_true',
                     help='Replace previous revision sources with --source instead of inheriting them')
    rev_text = rev.add_mutually_exclusive_group(required=True)
    rev_text.add_argument('--text', help='Revision body text (use "-" or --stdin to read from stdin/heredoc)')
    rev_text.add_argument('--text-file', type=Path, help='UTF-8 file path (use "-" for stdin)')
    rev_text.add_argument('--stdin', action='store_true', help="Read body text directly from stdin (safe for <<'EOF' heredocs)")
    rev.add_argument('--scope', default=None, help='Must match the previous revision scope')
    rev.add_argument('--observed-at', default=date.today().isoformat(), help='Observation date YYYY-MM-DD')
    rev.add_argument('--valid-from', help='Validity start date YYYY-MM-DD')
    rev.add_argument('--valid-until', help='Validity end date YYYY-MM-DD')
    rev.add_argument('--review-after', help='Suggested review date YYYY-MM-DD')
    rev.add_argument('--alias', '--aliases', dest='alias', action='append',
                     help='Search aliases (repeatable or comma-separated)')
    rev.add_argument('--pin', action=argparse.BooleanOptionalAction, default=None, help='Change pinned status in views/boot.md')
    rev.add_argument('--summary', help='New summary (required when the record remains pinned in boot.md)')
    rev.add_argument('--actor', help='Author identity; defaults to MEMORY_ACTOR or unknown')
    rev.add_argument('--conflicts-with', action='append', help='Disputed record IDs')
    rev.add_argument('--allow-shrink', action='store_true',
                     help='Allow revision body to shrink >50%% from the previous revision when trimming is intentional')
    rev.add_argument('--delegated', action='store_true',
                     help='Child session: write was explicitly mandated by the parent agent')
    rev.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')

    ret = commands.add_parser(
        'retract',
        help='Retract one memory revision or conflict proposal (requires exact ID + --expected-digest)',
        extra_flag_hints=_WRITE_FLAG_HINTS,
    )
    ret.add_argument('identifier', help='Exact revision ID to retract (not key)')
    ret.add_argument('--expected-digest', required=True, help='Full SHA256 digest from prior show output')
    ret.add_argument('--basis', choices=sorted(BASES), help='Evidence basis for retraction; defaults to inheriting old basis')
    ret.add_argument('--source', '--origin', dest='source', action='append',
                     help='Append retraction sources onto previous revision sources (inherits old sources unless --replace-sources is set)')
    ret.add_argument('--add-source', '--add-origin', dest='add_source', action='append', default=[],
                     help='Alias of --source: append new sources onto the previous revision sources')
    ret.add_argument('--replace-sources', action='store_true',
                     help='Replace previous revision sources with --source instead of inheriting them')
    ret_text = ret.add_mutually_exclusive_group(required=True)
    ret_text.add_argument('--reason', '--text', dest='text',
                          help='Retraction reason (use "-" or --stdin to read from stdin/heredoc)')
    ret_text.add_argument('--text-file', type=Path, help='UTF-8 file path containing retraction reason (use "-" for stdin)')
    ret_text.add_argument('--stdin', action='store_true', help='Read retraction reason directly from stdin')
    ret.add_argument('--observed-at', default=date.today().isoformat(), help='Observation date YYYY-MM-DD')
    ret.add_argument('--actor', help='Author identity; defaults to MEMORY_ACTOR or unknown')
    ret.add_argument('--conflicts-with', action='append', help='Conflict-related record IDs')
    ret.add_argument('--delegated', action='store_true',
                     help='Child session: write was explicitly mandated by the parent agent')
    ret.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')
    return parser


def format_result(result):
    when = result['observed_at'] or 'unknown source date'
    q_tag = f" · query: \"{result['matched_query']}\"" if result.get('matched_query') else ''
    dispute = ('Disputed; reconciliation required. Proposals: ' + ', '.join(result['unresolved_conflicts']) + '\n'
               if result.get('requires_reconciliation') else '')
    match = result.get('match', {})
    reason = ('Partial match; missing terms: ' + ', '.join(match.get('missing_terms', [])) + '.\n'
              if match.get('partial') else '')
    continuation = ('Excerpt truncated; use read ID --outline/--query or show ID.\n'
                    if result.get('content_truncated') else '')
    return (f"### {result['title']}\n"
            f"Source: {result['path']}:L{result['line']} · {result['basis']} · "
            f"{result['status']} · {result['freshness']} · {when}{q_tag}\n"
            f"ID: {result['id'] or result['path']} · digest: {result['digest']}\n\n"
            + dispute + reason + continuation +
            f"{result.get('body', result.get('summary') or '[Metadata only; use show or --detail snippet.]').strip()}\n")


def source_paths(root, sources, directory=None):
    directory = directory or root / 'facts/learned'
    output = []
    for source in sources:
        if URI_RE.match(source.split('#', 1)[0]):
            if source not in output:
                output.append(source)
            continue
        path, sep, anchor = source.partition('#')
        candidate = Path(path)
        if candidate.is_absolute():
            resolved = Path(os.path.abspath(candidate))
        else:
            resolved_root = Path(os.path.abspath(root / path))
            resolved_dir = Path(os.path.abspath(directory / path))
            if not path.startswith('..') and resolved_root.is_relative_to(root) and (
                    resolved_root.exists() or not resolved_dir.is_relative_to(root) or not resolved_dir.exists()):
                resolved = resolved_root
            elif resolved_dir.is_relative_to(root):
                resolved = resolved_dir
            else:
                resolved = resolved_root
        if not resolved.is_relative_to(root):
            raise ValueError(
                f'New source must reside inside the bank or be a URI '
                f'(e.g. conversation:<id>, https://..., or a path under sources/, facts/, projects/, episodes/, rules/, reference/, history/, memory/, knowledge/): {source}'
            )
        rel = os.path.relpath(resolved, directory) + (sep + anchor if sep else '')
        if rel not in output:
            output.append(rel)
    return output


def _dispatch_extended(argv):
    raw = list(sys.argv[1:] if argv is None else argv)
    prefix = argparse.ArgumentParser(add_help=False)
    prefix.add_argument('--root', type=Path, default=None)
    global_args, rest = prefix.parse_known_args(raw)
    if rest and rest[0] == 'llm':
        from .llm import main as llm_cli
        return llm_cli(rest[1:]) or 0
    if not rest or rest[0] not in ('memory', 'tools', 'hook', 'hooks', 'export-dist', 'init', 'mcp'):
        return None
    explicit_root = global_args.root
    resolved_root = explicit_root if explicit_root is not None else bank_root()
    if not check_v1_allowed(resolved_root, raw):
        print(V1_FAIL_MESSAGE, file=sys.stderr)
        return 1
    cmd, sub_args = rest[0], rest[1:]
    previous = os.environ.get('MYSELF_BANK_ROOT')
    os.environ['MYSELF_BANK_ROOT'] = str(resolved_root.resolve())
    try:
        if cmd == 'memory':
            return main(['--root', str(resolved_root), *sub_args]) or 0
        if cmd == 'tools':
            from .tools_catalog import main as tools_cli
            return tools_cli(sub_args, root=resolved_root) or 0
        if cmd == 'hook':
            from .hooks.runner import main as hook_cli
            return hook_cli(['--root', str(resolved_root), *sub_args]) or 0
        if cmd == 'hooks':
            from .hooks.install import main as hooks_cli
            return hooks_cli(sub_args, root=resolved_root) or 0
        if cmd == 'export-dist':
            from .dist import main_export
            return main_export(sub_args, root=resolved_root) or 0
        if cmd == 'init':
            from .dist import main_init
            return main_init(sub_args, root=resolved_root) or 0
        if cmd == 'mcp':
            from .mcp_server import main as mcp_cli
            return mcp_cli(sub_args, root=resolved_root) or 0
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        if previous is None:
            os.environ.pop('MYSELF_BANK_ROOT', None)
        else:
            os.environ['MYSELF_BANK_ROOT'] = previous
    return 0


def main(argv=None, *, prog: str = 'myself.py memory'):
    delegated = _dispatch_extended(argv)
    if delegated is not None:
        return delegated
    raw = list(sys.argv[1:] if argv is None else argv)
    if prog != 'myself.py memory':
        prefix = argparse.ArgumentParser(add_help=False)
        prefix.add_argument('--root', type=Path, default=bank_root())
        g_args, _ = prefix.parse_known_args(raw)
        if not check_v1_allowed(g_args.root, raw, standalone_memory=True):
            print(V1_FAIL_MESSAGE, file=sys.stderr)
            return 1
    args = build_parser(prog=prog).parse_args(argv)
    if not check_v1_allowed(args.root, raw, standalone_memory=(prog != 'myself.py memory')):
        print(V1_FAIL_MESSAGE, file=sys.stderr)
        return 1
    if args.command in ('search', 'context', 'show', 'history', 'read', 'boot', 'doctor', 'audit'):
        try:
            _require_initialized_bank(args.root)
        except ValueError as exc:
            print(f'Memory failed: {exc}', file=sys.stderr)
            return 1
    store = Store(args.root)
    started = time.perf_counter()
    tracing = getattr(args, 'trace_file', None)
    trace_valid = False
    try:
        if tracing:
            trace_path(store, tracing)
            trace_valid = True
        if args.command in ('sync', 'rebuild', 'rebuild-index', 'doctor', 'audit', 'harmonize'):
            if args.command == 'audit':
                result = store.audit(args.deletion_impact)
            elif args.command == 'harmonize':
                if is_child() and args.apply:
                    raise ValueError(CHILD_WRITE_REFUSED)
                result = store.harmonize(apply=args.apply)
            else:
                result = getattr(store, 'rebuild' if args.command == 'rebuild-index' else args.command)()
            if args.command in ('doctor', 'audit') and not getattr(args, 'full', False):
                display = summarize_audit(result)
            elif args.command == 'harmonize' and not getattr(args, 'full', False):
                display = summarize_harmonize(result)
            else:
                display = result
            print(json.dumps(display, ensure_ascii=False, indent=2))
            if args.command not in ('audit', 'harmonize') or (args.command == 'harmonize' and args.apply):
                report_boot(store)
            return 0 if result.get('ok', True) else 1
        if args.command == 'recent':
            items = store.recent(since=args.since, limit=args.limit, scope=args.scope)
            if args.json:
                print(json.dumps({'schema': 'memory.recent/v1', 'since': args.since, 'count': len(items), 'items': items},
                                 indent=2, ensure_ascii=False))
            elif not items:
                print(f'No active memories recorded since {args.since}.')
            else:
                lines = [f'Recent memories (since={args.since}, count={len(items)}):']
                for it in items:
                    lines.append(f"- [{it['recorded_at']}] {it['id']} · {it['key']} ({it['scope']}) — {it['title']}")
                print('\n'.join(lines))
            return 0
        elif args.command == 'boot':
            store.sync()
            print(store.files.read(CHILD_VIEW if is_child() else 'views/boot.md')[0].decode(), end='')
            return 0
        if args.command in ('search', 'context'):
            args.profile = args.profile or ('quick' if is_child() else 'standard')
            if args.detail == 'full':
                args.detail = 'brief'
            limit, budget, max_expansions = PROFILES[args.profile]
            args.limit = args.limit if args.limit is not None else limit
            args.budget_bytes = args.budget_bytes if args.budget_bytes is not None else budget
            max_expansions = args.max_expansions if args.max_expansions is not None else max_expansions
            if not 0 <= max_expansions <= 32 or len(args.expand_query) > max_expansions:
                raise ValueError('Expansions exceed profile limit; raise --max-expansions explicitly (0-32)')
            if args.limit < 1 or args.limit > 100 or args.budget_bytes < 1024:
                raise ValueError('limit must be 1-100 and budget-bytes must be at least 1024')
            if args.known_core is not None and not re.fullmatch(r'[0-9a-f]{64}', args.known_core):
                raise ValueError('known-core must be a full SHA256 hex string')
            core, results = store.context(args.query, args.limit, args.history, args.scope,
                                          include_core=(args.command == 'context' and not args.no_core and not is_child()),
                                          known_core=args.known_core,
                                          expand_queries=args.expand_query, queries=args.queries,
                                          detail=args.detail, kind=args.kind,
                                          basis=args.basis, status=args.status, source=args.source, as_of=args.as_of)
            prefix = (f'Memory bank: {store.root}\nCheck date: {store.today}\n'
                      f'Core: {store.core_revision} (if changed, run myself.py memory boot).\n\n' + core)
            prefix += '\n## Related memories\n\n'
            if not results:
                prefix += 'No related evidence found in the index. Do not fabricate unrecorded facts.\n'
            output, chosen, omitted = pack_search(results, prefix=prefix, budget=args.budget_bytes,
                                                  json_output=args.json, formatter=format_result)
            store.metrics['results_omitted'] = omitted
            finish_read(args, store, output, chosen, started)
            if omitted and args.json and not args.stats:
                print(f'{omitted} results omitted due to budget; use --stats or increase budget.', file=sys.stderr)
            return 0
        if args.command == 'show':
            rows = []
            for ident in args.identifiers:
                rows.extend(store.show(ident, False))
            finish_read(args, store, json.dumps(rows, ensure_ascii=False, indent=2) + '\n', rows, started)
            return 0
        if args.command == 'history':
            rows = store.show(args.identifier, True)
            finish_read(args, store, json.dumps(rows, ensure_ascii=False, indent=2) + '\n', rows, started)
            return 0
        if args.command == 'read':
            result = store.read(args.identifier, outline=args.outline, section=args.section,
                                query=args.query, line=args.line, offset=args.offset, history=args.history,
                                budget_bytes=args.budget_bytes)
            finish_read(args, store, json.dumps(result, ensure_ascii=False, indent=2) + '\n', [result], started)
            return 0
        if is_child():
            if not args.delegated:
                raise ValueError(CHILD_WRITE_REFUSED)
            args.actor = child_actor(args.actor)
        if getattr(args, 'stdin', False) or args.text == '-' or (args.text_file and str(args.text_file) == '-'):
            text = sys.stdin.read()
        elif args.text is not None:
            text = args.text
        else:
            text = args.text_file.read_text(encoding='utf-8')
        if text.lstrip().startswith('{'):
            try:
                _parsed = json.loads(text)
            except Exception:
                _parsed = None
            if isinstance(_parsed, dict) and 'key' in _parsed and 'body' in _parsed:
                raise ValueError(
                    'text input appears to be a JSON wrapper {"key": ..., "body": ...}; '
                    'pass only the Markdown body text to --stdin/--text'
                )
        parsed_aliases = None
        raw_alias = getattr(args, 'alias', None)
        if raw_alias is not None:
            parsed_aliases = [part.strip() for item in raw_alias for part in item.split(',') if part.strip()]
        fields = dict(basis=args.basis, text=text,
                      observed_at=args.observed_at or None,
                      valid_from=getattr(args, 'valid_from', None) or None,
                      valid_until=getattr(args, 'valid_until', None) or None,
                      review_after=(getattr(args, 'review_after', None) or None)
                                   if getattr(args, 'review_after', None) is not None else None,
                      aliases=parsed_aliases, summary=getattr(args, 'summary', None),
                      actor=args.actor, conflicts_with=args.conflicts_with)
        if args.command == 'remember':
            directory = store.root / default_directory(store.today, args.kind, args.key, args.topic)
            fields['sources'] = source_paths(store.root, args.source, directory)
            fields.update(key=args.key, title=args.title, topic=args.topic, kind=args.kind,
                          scope=args.scope or 'global', pinned=bool(args.pin),
                          strict_state=bool(getattr(args, 'strict_state', False)))
        else:
            old_result = store.show(args.identifier, history=True)
            exact_row = next((r for r in old_result if r['metadata'].get('id') == args.identifier), None)
            if exact_row is not None:
                target_row = exact_row
                resolved_id = args.identifier
            else:
                managed_all = [r for r in old_result if r['metadata'].get('id')]
                if not managed_all:
                    raise ValueError('revise/retract requires an exact revision ID, not an unmanaged reference file')
                try:
                    active_rows = [r for r in store.show(args.identifier, history=False) if r['metadata'].get('id')]
                except ValueError:
                    active_rows = []
                if (
                    args.command == 'revise'
                    and len(active_rows) == 1
                    and not active_rows[0].get('unresolved_conflicts')
                    and active_rows[0]['digest'] == args.expected_digest
                ):
                    target_row = active_rows[0]
                    resolved_id = target_row['metadata']['id']
                else:
                    candidates = active_rows or managed_all[-3:]
                    cand_str = ', '.join(
                        f"{r['metadata']['id']} ({r['metadata'].get('status', '?')}, digest={r['digest'][:12]}...)"
                        for r in candidates
                    )
                    if (
                        args.command == 'revise'
                        and len(active_rows) == 1
                        and not active_rows[0].get('unresolved_conflicts')
                    ):
                        raise ValueError(
                            f"revise requires an exact revision ID or a matching --expected-digest "
                            f"(key '{args.identifier}' -> active ID: {active_rows[0]['metadata']['id']}; "
                            f"run `show {args.identifier}` for the latest digest)"
                        )
                    raise ValueError(
                        f"{args.command} requires an exact revision ID, not a key "
                        f"(candidates for '{args.identifier}': {cand_str})"
                    )
            old = target_row['metadata']
            target_dir = (store.root / target_row['path']).parent
            if getattr(args, 'replace_sources', False):
                if not args.source and not getattr(args, 'add_source', None):
                    raise ValueError('--replace-sources requires at least one --source')
                raw_sources = list(args.source or [])
            else:
                raw_sources = list(old.get('sources', []))
                if args.source:
                    raw_sources.extend(args.source)
            if getattr(args, 'add_source', None):
                raw_sources.extend(args.add_source)
            fields['sources'] = source_paths(store.root, raw_sources, target_dir)
            req_scope = getattr(args, 'scope', None)
            if req_scope is not None and req_scope != old['scope']:
                raise ValueError('Revision scope must match predecessor; create a new key for a different scope')
            req_pin = getattr(args, 'pin', None)
            pinned = old.get('pinned', False) if req_pin is None else req_pin
            if args.command == 'retract':
                pinned = False
            if pinned and getattr(args, 'summary', None) is None:
                raise ValueError('Revising a pinned core memory requires a new --summary so views/boot.md stays updated')
            basis = args.basis or old['basis']
            fields['basis'] = basis
            req_kind = getattr(args, 'kind', None)
            new_kind = req_kind or ('fact' if old['kind'] == 'inference' and basis != 'inferred' else old['kind'])
            if getattr(args, 'title', None) is not None and not args.title.strip():
                raise ValueError('title cannot be empty')
            if getattr(args, 'topic', None) is not None and not args.topic.strip():
                raise ValueError('topic cannot be empty')
            new_title = args.title if getattr(args, 'title', None) is not None else old['title']
            new_topic = args.topic if getattr(args, 'topic', None) is not None else old['topic']
            fields.update(key=old['key'], title=new_title, topic=new_topic, kind=new_kind,
                          scope=old['scope'], previous=resolved_id, pinned=pinned,
                          expected_digest=args.expected_digest,
                          aliases=old.get('aliases', []) if parsed_aliases is None else parsed_aliases,
                          boot_order=old.get('boot_order', 100),
                          retract=args.command == 'retract',
                          allow_shrink=bool(getattr(args, 'allow_shrink', False)))
            for name in ('valid_from', 'valid_until'):
                val = getattr(args, name, None)
                fields[name] = old.get(name) if val is None else val or None
        result = store.remember(**fields)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        for warn_msg in result.get('warnings') or ():
            print(f'Memory warning: {warn_msg}', file=sys.stderr)
        report_boot(store, only_warning=True)
        return 0
    except (ValueError, OSError, UnicodeError, sqlite3.Error) as exc:
        if tracing and trace_valid:
            event = receipt('', command=args.command, query=getattr(args, 'query', None),
                            metrics=dict(store.metrics), started=started, exit_code=1, error=str(exc))
            event['parameters'] = parameters(args)
            try:
                append_trace(store, tracing, event)
            except (ValueError, OSError) as trace_error:
                print(f'Trace failed: {trace_error}', file=sys.stderr)
        print(f'Memory failed: {exc}', file=sys.stderr)
        return 1


def report_boot(store, only_warning=False):
    """Emit core usage meter to stderr; stdout JSON stays clean. Healthy writes stay quiet (only_warning)."""
    try:
        text = store.files.read('views/boot.md')[0].decode()
    except FileNotFoundError:
        return
    usage = boot_usage(text)
    if not only_warning or usage['warning']:
        print(format_boot_usage(usage), file=sys.stderr)


def finish_read(args, store, output, items, started):
    metrics = dict(store.metrics, results_forwarded=len(items), profile=getattr(args, 'profile', None),
                   session_role=session_role())
    event = receipt(output, command=args.command, query=getattr(args, 'query', None),
                    sources=source_refs(items), metrics=metrics, started=started)
    event['parameters'] = parameters(args)
    if getattr(args, 'trace_file', None):
        append_trace(store, args.trace_file, event)
    print(output, end='')
    if getattr(args, 'stats', False):
        print(json.dumps(dict(metrics, output_bytes=event['output_bytes'],
                              estimated_tokens=event['estimated_tokens'], token_method=event['token_method'],
                              command_elapsed_ms=event['elapsed_ms']), ensure_ascii=False), file=sys.stderr)


def myself_main(argv=None):
    """Unified entrypoint for `myself.py` when the optional `personal_app` module is not installed."""
    delegated = _dispatch_extended(argv)
    if delegated is not None:
        return delegated
    raw = list(sys.argv[1:] if argv is None else argv)
    prefix = argparse.ArgumentParser(add_help=False)
    prefix.add_argument('--root', type=Path, default=bank_root())
    global_args, rest = prefix.parse_known_args(raw)
    if not check_v1_allowed(global_args.root, raw):
        print(V1_FAIL_MESSAGE, file=sys.stderr)
        return 1
    if rest and rest[0] in ('sync', 'rebuild', 'rebuild-index', 'doctor', 'boot', 'audit', 'harmonize',
                            'search', 'recent', 'show', 'history', 'read', 'remember', 'revise', 'retract'):
        return main(['--root', str(global_args.root), *rest])

    parser = HelpfulArgumentParser(
        prog=cli_prog(),
        description='Cross-agent shared context & memory (Thymisou / tymis)',
        skip_value_flags=('--root',),
        extra_choice_hints={'tool': 'tools', 'list': 'memory search'},
    )
    parser.add_argument('--root', type=Path, default=bank_root(), help='Memory bank root directory')
    commands = parser.add_subparsers(dest='command', required=True)
    context = commands.add_parser('context', help='Read relevant memories and project tool catalog pointers')
    context.add_argument('query', nargs='?', default='', help='Context topic or question')
    context.add_argument('--now', help='Effective ISO8601 timestamp with offset; defaults to current Jakarta time')
    context.add_argument('--project', help='Target project code or alias')
    context.add_argument('--task', type=int, help='Specific task ID')
    context.add_argument('--known-core', help='SHA256 of views/boot.md already loaded')
    context.add_argument('--no-core', action='store_true', help='Skip resending boot.md when already loaded')
    context.add_argument('--profile', choices=('full', 'focused', 'memory-only'),
                         help='full (compatibility default), focused, memory-only (child session default)')
    context.add_argument('--memory-limit', type=int, default=5, help='Maximum memory records (default 5)')
    context.add_argument('--task-limit', type=int, default=8, help='Maximum tasks (default 8)')
    context.add_argument('--budget-bytes', type=int, default=16000, help='Maximum output bytes (default 16000)')
    context.add_argument('--json', action='store_true', help='JSON output')
    context.add_argument('--stats', action='store_true', help='Emit actual output metrics to stderr')
    context.add_argument('--trace-file', help='Retrieval metadata JSONL path under history/evaluations/<SESSION>/')
    commands.add_parser('memory', help='Unified memory CLI: search, read, show, history, remember, revise, retract, harmonize, doctor, audit')
    commands.add_parser('tools', help='Tiered tool catalog (Tier-1 Global & Tier-2 Project) and friction logger')
    commands.add_parser('hook', help='Agent hook entrypoint (session-start / prompt / stop / pre-tool-use) for Memory Protocol v3')
    commands.add_parser('hooks', help='Cross-agent hook management: install, uninstall, status, doctor, report')
    commands.add_parser('export-dist', help='Export clean memory-engine framework to a distribution repo directory')
    commands.add_parser('init', help='Initialize memory bank directory, initial views, and onboarding.md')
    commands.add_parser('llm', help='Stateless token-saving LLM worker via any OpenAI-compatible endpoint (models, pipe, ask, map)')
    commands.add_parser('mcp', help='Zero-dependency stdio MCP server for Cursor, Windsurf, and MCP clients')
    args = parser.parse_args(rest)
    args.root = global_args.root
    try:
        from datetime import datetime
        from .composer import compose_context, serialize_context
        started = time.perf_counter()
        trace_store = Store(args.root)
        trace_valid = False
        if args.trace_file:
            trace_path(trace_store, args.trace_file)
            trace_valid = True
        child = is_child()
        args.profile = args.profile or ('memory-only' if child else 'full')
        args.no_core = args.no_core or child
        metrics = {'session_role': session_role()}
        snapshot = compose_context(
            args.root, args.query, now=datetime.fromisoformat(args.now) if args.now else None,
            project=args.project, task_id=args.task, known_core=args.known_core,
            no_core=args.no_core, profile=args.profile,
            memory_limit=args.memory_limit, task_limit=args.task_limit, budget_bytes=args.budget_bytes,
            output_format='json' if args.json else 'text', metrics=metrics)
        output = serialize_context(snapshot, json_output=args.json, mutate=True)
        metrics.update(results_forwarded=len(snapshot['memory']['items']),
                       results_omitted=snapshot['memory']['omitted_items'],
                       budget_trimmed=snapshot['limits']['budget_trimmed'])
        event = receipt(output, command='myself.context', query=args.query,
                        sources=source_refs(snapshot['memory']['items']), metrics=metrics, started=started)
        event['domain_sources'] = {name: snapshot[name].get('source') for name in ('router', 'activity')}
        event['parameters'] = parameters(args)
        if args.trace_file:
            append_trace(trace_store, args.trace_file, event)
        print(output, end='')
        if args.stats:
            print(json.dumps(event, ensure_ascii=False), file=sys.stderr)
        return 0
    except (ValueError, OSError, sqlite3.Error) as exc:
        if locals().get('trace_valid'):
            event = receipt('', command='myself.context', query=args.query, started=started,
                            exit_code=1, error=str(exc), metrics=locals().get('metrics'))
            event['parameters'] = parameters(args)
            try:
                append_trace(trace_store, args.trace_file, event)
            except (ValueError, OSError) as trace_error:
                print(f'Trace failed: {trace_error}', file=sys.stderr)
        print(f'Shared context failed: {exc}', file=sys.stderr)
        return 1
