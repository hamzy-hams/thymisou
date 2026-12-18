"""Read-only cross-agent transcript extractor (Antigravity SQLite, Claude JSONL, Codex JSONL).

Extracts normalized tool calls, model generations, user turns, and assistant replies,
classifies real errors (filtering benign non-zero exits like rg/grep/diff no-match),
detects compaction drops, estimates carry-forward token overhead per tool label,
and searches conversation turns across agents.
"""
from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from .argparse_help import HelpfulArgumentParser
from .filesystem import bank_root as _bank_root, code_root as _code_root

SCHEMA = 'myself.transcripts/v1'
AGENTS = ('agy', 'claude', 'codex')
SEARCH_ROLES = ('assistant', 'user', 'call', 'all')
DEFAULT_SEARCH_SINCE = '30d'
CHARS_PER_TOKEN = 3.6
COMPACTION_DROP_RATIO = 0.65

_SYNTHETIC_USER_PREFIXES = (
    '# AGENTS.md instructions for ',
    '<environment_context>',
    '<user_instructions>',
    '<permissions instructions>',
    '<local-command-stdout>',
    'This session is being continued from a previous conversation that ran out of context.',
)
_CLAUDE_CMD_TAG_RE = re.compile(r'^\s*<command-name>/[^<]+</command-name>', re.DOTALL)


def is_synthetic_user_turn(text: str) -> bool:
    """Return True when a recorded user message is harness boilerplate rather than user prose."""
    stripped = text.lstrip()
    if not stripped:
        return True
    if stripped.startswith(_SYNTHETIC_USER_PREFIXES):
        return True
    return bool(_CLAUDE_CMD_TAG_RE.match(stripped))

WRITE_OR_DELEGATE_TOOLS = frozenset({
    'write_file', 'edit_file', 'replace_file_content', 'multi_replace_file_content',
    'Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'apply_patch',
    'invoke_subagent', 'Agent', 'Task', 'spawn_agent',
})

SHELL_TOOLS = frozenset({
    'run_command', 'Bash', 'exec_command', 'shell_command',
})

READ_TOOLS = frozenset({
    'read_file', 'view_file', 'Read',
})

_RELATIVE_DURATION_RE = re.compile(r'^(\d+(?:\.\d+)?)([smhdw])$', re.IGNORECASE)
_AGY_EXIT_RE = re.compile(r'Command exited with code (\d+)')
_CODEX_EXIT_RE = re.compile(r'(?:Process exited with code|Exit code:?)\s+(\d+)')
_CMD_JSON_FALLBACK_RE = re.compile(r'"(?:CommandLine|command|cmd)"\s*:\s*"(.*?)(?<!\\)"')
_PATH_JSON_FALLBACK_RE = re.compile(r'"(?:Path|file_path|AbsolutePath|TargetFile|path)"\s*:\s*"(.*?)(?<!\\)"')
_LEADING_CD_RE = re.compile(r'^(?:cd\s+[^&;|\n]+&&\s*)+')
_LEADING_ENV_RE = re.compile(r'^(?:[A-Za-z_][A-Za-z0-9_]*=(?:\'[^\']*\'|"[^"]*"|\S+)\s+)+')

_BENIGN_SEARCH_BINS = frozenset({'rg', 'grep', 'egrep', 'fgrep', 'diff'})

ERROR_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('python_syntax_quote_escape', re.compile(
        r'SyntaxError:.*(?:line continuation|unterminated|EOL|unexpected character)',
        re.IGNORECASE | re.DOTALL,
    )),
    ('module_not_found', re.compile(
        r'ModuleNotFoundError|ImportError|No module named',
    )),
    ('missing_file_or_path', re.compile(
        r'No such file or directory|FileNotFoundError|does not exist|tidak ditemukan',
        re.IGNORECASE,
    )),
    ('cli_usage_or_flag_error', re.compile(
        r'unrecognized arguments|invalid choice|unknown flag|unknown option|'
        r'error: the following arguments are required|usage:\s',
        re.IGNORECASE,
    )),
    ('memory_cas_or_protocol', re.compile(
        r'expected-digest|allow-shrink|\bdisputed\b|\bdigest\b.*(?:mismatch|tidak cocok|stale|changed)',
        re.IGNORECASE,
    )),
    ('permission_or_hook_deny', re.compile(
        r'Permission denied|Operation not permitted|"decision"\s*:\s*"deny"|'
        r'Hook blocked|blocked by hook|PreToolUse.*deny',
        re.IGNORECASE,
    )),
    ('git_error', re.compile(
        r'(?:^|\n)fatal:\s|error: pathspec|CONFLICT\s|non-fast-forward',
    )),
    ('network_or_http_error', re.compile(
        r'HTTP [45]\d\d|ConnectionError|ReadTimeout|SSLError|URLError|timed out',
        re.IGNORECASE,
    )),
    ('test_assertion_failure', re.compile(
        r'FAILED\s*\(|AssertionError|FAIL:\s+test_',
    )),
    ('timeout_or_killed', re.compile(
        r'TimeoutExpired|\bKilled\b|SIGTERM|SIGKILL|deadline exceeded',
        re.IGNORECASE,
    )),
    ('python_runtime_error', re.compile(
        r'Traceback \(most recent call last\)|'
        r'\b(?:KeyError|TypeError|AttributeError|IndexError|ValueError|NameError|JSONDecodeError|RuntimeError):',
    )),
)


# ------------------------------------------------------------------ protobuf

def decode_varint(buf: bytes | bytearray, idx: int) -> tuple[int, int]:
    """Decode an unsigned base-128 protobuf varint starting at idx."""
    result = 0
    shift = 0
    n = len(buf)
    while True:
        if idx >= n or shift > 70:
            raise IndexError('truncated or malformed varint')
        byte = buf[idx]
        idx += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, idx
        shift += 7


def parse_proto(buf: bytes | bytearray) -> list[tuple[int, int, int | bytes]] | None:
    """Decode raw protobuf wire bytes into (field_num, wire_type, value) tuples."""
    if not isinstance(buf, (bytes, bytearray)):
        return None
    out: list[tuple[int, int, int | bytes]] = []
    idx = 0
    n = len(buf)
    try:
        while idx < n:
            key, idx = decode_varint(buf, idx)
            field_num = key >> 3
            wire_type = key & 7
            if field_num == 0:
                return None
            if wire_type == 0:
                val, idx = decode_varint(buf, idx)
            elif wire_type == 1:
                if idx + 8 > n:
                    return None
                val = bytes(buf[idx:idx + 8])
                idx += 8
            elif wire_type == 2:
                length, idx = decode_varint(buf, idx)
                if idx + length > n:
                    return None
                val = bytes(buf[idx:idx + length])
                idx += length
            elif wire_type == 5:
                if idx + 4 > n:
                    return None
                val = bytes(buf[idx:idx + 4])
                idx += 4
            else:
                return None
            out.append((field_num, wire_type, val))
        return out
    except IndexError:
        return None


def proto_first(buf: bytes | bytearray | None, *field_path: int) -> int | bytes | None:
    """Return the first raw value found by following nested protobuf field numbers."""
    cur: int | bytes | bytearray | None = buf
    for field_num in field_path:
        if not isinstance(cur, (bytes, bytearray)):
            return None
        parsed = parse_proto(cur)
        if parsed is None:
            return None
        nxt = [val for f, _, val in parsed if f == field_num]
        if not nxt:
            return None
        cur = nxt[0]
    return bytes(cur) if isinstance(cur, bytearray) else cur


def proto_str(val: int | bytes | bytearray | None) -> str:
    """Decode a protobuf length-delimited bytes value as UTF-8."""
    if isinstance(val, (bytes, bytearray)):
        return val.decode('utf-8', errors='replace')
    return ''


def unpack_varints(buf: bytes | bytearray | None) -> list[int]:
    """Decode a packed repeated varint byte payload."""
    if not isinstance(buf, (bytes, bytearray)) or not buf:
        return []
    out: list[int] = []
    idx = 0
    n = len(buf)
    try:
        while idx < n:
            val, idx = decode_varint(buf, idx)
            out.append(val)
    except IndexError:
        pass
    return out


# ------------------------------------------------------------------ time

def parse_timestamp_arg(raw: str | None, *, now: datetime | None = None) -> float | None:
    """Parse ISO-8601 date/datetime, relative duration (7d/24h/90m), or Unix epoch."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    ref = now or datetime.now().astimezone()
    rel = _RELATIVE_DURATION_RE.match(text)
    if rel:
        amount = float(rel.group(1))
        unit = rel.group(2).lower()
        mult = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}[unit]
        return (ref - timedelta(seconds=amount * mult)).timestamp()
    try:
        return float(text)
    except ValueError:
        pass
    iso = text[:-1] + '+00:00' if text.endswith(('Z', 'z')) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f'Invalid timestamp {raw!r}: expected ISO-8601, relative duration (e.g. 7d, 24h), or Unix epoch'
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ref.tzinfo)
    return dt.timestamp()


def _parse_iso_ts(raw: object) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _in_range(ts: float | None, since_ts: float | None, until_ts: float | None) -> bool:
    if ts is None:
        return False
    if since_ts is not None and ts < since_ts:
        return False
    if until_ts is not None and ts > until_ts:
        return False
    return True


# ------------------------------------------------------------------ labels & errors

def _extract_command(args_str: str) -> str:
    if not args_str:
        return ''
    try:
        obj = json.loads(args_str)
        if isinstance(obj, dict):
            for key in ('CommandLine', 'command', 'cmd'):
                val = obj.get(key)
                if isinstance(val, str):
                    return val
    except ValueError:
        pass
    match = _CMD_JSON_FALLBACK_RE.search(args_str)
    return match.group(1) if match else args_str


def _extract_path(args_str: str) -> str:
    if not args_str:
        return ''
    try:
        obj = json.loads(args_str)
        if isinstance(obj, dict):
            for key in ('Path', 'file_path', 'AbsolutePath', 'TargetFile', 'path'):
                val = obj.get(key)
                if isinstance(val, str):
                    return val
    except ValueError:
        pass
    match = _PATH_JSON_FALLBACK_RE.search(args_str)
    return match.group(1) if match else ''


def _active_shell_bin(cmd: str) -> str:
    cleaned = _LEADING_CD_RE.sub('', cmd.strip())
    cleaned = _LEADING_ENV_RE.sub('', cleaned).strip()
    if not cleaned:
        return ''
    first = cleaned.split()[0]
    return Path(first).name


def _command_output_body(text: str) -> str:
    if 'Command output:' in text:
        return text.split('Command output:', 1)[1].strip()
    return text.strip()


def is_benign_nonzero_exit(tool: str, args_str: str, exit_code: int | None, out_text: str) -> bool:
    """Return True for benign non-zero exits (e.g. rg/grep/diff returning exit 1 with no error)."""
    if exit_code != 1 or tool not in SHELL_TOOLS:
        return False
    cmd = _extract_command(args_str)
    # Check active command or last piped/chained segment for rg/grep/diff
    segments = re.split(r'\s*(?:&&|\|\||;|\|)\s*', cmd)
    bins = [_active_shell_bin(seg) for seg in segments if seg.strip()]
    if not bins:
        return False
    body = _command_output_body(out_text)
    if bins[-1] in _BENIGN_SEARCH_BINS or (bins[0] in _BENIGN_SEARCH_BINS and not body):
        if not body:
            return True
        if bins[-1] == 'diff' and not re.search(r'No such file|Permission denied|binary files', body, re.IGNORECASE):
            return True
    return False


def classify_error(err_text: str, out_text: str) -> str:
    """Categorize a real tool failure into a normalized English error class."""
    combined = '\n'.join(part for part in (err_text.strip(), _command_output_body(out_text)) if part)
    if not combined:
        return 'other'
    for name, pattern in ERROR_RULES:
        if pattern.search(combined):
            return name
    return 'other'


def _label_command(cmd: str) -> str:
    cleaned = _LEADING_CD_RE.sub('', cmd.strip())
    cleaned = _LEADING_ENV_RE.sub('', cleaned).strip()
    if not cleaned:
        return 'shell: empty'
    myself_match = re.search(r'myself\.py\s+([A-Za-z0-9_-]+)(?:\s+([A-Za-z0-9_-]+))?', cleaned)
    if myself_match:
        sub = myself_match.group(1)
        sub2 = myself_match.group(2)
        if sub in ('memory', 'tools', 'llm', 'hooks', 'hook', 'router') and sub2 and not sub2.startswith('-'):
            return f'myself.py {sub} {sub2}'
        return f'myself.py {sub}'
    prog = _active_shell_bin(cleaned)
    tokens = cleaned.split()
    if prog in ('python', 'python3') or prog.startswith('python3.'):
        if '-m' in tokens and ('unittest' in tokens or 'pytest' in tokens):
            return 'test runner (unittest/pytest)'
        if '-c' in tokens or '<<' in cleaned:
            return 'python ad-hoc (-c/heredoc)'
        return 'python script'
    if prog in ('pytest', 'unittest'):
        return 'test runner (unittest/pytest)'
    if prog in ('rg', 'grep', 'egrep', 'fgrep', 'find', 'ls', 'fd'):
        return 'search/list (rg/grep/find/ls)'
    if prog in ('cat', 'sed', 'head', 'tail', 'awk', 'wc'):
        if '<<' in cleaned or '>' in cleaned:
            return 'shell file write (heredoc/redirect)'
        return 'shell file read (cat/sed/head/tail)'
    if prog == 'git':
        sub = tokens[1] if len(tokens) > 1 and not tokens[1].startswith('-') else ''
        if sub == '-C' and len(tokens) > 3:
            sub = tokens[3]
        return f'git {sub}'.strip()
    if prog in ('curl', 'wget'):
        return 'network (curl/wget)'
    if prog == 'gh':
        return 'gh cli'
    if prog == 'sqlite3':
        return 'sqlite3'
    return f'shell: {prog[:24]}'


def _label_path(path_str: str, *, bank: Path, code: Path, home: Path) -> str:
    if not path_str:
        return 'unknown'
    try:
        resolved = Path(os.path.expanduser(path_str)).resolve()
    except OSError:
        resolved = Path(path_str)
    name = resolved.name
    if name in ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md', 'STATUS.md'):
        return 'AGENTS/STATUS md'
    for base, prefix in ((bank, 'bank'), (code, 'code')):
        try:
            rel = resolved.relative_to(base)
            top = rel.parts[0] if rel.parts else ''
            return f'{prefix}/{top}' if top else prefix
        except ValueError:
            pass
    text = str(resolved)
    if text.startswith(('/tmp/', '/var/tmp/')):
        return 'tmp/scratch'
    if '.gemini/antigravity-cli/brain/' in text:
        return 'agy brain/artifacts'
    if '/.claude/projects/' in text:
        return 'claude transcripts'
    if '/.codex/sessions/' in text:
        return 'codex transcripts'
    try:
        rel_home = resolved.relative_to(home)
        top = rel_home.parts[0] if rel_home.parts else ''
        return f'~/{top}' if top else '~'
    except ValueError:
        return 'other path'


def label_call(tool: str, args_str: str, *, bank: Path, code: Path, home: Path) -> str:
    """Assign a privacy-safe category label to a tool call."""
    if tool in SHELL_TOOLS:
        return _label_command(_extract_command(args_str))
    if tool in READ_TOOLS:
        return f'READ {_label_path(_extract_path(args_str), bank=bank, code=code, home=home)}'
    return f'TOOL {tool or "unknown"}'


# ------------------------------------------------------------------ extractors

def extract_agy(
    agy_dir: Path,
    *,
    since_ts: float | None = None,
    until_ts: float | None = None,
    bank: Path | None = None,
    code: Path | None = None,
    session: str | None = None,
    replies_out: list[dict] | None = None,
    full_text: bool = False,
    messages_only: bool = False,
) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """Extract calls, generations, and user turns (plus optional replies) from Antigravity SQLite DBs."""
    calls: list[dict] = []
    gens: list[dict] = []
    users: list[dict] = []
    warnings: list[str] = []
    if not agy_dir.is_dir():
        return calls, gens, users, warnings

    bank_p = (bank or _bank_root()).resolve()
    code_p = (code or _code_root()).resolve()
    home_p = Path.home().resolve()
    text_cap = None if full_text else 400
    reply_cap = None if full_text else 1200
    sql = (
        'SELECT idx, step_type, status, step_payload, error_details FROM steps '
        + ('WHERE step_type IN (14, 15) ORDER BY idx' if messages_only else 'ORDER BY idx')
    )

    for db_path in sorted(agy_dir.glob('*.db')):
        if session and session not in db_path.stem:
            continue
        try:
            if since_ts is not None and db_path.stat().st_mtime < since_ts:
                continue
        except OSError:
            continue
        cid = db_path.stem
        conn = None
        try:
            conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if 'steps' not in tables:
                continue
            ts_by_idx: dict[int, float] = {}
            for idx, step_type, _status, payload, err_blob in conn.execute(sql):
                pl = payload or b''
                raw_ts = proto_first(pl, 5, 1, 1)
                ts = float(raw_ts) if isinstance(raw_ts, int) and raw_ts > 0 else None
                if ts is not None:
                    ts_by_idx[idx] = ts
                if not _in_range(ts, since_ts, until_ts):
                    continue
                if step_type == 14:
                    txt = proto_str(proto_first(pl, 19, 2))
                    users.append({
                        'agent': 'agy',
                        'session_id': cid,
                        'id': idx,
                        'ts': ts,
                        'text': txt if text_cap is None else txt[:text_cap],
                        'len': len(txt),
                    })
                    continue
                if step_type == 15:
                    if replies_out is not None:
                        txt = (proto_str(proto_first(pl, 20, 1)) or proto_str(proto_first(pl, 20, 8))).strip()
                        if txt:
                            replies_out.append({
                                'agent': 'agy',
                                'session_id': cid,
                                'id': idx,
                                'ts': ts,
                                'text': txt if reply_cap is None else txt[:reply_cap],
                                'len': len(txt),
                            })
                    continue
                if messages_only or step_type != 132:
                    continue
                tc = proto_first(pl, 5, 4)
                name = proto_str(proto_first(tc, 2)) if isinstance(tc, (bytes, bytearray)) else ''
                args = proto_str(proto_first(tc, 3)) if isinstance(tc, (bytes, bytearray)) else ''
                out = proto_str(proto_first(pl, 140, 2, 1))
                err = ''
                if isinstance(err_blob, (bytes, bytearray)) and err_blob:
                    err = proto_str(proto_first(err_blob, 2)) or proto_str(proto_first(err_blob, 3))
                raw_end = proto_first(pl, 5, 8, 1)
                end_ts = float(raw_end) if isinstance(raw_end, int) and raw_end > 0 else None
                dur = (end_ts - ts) if (end_ts is not None and ts is not None and end_ts >= ts) else None
                exit_match = _AGY_EXIT_RE.search(out[:240])
                exit_code = int(exit_match.group(1)) if exit_match else None
                failed = bool(err) or (
                    exit_code is not None
                    and exit_code != 0
                    and not is_benign_nonzero_exit(name, args, exit_code, out)
                )
                calls.append({
                    'agent': 'agy',
                    'session_id': cid,
                    'id': idx,
                    'ts': ts,
                    'end_ts': end_ts,
                    'dur': dur,
                    'tool': name or 'unknown',
                    'args': args if full_text else args[:1500],
                    'args_len': len(args),
                    'out_len': len(out),
                    'out_head': out[:800],
                    'err': err[:800],
                    'exit_code': exit_code,
                    'is_error': failed,
                    'error_category': classify_error(err, out) if failed else None,
                    'label': label_call(name, args, bank=bank_p, code=code_p, home=home_p),
                })

            if not messages_only and 'gen_metadata' in tables:
                for idx, data in conn.execute('SELECT idx, data FROM gen_metadata ORDER BY idx'):
                    if not isinstance(data, (bytes, bytearray)) or not data:
                        continue
                    step_indices = unpack_varints(proto_first(data, 2))
                    ts = next((ts_by_idx[si] for si in step_indices if si in ts_by_idx), None)
                    if not _in_range(ts, since_ts, until_ts):
                        continue
                    usage = proto_first(data, 1, 4)
                    ctx = proto_first(data, 1, 9, 10, 1)
                    uncached = proto_first(usage, 2) if isinstance(usage, (bytes, bytearray)) else None
                    out_tok = proto_first(usage, 3) if isinstance(usage, (bytes, bytearray)) else None
                    cached = proto_first(usage, 5) if isinstance(usage, (bytes, bytearray)) else None
                    model = proto_str(proto_first(data, 1, 21)) or proto_str(proto_first(data, 1, 19)) or None
                    gens.append({
                        'agent': 'agy',
                        'session_id': cid,
                        'id': idx,
                        'ts': ts,
                        'model': model,
                        'ctx_tokens': ctx if isinstance(ctx, int) else None,
                        'input_tokens': uncached if isinstance(uncached, int) else None,
                        'cached_tokens': cached if isinstance(cached, int) else None,
                        'cache_write_tokens': None,
                        'output_tokens': out_tok if isinstance(out_tok, int) else None,
                        'is_sidechain': False,
                    })
        except (sqlite3.Error, OSError) as exc:
            warnings.append(f'agy:{db_path.name}: {exc}')
        finally:
            if conn is not None:
                conn.close()
    return calls, gens, users, warnings


def _flatten_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get('text') or item.get('content')
                if isinstance(txt, str):
                    parts.append(txt)
        return '\n'.join(parts)
    if isinstance(content, dict):
        txt = content.get('text') or content.get('content')
        return txt if isinstance(txt, str) else json.dumps(content, ensure_ascii=False)
    return ''


def extract_claude(
    claude_dir: Path,
    *,
    since_ts: float | None = None,
    until_ts: float | None = None,
    bank: Path | None = None,
    code: Path | None = None,
    session: str | None = None,
    replies_out: list[dict] | None = None,
    full_text: bool = False,
    messages_only: bool = False,
) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """Extract calls, generations, and user turns (plus optional replies) from Claude Code JSONL transcripts."""
    calls_out: list[dict] = []
    gens_out: list[dict] = []
    users_out: list[dict] = []
    warnings: list[str] = []
    if not claude_dir.is_dir():
        return calls_out, gens_out, users_out, warnings

    bank_p = (bank or _bank_root()).resolve()
    code_p = (code or _code_root()).resolve()
    home_p = Path.home().resolve()
    text_cap = None if full_text else 400
    reply_cap = None if full_text else 1200

    for path in sorted(claude_dir.rglob('*.jsonl')):
        if session and session not in path.stem:
            continue
        try:
            if since_ts is not None and path.stat().st_mtime < since_ts:
                continue
        except OSError:
            continue
        gens_by_key: dict[tuple[str, str], dict] = {}
        replies_by_key: dict[tuple[str, str], dict] = {}
        reply_order: list[tuple[str, str]] = []
        calls_by_id: dict[str, dict] = {}
        call_order: list[str] = []
        file_users: list[dict] = []
        fallback_sid = path.stem
        try:
            with path.open(encoding='utf-8', errors='replace') as stream:
                for line_no, line in enumerate(stream, 1):
                    line = line.strip()
                    if not line:
                        continue
                    if messages_only and '"assistant"' not in line and '"user"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rec_type = obj.get('type')
                    sid = str(obj.get('sessionId') or fallback_sid)
                    ts = _parse_iso_ts(obj.get('timestamp'))
                    msg = obj.get('message')
                    if not isinstance(msg, dict):
                        continue
                    if rec_type == 'assistant':
                        mid = str(msg.get('id') or f'line-{line_no}')
                        usage = msg.get('usage')
                        if not messages_only and isinstance(usage, dict) and ts is not None:
                            in_tok = int(usage.get('input_tokens') or 0)
                            cw = int(usage.get('cache_creation_input_tokens') or 0)
                            cr = int(usage.get('cache_read_input_tokens') or 0)
                            out_tok = int(usage.get('output_tokens') or 0)
                            gens_by_key[(sid, mid)] = {
                                'agent': 'claude',
                                'session_id': sid,
                                'id': mid,
                                'ts': ts,
                                'model': msg.get('model'),
                                'ctx_tokens': in_tok + cw + cr,
                                'input_tokens': in_tok,
                                'cached_tokens': cr,
                                'cache_write_tokens': cw,
                                'output_tokens': out_tok,
                                'is_sidechain': bool(obj.get('isSidechain')),
                            }
                        content = msg.get('content')
                        if isinstance(content, list):
                            reply_parts: list[str] = []
                            for block in content:
                                if not isinstance(block, dict):
                                    continue
                                btype = block.get('type')
                                if btype == 'text' and replies_out is not None:
                                    txt = block.get('text')
                                    if isinstance(txt, str) and txt.strip():
                                        reply_parts.append(txt)
                                    continue
                                if messages_only or btype != 'tool_use':
                                    continue
                                tid = str(block.get('id') or f'{mid}-{len(call_order)}')
                                name = str(block.get('name') or 'unknown')
                                inp = block.get('input')
                                args_str = json.dumps(inp, ensure_ascii=False) if inp is not None else ''
                                if tid not in calls_by_id:
                                    call_order.append(tid)
                                calls_by_id[tid] = {
                                    'agent': 'claude',
                                    'session_id': sid,
                                    'id': tid,
                                    'ts': ts,
                                    'end_ts': None,
                                    'dur': None,
                                    'tool': name,
                                    'args': args_str if full_text else args_str[:1500],
                                    'args_len': len(args_str),
                                    'out_len': 0,
                                    'out_head': '',
                                    'err': '',
                                    'exit_code': None,
                                    'is_error': False,
                                    'error_category': None,
                                    'label': label_call(name, args_str, bank=bank_p, code=code_p, home=home_p),
                                }
                            if reply_parts and replies_out is not None:
                                joined_reply = '\n\n'.join(reply_parts).strip()
                                if joined_reply:
                                    rkey = (sid, mid)
                                    if rkey not in replies_by_key:
                                        reply_order.append(rkey)
                                        replies_by_key[rkey] = {
                                            'agent': 'claude',
                                            'session_id': sid,
                                            'id': mid,
                                            'ts': ts,
                                            'text': joined_reply,
                                            'len': len(joined_reply),
                                        }
                                    else:
                                        prev = replies_by_key[rkey]
                                        if joined_reply not in prev['text']:
                                            merged = f"{prev['text']}\n\n{joined_reply}"
                                            prev['text'] = merged
                                            prev['len'] = len(merged)
                                        if ts is not None:
                                            prev['ts'] = ts
                        elif isinstance(content, str) and content.strip() and replies_out is not None:
                            rkey = (sid, mid)
                            txt_s = content.strip()
                            if rkey not in replies_by_key:
                                reply_order.append(rkey)
                            replies_by_key[rkey] = {
                                'agent': 'claude',
                                'session_id': sid,
                                'id': mid,
                                'ts': ts,
                                'text': txt_s,
                                'len': len(txt_s),
                            }
                    elif rec_type == 'user':
                        content = msg.get('content')
                        is_meta = bool(obj.get('isMeta'))
                        if isinstance(content, list):
                            text_parts: list[str] = []
                            for block in content:
                                if not isinstance(block, dict):
                                    continue
                                btype = block.get('type')
                                if btype == 'tool_result':
                                    if messages_only:
                                        continue
                                    tid = str(block.get('tool_use_id') or '')
                                    rec = calls_by_id.get(tid)
                                    if rec is None:
                                        continue
                                    out_txt = _flatten_content(block.get('content'))
                                    rec['out_len'] = len(out_txt)
                                    rec['out_head'] = out_txt[:800]
                                    rec['end_ts'] = ts
                                    if ts is not None and rec['ts'] is not None and ts >= rec['ts']:
                                        rec['dur'] = ts - rec['ts']
                                    exit_match = _AGY_EXIT_RE.search(out_txt[:240]) or _CODEX_EXIT_RE.search(out_txt[:240])
                                    exit_code = int(exit_match.group(1)) if exit_match else None
                                    rec['exit_code'] = exit_code
                                    raw_err = bool(block.get('is_error'))
                                    if raw_err:
                                        if exit_code == 1 and is_benign_nonzero_exit(rec['tool'], rec['args'], 1, out_txt):
                                            rec['is_error'] = False
                                        elif rec['tool'] in SHELL_TOOLS and not out_txt.strip() and _active_shell_bin(_extract_command(rec['args'])) in _BENIGN_SEARCH_BINS:
                                            rec['is_error'] = False
                                        else:
                                            rec['is_error'] = True
                                            rec['err'] = out_txt[:800]
                                            rec['error_category'] = classify_error(out_txt, out_txt)
                                elif btype == 'text' and not is_meta:
                                    txt = block.get('text')
                                    if isinstance(txt, str) and txt.strip():
                                        text_parts.append(txt)
                            if text_parts and not is_meta and _in_range(ts, since_ts, until_ts):
                                joined = '\n'.join(text_parts)
                                file_users.append({
                                    'agent': 'claude',
                                    'session_id': sid,
                                    'id': obj.get('uuid') or f'line-{line_no}',
                                    'ts': ts,
                                    'text': joined if text_cap is None else joined[:text_cap],
                                    'len': len(joined),
                                })
                        elif isinstance(content, str) and content.strip() and not is_meta:
                            if _in_range(ts, since_ts, until_ts):
                                file_users.append({
                                    'agent': 'claude',
                                    'session_id': sid,
                                    'id': obj.get('uuid') or f'line-{line_no}',
                                    'ts': ts,
                                    'text': content if text_cap is None else content[:text_cap],
                                    'len': len(content),
                                })
        except OSError as exc:
            warnings.append(f'claude:{path.name}: {exc}')
            continue

        for gen in gens_by_key.values():
            if _in_range(gen['ts'], since_ts, until_ts):
                gens_out.append(gen)
        for tid in call_order:
            rec = calls_by_id[tid]
            if _in_range(rec['ts'], since_ts, until_ts):
                calls_out.append(rec)
        if replies_out is not None:
            for rkey in reply_order:
                rrec = replies_by_key[rkey]
                if _in_range(rrec['ts'], since_ts, until_ts):
                    if reply_cap is not None:
                        rrec['text'] = rrec['text'][:reply_cap]
                    replies_out.append(rrec)
        users_out.extend(file_users)
    return calls_out, gens_out, users_out, warnings


def extract_codex(
    codex_dir: Path,
    *,
    since_ts: float | None = None,
    until_ts: float | None = None,
    bank: Path | None = None,
    code: Path | None = None,
    session: str | None = None,
    replies_out: list[dict] | None = None,
    full_text: bool = False,
    messages_only: bool = False,
) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """Extract calls, generations, and user turns (plus optional replies) from Codex rollout JSONL files."""
    calls_out: list[dict] = []
    gens_out: list[dict] = []
    users_out: list[dict] = []
    warnings: list[str] = []
    if not codex_dir.is_dir():
        return calls_out, gens_out, users_out, warnings

    bank_p = (bank or _bank_root()).resolve()
    code_p = (code or _code_root()).resolve()
    home_p = Path.home().resolve()
    text_cap = None if full_text else 400
    reply_cap = None if full_text else 1200

    for path in sorted(codex_dir.rglob('*.jsonl')):
        if session and session not in path.stem:
            continue
        try:
            if since_ts is not None and path.stat().st_mtime < since_ts:
                continue
        except OSError:
            continue
        sid = path.stem
        current_model: str | None = None
        calls_by_id: dict[str, dict] = {}
        call_order: list[str] = []
        file_gens: list[dict] = []
        file_users: list[dict] = []
        file_replies: list[dict] = []
        last_total_sig: tuple | None = None
        try:
            with path.open(encoding='utf-8', errors='replace') as stream:
                for line_no, line in enumerate(stream, 1):
                    line = line.strip()
                    if not line:
                        continue
                    if messages_only and '"message"' not in line and '"session_meta"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rec_type = obj.get('type')
                    payload = obj.get('payload')
                    if not isinstance(payload, dict):
                        continue
                    ts = _parse_iso_ts(obj.get('timestamp'))
                    if rec_type == 'session_meta':
                        sid = str(payload.get('session_id') or payload.get('id') or sid)
                    elif rec_type == 'turn_context':
                        if isinstance(payload.get('model'), str) and payload['model']:
                            current_model = payload['model']
                    elif rec_type == 'response_item':
                        ptype = payload.get('type')
                        if ptype in ('function_call', 'custom_tool_call'):
                            if messages_only:
                                continue
                            cid = str(payload.get('call_id') or payload.get('id') or f'line-{line_no}')
                            name = str(payload.get('name') or 'unknown')
                            raw_args = payload.get('arguments') if ptype == 'function_call' else payload.get('input')
                            args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args or '', ensure_ascii=False)
                            if cid not in calls_by_id:
                                call_order.append(cid)
                            calls_by_id[cid] = {
                                'agent': 'codex',
                                'session_id': sid,
                                'id': cid,
                                'ts': ts,
                                'end_ts': None,
                                'dur': None,
                                'tool': name,
                                'args': args_str if full_text else args_str[:1500],
                                'args_len': len(args_str),
                                'out_len': 0,
                                'out_head': '',
                                'err': '',
                                'exit_code': None,
                                'is_error': False,
                                'error_category': None,
                                'label': label_call(name, args_str, bank=bank_p, code=code_p, home=home_p),
                            }
                        elif ptype in ('function_call_output', 'custom_tool_call_output'):
                            if messages_only:
                                continue
                            cid = str(payload.get('call_id') or '')
                            rec = calls_by_id.get(cid)
                            if rec is None:
                                continue
                            out_txt = _flatten_content(payload.get('output'))
                            rec['out_len'] = len(out_txt)
                            rec['out_head'] = out_txt[:800]
                            rec['end_ts'] = ts
                            if ts is not None and rec['ts'] is not None and ts >= rec['ts']:
                                rec['dur'] = ts - rec['ts']
                            exit_match = _CODEX_EXIT_RE.search(out_txt[:300]) or _AGY_EXIT_RE.search(out_txt[:300])
                            exit_code = int(exit_match.group(1)) if exit_match else None
                            rec['exit_code'] = exit_code
                            if exit_code is not None and exit_code != 0 and not is_benign_nonzero_exit(rec['tool'], rec['args'], exit_code, out_txt):
                                rec['is_error'] = True
                                rec['err'] = out_txt[:800]
                                rec['error_category'] = classify_error(out_txt, out_txt)
                        elif ptype == 'message':
                            role = payload.get('role')
                            if role == 'user':
                                txt = _flatten_content(payload.get('content')).strip()
                                if txt and _in_range(ts, since_ts, until_ts):
                                    file_users.append({
                                        'agent': 'codex',
                                        'session_id': sid,
                                        'id': payload.get('id') or f'line-{line_no}',
                                        'ts': ts,
                                        'text': txt if text_cap is None else txt[:text_cap],
                                        'len': len(txt),
                                    })
                            elif role == 'assistant' and replies_out is not None:
                                txt = _flatten_content(payload.get('content')).strip()
                                if txt and _in_range(ts, since_ts, until_ts):
                                    file_replies.append({
                                        'agent': 'codex',
                                        'session_id': sid,
                                        'id': payload.get('id') or f'line-{line_no}',
                                        'ts': ts,
                                        'text': txt if reply_cap is None else txt[:reply_cap],
                                        'len': len(txt),
                                    })
                    elif not messages_only and rec_type == 'event_msg' and payload.get('type') == 'token_count':
                        info = payload.get('info')
                        if not isinstance(info, dict):
                            continue
                        total = info.get('total_token_usage') or {}
                        last = info.get('last_token_usage') or {}
                        if not isinstance(last, dict) or not last:
                            continue
                        sig = (
                            total.get('total_tokens'),
                            total.get('input_tokens'),
                            total.get('output_tokens'),
                        )
                        if sig == last_total_sig and sig != (None, None, None):
                            continue
                        last_total_sig = sig
                        if _in_range(ts, since_ts, until_ts):
                            in_tok = int(last.get('input_tokens') or 0)
                            cached = int(last.get('cached_input_tokens') or 0)
                            cw = int(last.get('cache_write_input_tokens') or 0)
                            out_tok = int(last.get('output_tokens') or 0)
                            file_gens.append({
                                'agent': 'codex',
                                'session_id': sid,
                                'id': f'line-{line_no}',
                                'ts': ts,
                                'model': current_model,
                                'ctx_tokens': in_tok,
                                'input_tokens': max(0, in_tok - cached),
                                'cached_tokens': cached,
                                'cache_write_tokens': cw,
                                'output_tokens': out_tok,
                                'is_sidechain': False,
                            })
        except OSError as exc:
            warnings.append(f'codex:{path.name}: {exc}')
            continue

        gens_out.extend(file_gens)
        for cid in call_order:
            rec = calls_by_id[cid]
            if _in_range(rec['ts'], since_ts, until_ts):
                calls_out.append(rec)
        users_out.extend(file_users)
        if replies_out is not None:
            replies_out.extend(file_replies)
    return calls_out, gens_out, users_out, warnings


# ------------------------------------------------------------------ aggregation

def estimate_carry_forward(gens: list[dict], calls: list[dict]) -> dict:
    """Detect compaction drops and estimate carry-forward tokens per label and agent."""
    sessions: dict[tuple[str, str], list[tuple[float, int]]] = defaultdict(list)
    for gen in gens:
        ctx = gen.get('ctx_tokens')
        ts = gen.get('ts')
        if isinstance(ctx, int) and ctx > 0 and isinstance(ts, (int, float)):
            sessions[(gen['agent'], gen['session_id'])].append((float(ts), ctx))

    compactions_by_agent: Counter[str] = Counter()
    session_index: dict[tuple[str, str], tuple[list[float], list[int]]] = {}
    for key, points in sessions.items():
        points.sort(key=lambda item: item[0])
        ts_list = [p[0] for p in points]
        comp_indices: list[int] = []
        for idx in range(1, len(points)):
            if points[idx][1] < COMPACTION_DROP_RATIO * points[idx - 1][1]:
                comp_indices.append(idx)
        compactions_by_agent[key[0]] += len(comp_indices)
        session_index[key] = (ts_list, comp_indices)

    carried_by_label: defaultdict[str, float] = defaultdict(float)
    raw_by_label: defaultdict[str, float] = defaultdict(float)
    count_by_label: Counter[str] = Counter()
    carried_by_agent: defaultdict[str, float] = defaultdict(float)

    for call in calls:
        key = (call['agent'], call['session_id'])
        eff_chars = int(call.get('out_len') or 0)
        if call.get('tool') in WRITE_OR_DELEGATE_TOOLS:
            eff_chars += int(call.get('args_len') or 0)
        est_tokens = eff_chars / CHARS_PER_TOKEN
        label = call.get('label') or 'unknown'
        count_by_label[label] += 1
        raw_by_label[label] += est_tokens

        indexed = session_index.get(key)
        if not indexed:
            continue
        ts_list, comp_indices = indexed
        call_ts = call.get('end_ts') if isinstance(call.get('end_ts'), (int, float)) else call.get('ts')
        if not isinstance(call_ts, (int, float)):
            continue
        pos = bisect.bisect_right(ts_list, float(call_ts))
        next_comp = len(ts_list)
        for comp_idx in comp_indices:
            if comp_idx >= pos:
                next_comp = comp_idx
                break
        subsequent = max(0, next_comp - pos)
        carried = est_tokens * subsequent
        carried_by_label[label] += carried
        carried_by_agent[call['agent']] += carried

    return {
        'compactions_by_agent': dict(compactions_by_agent),
        'carried_by_agent': {k: round(v) for k, v in carried_by_agent.items()},
        'labels': [
            {
                'label': label,
                'calls': count_by_label[label],
                'raw_tokens': round(raw_by_label[label]),
                'carried_tokens': round(carried_by_label[label]),
            }
            for label in sorted(
                count_by_label,
                key=lambda item: (-carried_by_label[item], -raw_by_label[item], item),
            )
        ],
    }


def summarize_transcripts(
    calls: list[dict],
    gens: list[dict],
    users: list[dict],
    *,
    agents: tuple[str, ...],
    since_ts: float | None = None,
    until_ts: float | None = None,
    top: int = 15,
    warnings: list[str] | None = None,
    replies: list[dict] | None = None,
) -> dict:
    """Build a structured summary across agents, error categories, and top carried labels."""
    carry = estimate_carry_forward(gens, calls)
    all_replies = replies or []
    per_agent: dict[str, dict] = {}
    for agent in agents:
        a_calls = [c for c in calls if c['agent'] == agent]
        a_gens = [g for g in gens if g['agent'] == agent]
        a_users = [u for u in users if u['agent'] == agent]
        a_replies = [r for r in all_replies if r['agent'] == agent]
        sids = (
            {c['session_id'] for c in a_calls}
            | {g['session_id'] for g in a_gens}
            | {u['session_id'] for u in a_users}
            | {r['session_id'] for r in a_replies}
        )
        per_agent[agent] = {
            'sessions': len(sids),
            'user_turns': len(a_users),
            'assistant_replies': len(a_replies),
            'generations': len(a_gens),
            'tool_calls': len(a_calls),
            'real_errors': sum(1 for c in a_calls if c.get('is_error')),
            'compactions': carry['compactions_by_agent'].get(agent, 0),
            'sum_ctx_tokens': sum(int(g.get('ctx_tokens') or 0) for g in a_gens),
            'sum_cached_tokens': sum(int(g.get('cached_tokens') or 0) for g in a_gens),
            'sum_output_tokens': sum(int(g.get('output_tokens') or 0) for g in a_gens),
            'est_carried_tokens': carry['carried_by_agent'].get(agent, 0),
        }

    err_counts: Counter[str] = Counter(
        c['error_category'] for c in calls if c.get('is_error') and c.get('error_category')
    )
    top_errors = [{'category': cat, 'count': cnt} for cat, cnt in err_counts.most_common(top)]

    return {
        'schema': SCHEMA,
        'window': {
            'since': datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat() if since_ts is not None else None,
            'until': datetime.fromtimestamp(until_ts, tz=timezone.utc).isoformat() if until_ts is not None else None,
        },
        'agents': per_agent,
        'totals': {
            'sessions': sum(v['sessions'] for v in per_agent.values()),
            'user_turns': len(users),
            'assistant_replies': len(all_replies),
            'generations': len(gens),
            'tool_calls': len(calls),
            'real_errors': sum(1 for c in calls if c.get('is_error')),
            'compactions': sum(v['compactions'] for v in per_agent.values()),
            'sum_ctx_tokens': sum(v['sum_ctx_tokens'] for v in per_agent.values()),
            'sum_cached_tokens': sum(v['sum_cached_tokens'] for v in per_agent.values()),
            'sum_output_tokens': sum(v['sum_output_tokens'] for v in per_agent.values()),
            'est_carried_tokens': sum(v['est_carried_tokens'] for v in per_agent.values()),
        },
        'top_labels': carry['labels'][:top],
        'top_errors': top_errors,
        'warnings': list(warnings or ()),
    }


def dump_jsonl(
    dump_dir: Path,
    calls: list[dict],
    gens: list[dict],
    users: list[dict],
    summary: dict,
    *,
    replies: list[dict] | None = None,
) -> None:
    """Write normalized calls/gens/users/replies JSONL and summary.json to dump_dir."""
    dump_dir.mkdir(parents=True, exist_ok=True)
    bundles: list[tuple[str, list[dict]]] = [
        ('calls.jsonl', calls),
        ('gens.jsonl', gens),
        ('users.jsonl', users),
    ]
    if replies is not None:
        bundles.append(('replies.jsonl', replies))
    for name, rows in bundles:
        with (dump_dir / name).open('w', encoding='utf-8') as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')
    (dump_dir / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def _event_sort_key(ev: dict) -> tuple[float, int, str]:
    raw_id = ev.get('id')
    num_id = raw_id if isinstance(raw_id, int) else 0
    return (float(ev.get('ts') or 0.0), num_id, str(raw_id or ''))


def _parse_roles_arg(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ('assistant', 'user')
    chosen: list[str] = []
    for part in raw.split(','):
        role = part.strip().lower()
        if not role:
            continue
        if role not in SEARCH_ROLES:
            raise ValueError(f"invalid --role '{role}' (choose from: {', '.join(SEARCH_ROLES)})")
        if role == 'all':
            for r in ('assistant', 'user', 'call'):
                if r not in chosen:
                    chosen.append(r)
        elif role not in chosen:
            chosen.append(role)
    if not chosen:
        raise ValueError('--role must specify at least one of: assistant, user, call, all')
    return tuple(chosen)


def _match_excerpt(text: str, pattern: re.Pattern[str], *, radius: int = 180, full: bool = False) -> str:
    if full or len(text) <= radius * 2 + 40:
        return text if full else ' '.join(text.split())
    m = pattern.search(text)
    if not m:
        return ' '.join(text[: radius * 2].split())
    start = max(0, m.start() - radius)
    end = min(len(text), m.end() + radius)
    snippet = ' '.join(text[start:end].split())
    prefix = '...' if start > 0 else ''
    suffix = '...' if end < len(text) else ''
    return f'{prefix}{snippet}{suffix}'


def search_transcripts(
    pattern: re.Pattern[str],
    *,
    users: list[dict],
    replies: list[dict],
    calls: list[dict],
    roles: tuple[str, ...],
    agents: tuple[str, ...],
    limit: int,
    full: bool = False,
) -> tuple[dict[str, dict], list[dict]]:
    """Search conversation turns/calls by regex, attaching nearest user/assistant context."""
    turns_by_session: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for u in users:
        txt = u.get('text') or ''
        if is_synthetic_user_turn(txt):
            continue
        turns_by_session[(u['agent'], u['session_id'])].append({**u, 'role': 'user'})
    for r in replies:
        turns_by_session[(r['agent'], r['session_id'])].append({**r, 'role': 'assistant'})
    for items in turns_by_session.values():
        items.sort(key=_event_sort_key)

    hits: list[dict] = []
    want_user = 'user' in roles
    want_assistant = 'assistant' in roles
    want_call = 'call' in roles

    if want_user or want_assistant:
        for (_agent, _sid), seq in turns_by_session.items():
            last_user_txt: str | None = None
            for idx, item in enumerate(seq):
                role = item['role']
                txt = item.get('text') or ''
                if role == 'user':
                    if want_user and pattern.search(txt):
                        next_reply = None
                        for nxt in seq[idx + 1:]:
                            if nxt['role'] == 'assistant':
                                next_reply = nxt.get('text') or ''
                                break
                            if nxt['role'] == 'user':
                                break
                        hits.append({
                            'ts_epoch': item.get('ts') or 0.0,
                            'ts': datetime.fromtimestamp(item['ts'], tz=timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S') if item.get('ts') else '-',
                            'agent': item['agent'],
                            'session_id': item['session_id'],
                            'id': item['id'],
                            'role': 'user',
                            'excerpt': _match_excerpt(txt, pattern, full=full),
                            'reply_preview': (next_reply if full else ' '.join(next_reply.split())[:260]) if next_reply else None,
                        })
                    last_user_txt = txt
                elif role == 'assistant' and want_assistant and pattern.search(txt):
                    hits.append({
                        'ts_epoch': item.get('ts') or 0.0,
                        'ts': datetime.fromtimestamp(item['ts'], tz=timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S') if item.get('ts') else '-',
                        'agent': item['agent'],
                        'session_id': item['session_id'],
                        'id': item['id'],
                        'role': 'assistant',
                        'prompt_preview': (last_user_txt if full else ' '.join(last_user_txt.split())[:220]) if last_user_txt else None,
                        'excerpt': _match_excerpt(txt, pattern, full=full),
                    })

    if want_call:
        for c in calls:
            hay = '\n'.join(filter(None, (c.get('args') or '', c.get('out_head') or '', c.get('err') or '')))
            if not pattern.search(hay):
                continue
            hits.append({
                'ts_epoch': c.get('ts') or 0.0,
                'ts': datetime.fromtimestamp(c['ts'], tz=timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S') if c.get('ts') else '-',
                'agent': c['agent'],
                'session_id': c['session_id'],
                'id': c['id'],
                'role': 'call',
                'tool': c.get('tool'),
                'excerpt': _match_excerpt(hay, pattern, full=full),
            })

    stats: dict[str, dict] = {}
    for agent in agents:
        sids_total = (
            {k[1] for k in turns_by_session if k[0] == agent}
            | {c['session_id'] for c in calls if c['agent'] == agent}
        )
        a_hits = [h for h in hits if h['agent'] == agent]
        stats[agent] = {
            'hits': len(a_hits),
            'sessions_hit': len({h['session_id'] for h in a_hits}),
            'sessions_total': len(sids_total),
        }

    hits.sort(key=lambda h: (h['ts_epoch'], str(h['id'])))
    trimmed = hits[-limit:] if limit > 0 else hits
    for row in trimmed:
        row.pop('ts_epoch', None)
    return stats, trimmed


def build_timeline(events: list[dict], *, limit: int, full: bool = False) -> list[dict]:
    """Flatten user turns, assistant replies, and tool calls into the newest `limit` timeline rows."""
    rows = []
    cap = None if full else 240
    reply_cap = None if full else 360
    for ev in sorted(events, key=_event_sort_key):
        row = {
            'ts': datetime.fromtimestamp(ev['ts'], tz=timezone.utc).astimezone().strftime('%m-%d %H:%M:%S') if ev.get('ts') else '-',
            'agent': ev['agent'],
            'session': ev['session_id'],
            'id': ev.get('id'),
        }
        if 'tool' in ev:
            args = ev.get('args') or ''
            brief = _extract_path(args) or _extract_command(args) or args
            txt = brief if full else ' '.join(brief.split())[:cap]
            out_raw = ev.get('err') or ev.get('out_head') or ''
            row.update(
                kind='call',
                tool=ev['tool'],
                error=ev.get('error_category') if ev.get('is_error') else None,
                text=txt,
                out=out_raw if full else ' '.join(out_raw.split())[-160:],
            )
        elif ev.get('kind') == 'assistant':
            raw = ev.get('text') or ''
            row.update(
                kind='assistant',
                text=raw if full else ' '.join(raw.split())[:reply_cap],
            )
        else:
            raw = ev.get('text') or ''
            if is_synthetic_user_turn(raw):
                continue
            row.update(
                kind='user',
                text=raw if full else ' '.join(raw.split())[:cap],
            )
        rows.append(row)
    return rows[-limit:] if limit > 0 else rows


def render_summary(summary: dict) -> str:
    """Render a compact human-readable transcript audit or search report."""
    lines = ['# Cross-Agent Transcript Summary']
    win = summary.get('window') or {}
    if win.get('since') or win.get('until'):
        lines.append(f"Window: {win.get('since') or '-'} .. {win.get('until') or 'now'}")
    lines.extend(['', '## By Agent'])
    for agent, stats in (summary.get('agents') or {}).items():
        lines.append(
            f"- **{agent}**: {stats['sessions']} sessions · {stats['user_turns']} user turns · "
            f"{stats.get('assistant_replies', 0)} replies · "
            f"{stats['generations']} gens · {stats['tool_calls']} calls · {stats['real_errors']} errors · "
            f"{stats['compactions']} compactions · ctx={stats['sum_ctx_tokens']:,} · "
            f"cached={stats['sum_cached_tokens']:,} · out={stats['sum_output_tokens']:,} · "
            f"est_carried={stats['est_carried_tokens']:,}"
        )
    totals = summary.get('totals') or {}
    lines.append(
        f"- **total**: {totals.get('sessions', 0)} sessions · {totals.get('user_turns', 0)} user turns · "
        f"{totals.get('assistant_replies', 0)} replies · "
        f"{totals.get('generations', 0)} gens · {totals.get('tool_calls', 0)} calls · "
        f"{totals.get('real_errors', 0)} errors · {totals.get('compactions', 0)} compactions · "
        f"ctx={totals.get('sum_ctx_tokens', 0):,} · est_carried={totals.get('est_carried_tokens', 0):,}"
    )
    if summary.get('top_labels'):
        lines.extend(['', '## Top Tool Labels by Estimated Carry-Forward Tokens'])
        for item in summary['top_labels']:
            lines.append(
                f"- `{item['label']}`: {item['calls']} calls · raw={item['raw_tokens']:,} · carried={item['carried_tokens']:,}"
            )
    if summary.get('top_errors'):
        lines.extend(['', '## Top Real Error Categories'])
        for item in summary['top_errors']:
            lines.append(f"- `{item['category']}`: {item['count']}")
    if summary.get('warnings'):
        lines.extend(['', '## Warnings'])
        for warn in summary['warnings'][:10]:
            lines.append(f'- {warn}')
    if summary.get('grep'):
        lines.extend(['', f"## Grep `{summary['grep']['pattern']}` over tool-call args"])
        for agent, st in summary['grep']['agents'].items():
            lines.append(f"- **{agent}**: {st['calls']} calls · {st['sessions_hit']}/{st['sessions_total']} sessions")
    if summary.get('search'):
        srch = summary['search']
        roles_str = ','.join(srch['roles'])
        lines.extend(['', f"## Search `{srch['pattern']}` (roles: {roles_str}) — {srch['total_hits']} hits, showing {len(srch['matches'])}"])
        for agent, st in srch['agents'].items():
            lines.append(f"- **{agent}**: {st['hits']} hits · {st['sessions_hit']}/{st['sessions_total']} sessions")
        if srch['matches']:
            lines.append('')
            for m in srch['matches']:
                role_tag = m['role'].upper()
                tool_sfx = f"[{m['tool']}]" if m.get('tool') else ''
                lines.append(f"### [{m['ts']}] {m['agent']} `{m['session_id']}` (step `{m['id']}`) · {role_tag}{tool_sfx}")
                if m.get('prompt_preview'):
                    lines.append(f"  User: {m['prompt_preview']}")
                lines.append(f"  Match: {m['excerpt']}")
                if m.get('reply_preview'):
                    lines.append(f"  Assistant: {m['reply_preview']}")
    if 'timeline' in summary:
        lines.extend(['', f"## Timeline (last {len(summary['timeline'])})"])
        for row in summary['timeline']:
            sid = re.search(r'[0-9a-f]{8}-[0-9a-f]{4}-', row['session'])
            head = f"{row['ts']} {row['agent']} {sid.group()[:8] if sid else row['session'][:12]}"
            if row['kind'] == 'user':
                lines.append(f"{head} USER {row['text']}")
            elif row['kind'] == 'assistant':
                lines.append(f"{head} ASSISTANT {row['text']}")
            else:
                err = f" ERR[{row['error']}]" if row['error'] else ''
                lines.append(f"{head} {row['tool']}{err} {row['text']}")
                if row['error'] and row['out']:
                    lines.append(f"    -> {row['out']}")
    return '\n'.join(lines) + '\n'


def main(argv=None, root: Path | None = None) -> int:
    parser = HelpfulArgumentParser(
        prog='myself.py tools transcripts',
        description='Read-only cross-agent transcript extractor & conversation search (Antigravity SQLite, Claude JSONL, Codex JSONL)',
    )
    parser.add_argument(
        '--agent',
        choices=('all',) + AGENTS,
        default='all',
        help='Agent transcript source to inspect (default: all)',
    )
    parser.add_argument(
        '--since',
        default=None,
        help='Lower time bound (ISO-8601, relative like 7d/24h, Unix epoch, or "all" to disable default search window)',
    )
    parser.add_argument('--until', default=None, help='Upper time bound (ISO-8601, relative, or Unix epoch)')
    parser.add_argument(
        '--agy-dir',
        default=str(Path.home() / '.gemini/antigravity-cli/conversations'),
        help='Directory containing Antigravity *.db conversation files',
    )
    parser.add_argument(
        '--claude-dir',
        default=str(Path.home() / '.claude/projects'),
        help='Directory containing Claude Code *.jsonl transcripts',
    )
    parser.add_argument(
        '--codex-dir',
        default=str(Path.home() / '.codex/sessions'),
        help='Directory containing Codex rollout *.jsonl transcripts',
    )
    parser.add_argument('--dump-dir', default=None, help='Optional directory to write calls/gens/users/replies JSONL and summary.json')
    parser.add_argument('--top', type=int, default=15, help='Number of top labels and error categories to show (default: 15)')
    parser.add_argument('--json', action='store_true', help='Output JSON summary')
    parser.add_argument(
        '--session',
        default=None,
        help='Only read sessions whose file stem contains this id/prefix; prints a user+assistant+tool timeline',
    )
    parser.add_argument(
        '--grep',
        default=None,
        help='Case-insensitive regex over tool-call args; keeps matching calls and prints per-agent hit counts',
    )
    parser.add_argument(
        '--search',
        '-q',
        default=None,
        help=(
            'Case-insensitive regex over conversation content (assistant replies + user prompts by default; '
            f'defaults to --since {DEFAULT_SEARCH_SINCE} unless --since or --session is given; pass --since all for full history)'
        ),
    )
    parser.add_argument(
        '--role',
        default=None,
        help='Comma-separated roles for --search or --session timeline: assistant,user,call,all (default: assistant,user for --search)',
    )
    parser.add_argument(
        '--full',
        action='store_true',
        help='Do not truncate matched reply/user text in --search or --session output',
    )
    parser.add_argument('--limit', type=int, default=None, help='Max matches/timeline events to print, newest kept (default: 20 for --search, 60 otherwise)')

    try:
        args = parser.parse_args(argv)
        if args.top < 1:
            raise ValueError('--top must be >= 1')
        try:
            grep_re = re.compile(args.grep, re.I) if args.grep else None
        except re.error as exc:
            raise ValueError(f'invalid --grep regex: {exc}') from exc
        try:
            search_re = re.compile(args.search, re.I) if args.search else None
        except re.error as exc:
            raise ValueError(f'invalid --search regex: {exc}') from exc

        roles = _parse_roles_arg(args.role)
        raw_since = args.since
        if raw_since is not None and raw_since.strip().lower() == 'all':
            since_ts = None
        elif raw_since is None and search_re is not None and not args.session and not args.dump_dir:
            since_ts = parse_timestamp_arg(DEFAULT_SEARCH_SINCE)
        else:
            since_ts = parse_timestamp_arg(raw_since)
        until_ts = parse_timestamp_arg(args.until)
        limit = args.limit if args.limit is not None else (20 if search_re is not None else 60)
        selected = AGENTS if args.agent == 'all' else (args.agent,)

        need_FullText = bool(args.full or search_re is not None)
        messages_only = bool(
            search_re is not None
            and 'call' not in roles
            and grep_re is None
            and not args.dump_dir
            and not args.session
        )

        bank = Path(root or _bank_root()).resolve()
        code = _code_root().resolve()

        all_calls: list[dict] = []
        all_gens: list[dict] = []
        all_users: list[dict] = []
        all_replies: list[dict] = []
        warnings: list[str] = []

        if 'agy' in selected:
            c, g, u, w = extract_agy(
                Path(args.agy_dir).expanduser(),
                since_ts=since_ts,
                until_ts=until_ts,
                bank=bank,
                code=code,
                session=args.session,
                replies_out=all_replies,
                full_text=need_FullText,
                messages_only=messages_only,
            )
            all_calls.extend(c)
            all_gens.extend(g)
            all_users.extend(u)
            warnings.extend(w)
        if 'claude' in selected:
            c, g, u, w = extract_claude(
                Path(args.claude_dir).expanduser(),
                since_ts=since_ts,
                until_ts=until_ts,
                bank=bank,
                code=code,
                session=args.session,
                replies_out=all_replies,
                full_text=need_FullText,
                messages_only=messages_only,
            )
            all_calls.extend(c)
            all_gens.extend(g)
            all_users.extend(u)
            warnings.extend(w)
        if 'codex' in selected:
            c, g, u, w = extract_codex(
                Path(args.codex_dir).expanduser(),
                since_ts=since_ts,
                until_ts=until_ts,
                bank=bank,
                code=code,
                session=args.session,
                replies_out=all_replies,
                full_text=need_FullText,
                messages_only=messages_only,
            )
            all_calls.extend(c)
            all_gens.extend(g)
            all_users.extend(u)
            warnings.extend(w)

        grep_stats = None
        if grep_re is not None:
            grep_stats = {}
            for agent in selected:
                sids = {r['session_id'] for r in all_calls + all_users + all_replies if r['agent'] == agent}
                hits = [c for c in all_calls if c['agent'] == agent and grep_re.search(c.get('args') or '')]
                grep_stats[agent] = {
                    'calls': len(hits),
                    'sessions_hit': len({c['session_id'] for c in hits}),
                    'sessions_total': len(sids),
                }
            all_calls = [c for c in all_calls if grep_re.search(c.get('args') or '')]

        summary = summarize_transcripts(
            all_calls,
            all_gens,
            all_users,
            agents=selected,
            since_ts=since_ts,
            until_ts=until_ts,
            top=args.top,
            warnings=warnings,
            replies=all_replies,
        )
        if grep_stats is not None:
            summary['grep'] = {'pattern': args.grep, 'agents': grep_stats}
        if search_re is not None:
            s_stats, matches = search_transcripts(
                search_re,
                users=all_users,
                replies=all_replies,
                calls=all_calls,
                roles=roles,
                agents=selected,
                limit=limit,
                full=args.full,
            )
            summary['search'] = {
                'pattern': args.search,
                'roles': list(roles),
                'total_hits': sum(v['hits'] for v in s_stats.values()),
                'agents': s_stats,
                'matches': matches,
            }
        if args.session or grep_re is not None:
            if grep_re is not None:
                events = all_calls
            else:
                tl_roles = _parse_roles_arg(args.role) if args.role else ('assistant', 'user', 'call')
                events = []
                if 'user' in tl_roles:
                    events.extend(all_users)
                if 'assistant' in tl_roles:
                    events.extend({**r, 'kind': 'assistant'} for r in all_replies)
                if 'call' in tl_roles:
                    events.extend(all_calls)
            summary['timeline'] = build_timeline(events, limit=limit, full=args.full)
        if args.dump_dir:
            dump_jsonl(
                Path(args.dump_dir).expanduser(),
                all_calls,
                all_gens,
                all_users,
                summary,
                replies=all_replies,
            )
            summary['dump_dir'] = str(Path(args.dump_dir).expanduser().resolve())

        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(render_summary(summary), end='')
        return 0
    except (ValueError, OSError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1
