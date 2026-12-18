"""Tiered tool catalog (Tier-1 Global vs Tier-2 Per-Project) and friction logger.

Generic framework entries live in this module; machine-specific or per-project entries
are loaded automatically from `rules/tools.local.json` (or `memory/tools.local.json`) when present.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import uuid
from zoneinfo import ZoneInfo

from .argparse_help import HelpfulArgumentParser
from .filesystem import LAYOUT_MARKER, bank_root as _bank_root, code_root as _code_root

JAKARTA = ZoneInfo('Asia/Jakarta')
FRICTION_KINDS = ('cli', 'context', 'manual-repeat', 'bug', 'design')
FRICTION_LEVELS = ('implementation', 'design')
LOCAL_TOOLS_REL = Path('rules/tools.local.json')
LEGACY_LOCAL_TOOLS_REL = Path('memory/tools.local.json')
_TRANSCRIPT_SRC_RE = (
    r'(?:conversations/[^\s\'"]*\.db|transcript(?:_full)?\.jsonl|\.claude/projects|\.codex/sessions|rollout-[^\s\'"]*\.jsonl)'
)


def bank_root() -> Path:
    return _bank_root()


BASE_GLOBAL_TOOLS = [
    {
        'id': 'hooks',
        'name': 'Cross-Agent Hooks, Retrieval Gate & PreToolUse Guard (Memory Protocol v3)',
        'tier': 'tier-1',
        'mode': 'hook/install/doctor/report',
        'short': 'hooks <status|doctor|report|install>',
        'command': 'python3 myself.py hooks <install|uninstall|status|doctor|report> [--agent claude|codex|agy|gemini|cursor|windsurf|all] | python3 myself.py hook <session-start|prompt|stop|pre-tool-use> --agent <claude|codex|agy|gemini|cursor>',
        'when_to_use': 'Non-destructively install or uninstall cross-agent hooks and MCP integrations (Claude Code, Codex, Antigravity, Gemini CLI, Cursor, Windsurf), inspect status and diagnostics for schema/latency/fail-open errors and PreToolUse/MCP probes (doctor), or view gate distribution, latency, and error summaries (report). Hooks inject core context (<myself-session>) on session start, run the deterministic prompt gate (<myself-context>) per turn with active project awareness, keep optional Stop checks aligned, and enforce the fail-closed PreToolUse safety guard for external/mutating/irreversible actions including child sessions; child sessions (MYSELF_SESSION_ROLE=child) receive views/child.md. Guide: docs/system/hooks.md.',
        'triggers': ['hook', 'hooks', 'pretooluse', 'pre-tool-use', 'sessionstart', 'subagentstart'],
    },
    {
        'id': 'context',
        'name': 'Shared Personal Context',
        'tier': 'tier-1',
        'mode': 'read-only',
        'short': 'context "<topic>" --no-core',
        'command': 'python3 myself.py context "<query>" [--no-core] [--profile focused|full|memory-only] [--project <project>] [--task <id>] [--json]',
        'when_to_use': 'Run at session start or whenever topic, project, or time context shifts. Pass --no-core after reading views/boot.md so core memory is not loaded twice; use --profile focused for non-schedule topics. Child sessions (MYSELF_SESSION_ROLE=child): omit core, default memory-only; see docs/protocol/DELEGATION.md.',
        'triggers': ['context', 'shared context', 'konteks bersama'],
    },
    {
        'id': 'memory',
        'name': 'Shared Memory Engine (Single Entrypoint)',
        'tier': 'tier-1',
        'mode': 'read-write',
        'short': 'memory <search|read|show|remember|revise|retract|doctor>',
        'command': 'python3 myself.py memory <search [-q Q1 -q Q2] [--detail metadata|snippet|brief|full]|read|show <ID/KEY...>|history|remember [--strict-state] --stdin|revise <ID|KEY> --expected-digest <SHA> --stdin|retract <ID> --expected-digest <SHA> --reason "..."|harmonize [--apply]|doctor [--full]|audit [--full]> ...',
        'when_to_use': 'Targeted search (--profile quick --detail brief|full), multi-query in a single process (-q "topic 1" -q "topic 2" or Store.search_many(..., compact=True)), sectioned reading (read ID --outline/--section/--query), full document + digest strictly before revision (show KEY; use read for inspection), shell-escape-free single-step writes (remember/revise --stdin <<\'EOF\' [--add-source ...]; revise accepts a unique active key when --expected-digest matches and prints active candidate IDs on rejection), and duplicate project scope audit/migration + state fragmentation checks (harmonize [--apply]). Self-healing CLI parser prints subcommand options and nearest flag suggestions. Boot usage meter prints on stderr (always for sync/rebuild/doctor; on writes when nearly full). Child sessions (MYSELF_SESSION_ROLE=child): search/context default to quick, boot prints views/child.md, remember/revise/retract require --delegated (docs/protocol/DELEGATION.md).',
        'triggers': ['memory', 'memori', 'ingatan', 'remember', 'revise', 'retract', 'harmonize'],
        'guard': {
            'unlock_patterns': ['memory read', 'memory revise', 'memory retract', 'PROTOCOL.md'],
            'shell_regex': r'\bmemory show(?:\s+(?!-)[^\s|;&>]+){2,}|\bmemory show\b[^|;&\n]*\|\s*(?:head|tail|rg|grep|sed)\b',
            'message': ('`memory show` prints full document JSON (including source hashes; large docs ~20 KB per ID) '
                        'and is intended for revisions. For reading, use `python3 myself.py memory read <ID> --outline` '
                        'then `--section N` or `--query "..."`. Repeat this command if you genuinely need the full document for revise.'),
        },
    },
    {
        'id': 'llm',
        'name': 'Stateless LLM Worker (Pipe / Ask / Search / Map / Models)',
        'tier': 'tier-1',
        'mode': 'read-only',
        'short': 'llm <ask|search|map|pipe|models>',
        'command': 'python3 myself.py llm <models | pipe [-g REGEX] [-q "<question>"] | ask -p "<prompt>" -f <files...> [--json-schema ...] | search -q "<what to locate>" [-k keyword] <paths...> | map --spec <jobs.jsonl> -p "<prompt>">',
        'when_to_use': 'Large command output of unknown size goes through pipe (spills raw to a file and shows head, error/warn lines and tail without an LLM call; -q asks the LLM). search returns verified path:Lstart-Lend ranges for "where is X" (rg prefilter with -k). ask understands or summarizes large documents, code interactions, or several files; map fans out JSONL batches. Always read exact code line ranges before editing.',
        'triggers': ['llm', 'llm ask', 'llm search', 'llm map', 'llm pipe', 'summarize log'],
    },
    {
        'id': 'tools',
        'name': 'Tiered Tool Catalog, Transcripts & Metacognition Friction Logger',
        'tier': 'tier-1',
        'mode': 'read-write',
        'short': 'tools [query|--project|--workflow] | friction | log-friction | transcripts',
        'command': 'python3 myself.py tools [query | --query <query>] [--project <project>] [--workflow <id>] [--json] | log-friction ... | friction [--status open|resolved|all | --all] [--limit N] ... | transcripts [--search <regex> [--role assistant,user,call]] [--since 30d|all] [--agent all|agy|claude|codex] [--session <id> [--full]] [--grep <regex>] [--dump-dir <dir>] [--json]',
        'when_to_use': 'Discover global/project tools without scanning many READMEs, inspect standard workflows, record friction (log-friction), review friction periodically (friction --all --limit N), search past agent replies/user prompts across sessions (transcripts --search), or run read-only cross-agent transcript audits (transcripts).',
        'triggers': ['tool catalog', 'katalog tool', 'daftar tool', 'friction', 'friksi', 'log-friction', 'workflow'],
    },
    {
        'id': 'transcripts',
        'name': 'Cross-Agent Transcript Extractor & Conversation Search (Read-Only)',
        'tier': 'tier-1',
        'mode': 'read-only',
        'short': 'tools transcripts [--search RE] [--since 30d] [--agent all] [--session ID] [--grep RE]',
        'command': 'python3 myself.py tools transcripts [--search <regex> [--role assistant,user,call] [--full]] [--agent all|agy|claude|codex] [--since <ISO|30d|7d|all>] [--until <ISO>] [--session <id-prefix> [--full]] [--grep <regex>] [--limit N] [--dump-dir <dir>] [--top N] [--json]',
        'when_to_use': 'Search past conversation content (assistant replies + user prompts across Antigravity, Claude, and Codex) with `--search <regex>` (default `--since 30d`, `--role assistant,user`; pass `--since all` for full history and `--session <id> --role assistant,user --full` to read the matched turn in full) BEFORE re-researching a codebase when the user recalls a prior chat/reply that is not in memory. Also extracts normalized tool calls, generations, user turns, assistant replies, real error categories, compaction counts, and carry-forward token costs; inspect one session with `--session <id>`, check command usage with `--grep <regex>`, or export `--dump-dir` calls/gens/users/replies JSONL.',
        'triggers': [
            'transcripts', 'zero-derailment', 'token audit', 'session logs', 'transkrip',
            'sesi sebelah', 'session timeline', 'grep transcripts', 'past conversation',
            'search chat', 'assistant reply', 'previous chat', 'percakapan sebelumnya',
            'chat sebelumnya', 'jawaban agent', 'balasan agent',
        ],
        'guard': {
            'unlock_patterns': ['tools transcripts', 'transcripts.py'],
            'shell_regex': (
                r'(?:\bpython3?(?:\.\d+)?\s+(?:-c\b|-\s|-$)|\bsqlite3\b|\bjq\b)[\s\S]*?' + _TRANSCRIPT_SRC_RE
                + r'|' + _TRANSCRIPT_SRC_RE + r'[^\n|]*\|\s*(?:\bpython3?(?:\.\d+)?\s+(?:-c\b|-\s|-$)|\bjq\b)'
            ),
            'write_path_regex': r'^(?![\s\S]*/memory_engine/)[\s\S]*\.py$',
            'write_content_regex': _TRANSCRIPT_SRC_RE,
            'message': ('Ad-hoc parsing of raw agent transcripts (conversations/*.db, transcript.jsonl, ~/.claude/projects, '
                        '~/.codex/sessions). Use `python3 myself.py tools transcripts --search <regex>` to search past '
                        'assistant replies/user turns, `--session <id-prefix> [--full]` for one session timeline, '
                        '`--grep <regex> --since 7d` for command-usage questions, or `--dump-dir <dir>` for normalized '
                        'calls/gens/users/replies JSONL. Repeat this command only if the tool lacks the field you need.'),
        },
    },
    {
        'id': 'mcp',
        'name': 'Zero-Dependency MCP Stdio Server',
        'tier': 'tier-1',
        'mode': 'mcp-server',
        'short': 'mcp [--root <bank>]',
        'command': 'python3 myself.py [--root <bank>] mcp',
        'when_to_use': 'Expose the memory bank and optional LLM worker over stdio JSON-RPC 2.0 (NDJSON and Content-Length framing) for Cursor, Windsurf, and any MCP-compatible IDE/client.',
        'triggers': ['mcp', 'cursor', 'windsurf', 'mcp server'],
    },
    {
        'id': 'export-dist',
        'name': 'Clean Distribution Exporter & Bank Initializer',
        'tier': 'tier-1',
        'mode': 'export/init',
        'short': 'export-dist <dir> | init',
        'command': 'python3 myself.py export-dist <target_dir> [--no-tests] [--json] | python3 myself.py init [--reset-onboarding]',
        'when_to_use': 'Export the clean memory system framework (excluding personal data/modules) into a distribution directory with automated privacy checks and standalone test execution, or initialize a new memory bank directory layout and onboarding.md.',
        'triggers': ['export-dist', 'distribution', 'distribusi', 'onboarding', 'init bank'],
    },
    {
        'id': 'xvfb',
        'name': 'Isolated Headless GUI Test Runner',
        'tier': 'tier-1',
        'mode': 'test-runner',
        'short': 'xvfb-run -a -d <gui_test>',
        'command': 'xvfb-run -a -d <gui_test_command>',
        'when_to_use': 'Run GTK/Flutter/Playwright/Chrome GUI tests without disrupting the active user display; always close test browsers in try/finally.',
        'triggers': ['xvfb', 'xvfb-run', 'gui test', 'tes gui', 'headless gui'],
    },
]

BASE_WORKFLOWS = {
    'new-tool-registration': {
        'id': 'new-tool-registration',
        'title': 'Automatic Registration Procedure When Creating/Updating Tools (Tier-1 & Tier-2)',
        'steps': [
            '1. Tier-1 Tools (Global in the memory bank, used across contexts): update `rules/tools.local.json` (or `memory_engine/tools_catalog.py` for core system tools) and `rules/tools.md` in the same session before closing the task.',
            '2. Tier-2 Tools (Per-Project, e.g., app-specific debugging/authoring/review utilities in a project repo): store full documentation in that repo at `<repo>/docs/developer-tools/README.md` (and run `python3 docs/developer-tools/inventory.py --write` if present).',
            '3. When a project adds its first Tier-2 catalog or expands its main capabilities, add/update its thin pointer in `rules/tools.local.json` (`project_catalogs`) and the Tier-2 table in `rules/tools.md`.',
        ],
    },
    'friction-retro': {
        'id': 'friction-retro',
        'title': 'Zero-Derailment Metacognition: Passive Friction Logging & Periodic Review',
        'steps': [
            '1. While working on the main task: focus 100% on finishing it. Do not run efficiency analyses every turn when nothing is wrong.',
            '2. When hitting real friction (retry >= 2x, >= 3 repeated manual steps, or bloated tool output): if the fix is small and purely local implementation-level, apply it after the main task finishes, report directly to the user, and record it in memory (`myself.py memory remember/revise`).',
            '3. When friction needs deeper analysis or falls outside the current task: do not derail the task; append a 1-line record via `python3 myself.py tools log-friction --kind <cli|context|manual-repeat|bug|design> --summary "..." [--project <project>] [--proposal "..."]`.',
            '4. Periodic review after several tasks: run `python3 myself.py tools friction`. Implementation-level fixes may be applied directly (report + record in memory); design-level or global-rule changes (`AGENTS.md`, `views/boot.md`, `docs/protocol/PROTOCOL.md`, architecture) MUST obtain explicit user confirmation first.',
            '5. Transcript evidence for a Zero-Derailment audit: start with `python3 myself.py tools transcripts --since <window> --dump-dir <scratch>/dump` and analyze the normalized calls/gens/users JSONL; use `--session <id>` for one session timeline and `--grep <regex>` for command-usage questions. Do not re-decode conversations/*.db, transcript.jsonl, ~/.claude/projects, or ~/.codex/sessions with ad-hoc scripts; if a field is missing, extend `memory_engine/transcripts.py`.',
        ],
    },
    'memory-harmonize': {
        'id': 'memory-harmonize',
        'title': 'Memory Harmonization Protocol (Canonical Scope Normalization & Project State Consolidation)',
        'steps': [
            '1. Run a read-only preview first: `python3 myself.py memory harmonize` to inspect revision chains with non-canonical scopes (`safe_scope_migrations`), key collisions (`scope_key_collisions`), and projects with >1 active `kind=state` document (`fragmented_project_states`).',
            '2. Apply canonical scope migrations atomically (automatically refreshes `source_digests`, FTS5 index, and `views/`): `python3 myself.py memory harmonize --apply`.',
            '3. If entries remain in `fragmented_project_states` or `scope_key_collisions`, inspect sources via `myself.py memory show <ID>` and consolidate into one primary `state` key per project via `revise` and `retract` on duplicates.',
            '4. Verify final integrity: `python3 myself.py memory audit --json` (confirm `ok: true` and `errors: []`).',
        ],
    },
}


def _read_local_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _as_tuple(value, fallback: tuple[str, ...] = ()) -> tuple[str, ...]:
    if not value:
        return fallback
    if isinstance(value, str):
        return (value,) if value.strip() else fallback
    if isinstance(value, (list, tuple)):
        items = tuple(str(x).strip() for x in value if isinstance(x, str) and x.strip())
        return items or fallback
    return fallback


def load_catalog(root: Path | None = None) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    """Merge the base framework catalog with `rules/tools.local.json` when present."""
    target_root = Path(root).resolve() if root is not None else bank_root()
    ignore_local = os.environ.get('MYSELF_IGNORE_LOCAL_TOOLS', '').strip().casefold() in ('1', 'true', 'yes')

    local_sources: list[dict] = []
    if not ignore_local:
        local_path = target_root / LOCAL_TOOLS_REL
        if not local_path.is_file():
            local_path = target_root / LEGACY_LOCAL_TOOLS_REL
        target_local = _read_local_json(local_path)
        if target_local:
            local_sources.append(target_local)

    tools_by_id: dict[str, dict] = {}
    for src in local_sources:
        raw_tools = src.get('global_tools')
        if not isinstance(raw_tools, list):
            continue
        for item in raw_tools:
            if isinstance(item, dict) and item.get('id'):
                tools_by_id[str(item['id'])] = dict(item)
    for item in BASE_GLOBAL_TOOLS:
        tools_by_id.setdefault(item['id'], dict(item))

    workflows: dict[str, dict] = {}
    for src in local_sources:
        raw_workflows = src.get('workflows')
        if not isinstance(raw_workflows, dict):
            continue
        for key, item in raw_workflows.items():
            if isinstance(item, dict):
                workflows[str(key)] = dict(item, id=str(item.get('id') or key))
    for key, item in BASE_WORKFLOWS.items():
        workflows.setdefault(key, dict(item))

    projects: dict[str, dict] = {}
    for src in local_sources:
        raw_projects = src.get('project_catalogs')
        if not isinstance(raw_projects, dict):
            continue
        for key, item in raw_projects.items():
            if isinstance(item, dict):
                pkey = str(item.get('key') or key)
                entry = dict(item, key=pkey)
                aliases = _as_tuple(entry.get('aliases'), (pkey,))
                if pkey.casefold() not in {a.casefold() for a in aliases}:
                    aliases = (pkey, *aliases)
                entry['aliases'] = aliases
                if 'scope_aliases' in entry:
                    entry['scope_aliases'] = _as_tuple(entry.get('scope_aliases'))
                projects[str(key)] = entry

    return list(tools_by_id.values()), workflows, projects


def _alias_matches_query(alias: str, q_cf: str, query_tokens: set[str]) -> bool:
    term = alias.strip().casefold()
    if not term:
        return False
    if term in query_tokens:
        return True
    if any(ch in term for ch in ('-', ' ', '/', '.')):
        return bool(re.search(rf'(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])', q_cf))
    return False


def _short_tool_label(item: dict) -> str:
    short = str(item.get('short') or '').strip()
    if short:
        return short
    tid = str(item.get('id') or '').strip()
    cmd = str(item.get('command') or '').strip()
    if cmd:
        first = cmd.split('|')[0].strip()
        first = re.sub(r'^python3\s+(?:-I\s+)?\S*myself\.py\s+', '', first)
        return first[:56].rstrip()
    return tid


def render_structure_and_tools_overview(root: Path | None = None, *, compact: bool = False) -> str:
    """Summarize bank/code layout and active Tier-1 tools for <myself-session>."""
    b_root = Path(root).resolve() if root else bank_root().resolve()
    c_root = _code_root().resolve()
    tools, _, projects = load_catalog(b_root)
    if compact:
        if c_root != b_root:
            loc = f'Bank `{b_root}` (`facts/projects/episodes/views` engine-managed, DO NOT edit manually) · Code `{c_root}` (`memory_engine/`, `scripts/`)'
        else:
            loc = f'Bank & code `{b_root}` (`facts/projects/episodes/views` engine-managed, DO NOT edit manually)'
        tool_ids = ', '.join(f'`{it["id"]}`' for it in tools if it.get('id'))
        return (
            '## Myself Structure & Core Tools\n'
            f'- {loc}\n'
            f'- Tier-1 tools (`myself.py <subcmd>` / CLI): {tool_ids}. Details: `myself.py tools [query|--project X]`.'
        )
    lines = ['## Myself Structure & Core Tools']
    if c_root != b_root:
        lines.append(
            f'- Bank (`{b_root}`): `myself.py` (shim), `AGENTS.md`, `rules/` (`sop/`, `projects/`, `agents/`, `tools.md`), '
            '`facts/`·`projects/`·`episodes/`·`views/`·`sources/evidence/` (engine-managed — DO NOT edit manually), '
            '`data/`, `.index/`.'
        )
        code_dirs = ['`memory_engine/` (`store`, `cli`, `composer`, `tools_catalog`, `hooks/`)']
        if (c_root / 'personal_app').is_dir():
            code_dirs.append('`personal_app/`')
        if (c_root / 'scripts').is_dir():
            code_dirs.append('`scripts/`')
        code_dirs.extend(['`docs/`', '`tests/`'])
        lines.append(f'- Code (`{c_root}`): ' + ', '.join(code_dirs) + '.')
    else:
        lines.append(
            f'- Bank & code (`{b_root}`): `myself.py`, `AGENTS.md`, `rules/`, '
            '`facts/`·`projects/`·`episodes/`·`views/` (engine-managed — DO NOT edit manually), `sources/`, `memory_engine/` (`hooks/`), `docs/`, `tests/`.'
        )
    labels = [_short_tool_label(it) for it in tools if it.get('id')]
    if labels:
        lines.append('- Tier-1 tools (`myself.py <subcmd>` / CLI): ' + ' · '.join(f'`{lbl}`' for lbl in labels) + '.')
    if projects:
        proj_list = ', '.join(sorted(projects))
        lines.append(
            f'- Details, SOPs & Tier-2: `python3 {b_root / "myself.py"} tools [query | --project <code> | --workflow <id>]` (projects: {proj_list}).'
        )
    else:
        lines.append(f'- Details & SOPs: `python3 {b_root / "myself.py"} tools [query | --workflow <id>]`.')
    return '\n'.join(lines)


def resolve_global_tools(query: str = '', root: Path | None = None, limit: int = 4) -> list[dict]:
    """Return compact Tier-1 tool pointers whose triggers/aliases match query."""
    if not query or not query.strip():
        return []
    tools, _, _ = load_catalog(root)
    q_cf = query.casefold()
    query_tokens = set(re.findall(r'[a-z0-9_]+', q_cf))
    matched: list[dict] = []
    for item in tools:
        terms = list(item.get('triggers') or ()) + list(item.get('aliases') or ())
        if not terms:
            continue
        if any(_alias_matches_query(str(term), q_cf, query_tokens) for term in terms):
            matched.append(dict(item))
            if limit > 0 and len(matched) >= limit:
                break
    return matched


def resolve_project_tools(project: str | None = None, query: str = '', cwd: Path | None = None,
                          root: Path | None = None) -> dict | None:
    """Return a compact Tier-2 project catalog pointer when a project is matched."""
    _, _, projects = load_catalog(root)
    if project:
        proj_token = project.removeprefix('project:').strip().casefold()
        if proj_token:
            for entry in projects.values():
                if entry['key'].casefold() == proj_token or any(
                        a.casefold() == proj_token for a in entry.get('aliases', ())):
                    return dict(entry)
    if query:
        q_cf = query.casefold()
        query_tokens = set(re.findall(r'[a-z0-9_]+', q_cf))
        for entry in projects.values():
            if any(_alias_matches_query(str(alias), q_cf, query_tokens) for alias in entry.get('aliases', ())):
                return dict(entry)
    if cwd is not None:
        try:
            resolved_cwd = Path(cwd).expanduser().resolve()
            for entry in projects.values():
                repo = entry.get('repo_path') or ''
                if not repo:
                    continue
                resolved_repo = Path(str(repo)).expanduser().resolve()
                if resolved_cwd == resolved_repo or resolved_cwd.is_relative_to(resolved_repo):
                    return dict(entry)
        except OSError:
            pass
    return None


def friction_file(root: Path) -> Path:
    resolved = Path(root).resolve()
    if (resolved / 'data').is_dir() or (resolved / LAYOUT_MARKER).is_file():
        return resolved / 'data/friction.jsonl'
    legacy = resolved / 'memory/evaluations/friction.jsonl'
    return legacy if legacy.exists() else (resolved / 'data/friction.jsonl')


def _append_locked_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f'Friction file must not be a symlink: {path}')
    lock_path = path.parent / '.friction.lock'
    with lock_path.open('a', encoding='utf-8') as lock_stream:
        fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX)
        try:
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)


def log_friction(root: Path, *, kind: str, summary: str, project: str | None = None,
                 proposal: str | None = None, level: str = 'implementation',
                 actor: str | None = None) -> dict:
    if kind not in FRICTION_KINDS:
        raise ValueError(f'kind must be one of: {", ".join(FRICTION_KINDS)}')
    if level not in FRICTION_LEVELS:
        raise ValueError(f'level must be one of: {", ".join(FRICTION_LEVELS)}')
    clean_summary = ' '.join((summary or '').split())
    if not clean_summary:
        raise ValueError('Friction summary must not be empty')
    clean_project = project.removeprefix('project:').strip() if project else ''
    path = friction_file(root)
    record = {
        'id': uuid.uuid4().hex[:12],
        'recorded_at': datetime.now(JAKARTA).isoformat(timespec='seconds'),
        'status': 'open',
        'kind': kind,
        'level': level,
        'project': clean_project or None,
        'summary': clean_summary[:500],
        'proposal': ' '.join(proposal.split())[:500] if proposal else None,
        'actor': (actor or os.environ.get('MEMORY_ACTOR') or '').strip() or 'agent',
    }
    _append_locked_jsonl(path, record)
    return record


def _read_friction_items(path: Path, *, status: str = 'open') -> list[dict]:
    if not path.is_file():
        return []
    items_by_id: dict[str, dict] = {}
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get('event') == 'resolve' and row.get('target_id') in items_by_id:
            items_by_id[row['target_id']]['status'] = 'resolved'
            items_by_id[row['target_id']]['resolved_at'] = row.get('recorded_at')
            items_by_id[row['target_id']]['resolution_note'] = row.get('note')
        elif row.get('id'):
            items_by_id[row['id']] = row
    items = list(items_by_id.values())
    if status != 'all':
        items = [item for item in items if item.get('status') == status]
    return items


def list_friction(root: Path, *, status: str = 'open') -> list[dict]:
    if status not in ('open', 'resolved', 'all'):
        raise ValueError('status must be open, resolved, or all')
    return _read_friction_items(friction_file(root), status=status)


def resolve_friction(root: Path, friction_id: str, *, note: str = '') -> dict:
    clean_id = (friction_id or '').strip()
    if not clean_id:
        raise ValueError('Friction ID must not be empty')
    path = friction_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f'Friction file must not be a symlink: {path}')
    lock_path = path.parent / '.friction.lock'
    with lock_path.open('a', encoding='utf-8') as lock_stream:
        fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX)
        try:
            items = _read_friction_items(path, status='all')
            target = next((item for item in items if item['id'] == clean_id), None)
            if target is None:
                raise ValueError(f'Friction record not found: {clean_id}')
            event = {
                'event': 'resolve',
                'target_id': clean_id,
                'recorded_at': datetime.now(JAKARTA).isoformat(timespec='seconds'),
                'note': ' '.join((note or '').split())[:500] or 'Resolved.',
            }
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
    return dict(target, status='resolved', resolved_at=event['recorded_at'], resolution_note=event['note'])


def render_catalog(payload: dict) -> str:
    lines = ['# myself Tool Catalog (Tier-1 Global & Tier-2 Project Pointers)']
    if payload.get('project_catalog'):
        p = payload['project_catalog']
        lines.extend([
            '',
            f"## Tier-2 Project Catalog: {p.get('name') or p.get('key', '-')}",
            f"- Repo: {p.get('repo_path') or '-'}",
            f"- Local tool catalog: {p.get('catalog_path') or '-'}",
            f"- Rules/runbook: {p.get('rules_path') or '-'}",
            f"- Tool coverage: {p.get('summary') or '-'}",
        ])
    if payload.get('workflow'):
        w = payload['workflow']
        lines.extend(['', f"## Standard Workflow: {w.get('title') or w.get('id', '-')}"])
        lines.extend(w.get('steps') or ())
    if payload.get('global_tools'):
        lines.extend(['', '## Global Tools (Tier-1)'])
        for tool in payload['global_tools']:
            lines.extend([
                f"- **{tool['id']}** ({tool.get('mode') or '-'}): `{tool.get('command') or '-'}`",
                f"  Usage: {tool.get('when_to_use') or '-'}",
            ])
    if payload.get('projects') and not payload.get('project_catalog'):
        lines.extend(['', '## Project Catalog Pointers (Tier-2 — open only when working on that project)'])
        for p in payload['projects']:
            lines.append(
                f"- **{p['key']}** ({p.get('name') or p['key']}): "
                f"`{p.get('catalog_path') or '-'}` — {p.get('summary') or '-'}"
            )
    if payload.get('workflows') and not payload.get('workflow'):
        lines.extend(['', '## Standard Workflows (`myself.py tools --workflow <id>`)'])
        for w in payload['workflows']:
            lines.append(f"- `{w['id']}`: {w.get('title') or w['id']}")
    return '\n'.join(lines) + '\n'


_FRICTION_TYPO_HINTS = {
    'log_friction': 'myself.py tools log-friction --kind <cli|context|manual-repeat|bug|design> --summary "..."',
    'logfriction': 'myself.py tools log-friction --kind <cli|context|manual-repeat|bug|design> --summary "..."',
    'frictions': 'myself.py tools friction [--status open|resolved|all | --all] [--limit N]',
    'resolve-friction': 'myself.py tools friction --resolve <ID> --note "..."',
    'resolve_friction': 'myself.py tools friction --resolve <ID> --note "..."',
    'transcript': 'myself.py tools transcripts [--search <regex>] [--since 30d] [--agent all|agy|claude|codex] [--json]',
}


def main(argv=None, root: Path | None = None) -> int:
    root = Path(root or bank_root()).resolve()
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        if raw and raw[0] in _FRICTION_TYPO_HINTS:
            raise ValueError(f"Unknown subcommand '{raw[0]}'. Use: {_FRICTION_TYPO_HINTS[raw[0]]}")

        if raw and raw[0] == 'transcripts':
            from .transcripts import main as transcripts_main
            return transcripts_main(raw[1:], root=root)

        if raw and raw[0] == 'log-friction':
            parser = HelpfulArgumentParser(
                prog='myself.py tools log-friction',
                description='Append a 1-line friction record without derailing the main task',
            )
            parser.add_argument('--kind', choices=FRICTION_KINDS, required=True,
                                help='Friction category (use cli/context/manual-repeat/bug with --level design to avoid duplicate labels)')
            parser.add_argument('--level', choices=FRICTION_LEVELS, default=None,
                                help='implementation (default; may be fixed directly + report + record in memory) or design (automatic for --kind design; requires user confirmation)')
            parser.add_argument('--summary', required=True, help='Short summary of the friction encountered')
            parser.add_argument('--project', help='Related project code if applicable')
            parser.add_argument('--proposal', help='Short proposed fix')
            parser.add_argument('--actor', help='Agent name')
            parser.add_argument('--json', action='store_true', help='JSON output')
            args = parser.parse_args(raw[1:])
            level = args.level or ('design' if args.kind == 'design' else 'implementation')
            record = log_friction(root, kind=args.kind, summary=args.summary, project=args.project,
                                  proposal=args.proposal, level=level, actor=args.actor)
            if args.json:
                print(json.dumps(record, ensure_ascii=False))
            else:
                print(f"Friction #{record['id']} recorded ({record['kind']}/{record['level']}): {record['summary']}")
            return 0

        if raw and raw[0] == 'friction':
            parser = HelpfulArgumentParser(
                prog='myself.py tools friction',
                description='Review or resolve friction records during periodic evaluation',
            )
            parser.add_argument('--status', choices=('open', 'resolved', 'all'), default='open', help='Filter friction status (default: open)')
            parser.add_argument('--all', action='store_true', help='Show all statuses (alias for --status all)')
            parser.add_argument('--limit', type=int, default=None, help='Limit to the N most recent records')
            parser.add_argument('--resolve', metavar='ID', help='Mark friction ID as resolved')
            parser.add_argument('--note', default='', help='Resolution note for --resolve')
            parser.add_argument('--json', action='store_true', help='JSON output')
            args = parser.parse_args(raw[1:])
            if args.limit is not None and args.limit < 1:
                raise ValueError('--limit must be >= 1')
            effective_status = 'all' if args.all else args.status
            if args.resolve is not None:
                resolved = resolve_friction(root, args.resolve, note=args.note)
                if args.json:
                    print(json.dumps(resolved, ensure_ascii=False))
                else:
                    print(f"Friction #{resolved['id']} marked resolved: {resolved['resolution_note']}")
                return 0
            if args.note:
                raise ValueError('--note can only be used together with --resolve')
            items = list_friction(root, status=effective_status)
            if args.limit is not None:
                items = items[-args.limit:]
            if args.json:
                print(json.dumps({'schema': 'myself.friction/v1', 'status': effective_status, 'items': items},
                                 ensure_ascii=False, indent=2))
            elif not items:
                print(f'No friction records with status={effective_status}.')
            else:
                print(f'# Friction Records ({effective_status}: {len(items)})')
                if effective_status != 'resolved':
                    print('Reminder: implementation-level -> fix directly + report to user + record in memory. design/global rules -> MUST confirm with user first.')
                for item in items:
                    proj = f" · project:{item['project']}" if item.get('project') else ''
                    prop = f"\n  Proposal: {item['proposal']}" if item.get('proposal') else ''
                    print(f"- #{item['id']} [{item['kind']}/{item.get('level', 'implementation')}{proj}] ({item['recorded_at']}): {item['summary']}{prop}")
            return 0

        global_tools, workflows, project_catalogs = load_catalog(root)
        parser = HelpfulArgumentParser(
            prog='myself.py tools',
            description='Tier-1 (Global) tool catalog, Tier-2 (Per-Project) pointers, transcripts & friction management',
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog=(
                'Subcommands:\n'
                '  myself.py tools log-friction --kind <cli|context|manual-repeat|bug|design> --summary "..." [--level implementation|design] [--project P] [--proposal "..."]\n'
                '  myself.py tools friction [--status open|resolved|all | --all] [--limit N] [--resolve ID --note "..."] [--json]\n'
                '  myself.py tools transcripts [--search <regex> [--role assistant,user,call]] [--agent all|agy|claude|codex] [--since 30d|all] [--session <id> [--full]] [--dump-dir <dir>] [--json]'
            ),
        )
        parser.add_argument('query', nargs='?', default='', help='Catalog search keyword or workflow ID')
        parser.add_argument('--query', dest='query_opt', default='', help='Search keyword (alias for positional argument)')
        parser.add_argument('--project', help='Show tool catalog pointer for a specific project')
        parser.add_argument('--workflow', choices=sorted(workflows), help='Show standard workflow steps')
        parser.add_argument('--json', action='store_true', help='JSON output')
        args = parser.parse_args(raw)
        effective_query = (args.query_opt or args.query or '').strip()

        project_cat = resolve_project_tools(args.project, effective_query, root=root)
        if args.project and project_cat is None:
            raise ValueError(f'Project not found in catalog: {args.project}')
        workflow = workflows.get(args.workflow) if args.workflow else None
        q = effective_query.casefold()
        if q and not workflow and q in workflows:
            workflow = workflows[q]
        tools = global_tools
        if q and not project_cat and not workflow:
            tools = [t for t in global_tools if any(
                q in str(t.get(f) or '').casefold() for f in ('id', 'name', 'command', 'when_to_use')
            )]

        catalog_doc = root / 'rules/tools.md'
        if not catalog_doc.is_file():
            catalog_doc = root / 'memory/TOOLS.md'
        payload = {
            'schema': 'myself.tools/v1',
            'catalog_doc': str(catalog_doc),
            'project_catalog': project_cat,
            'workflow': workflow,
            'global_tools': [] if (args.project or args.workflow) else tools,
            'projects': [project_cat] if project_cat else list(project_catalogs.values()),
            'workflows': [{'id': k, 'title': v.get('title') or k} for k, v in workflows.items()],
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(render_catalog(payload), end='')
        return 0
    except (ValueError, OSError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1
