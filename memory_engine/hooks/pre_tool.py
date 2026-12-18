"""Deterministic PreToolUse security gate for all agents (agy, claude, codex).

Principles:
- Fail-closed on parse/evaluator errors or malformed tool input.
- Quote-aware shell scanner so strings inside arguments (e.g. `git commit -m "git push"`,
  `rg "git push"`, or heredoc `remember --stdin <<'EOF'`) do not trigger false positives,
  while chained commands (`&&`, `||`, `;`, `|`, subshell `$(...)`, backticks, `bash -c`,
  `eval`, `python3 -c`, `node -e`) are still detected.
- Zero external dependencies and no personal identifiers so the module is safe to export (`export-dist`).
"""
from __future__ import annotations

import ast
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
import os
import re
import shlex
import warnings

SHELL_TOOLS = frozenset({'Bash', 'run_command', 'run_shell_command', 'shell_command', 'exec_command', 'local_shell'})

BROWSER_MUTATION_TOOLS = frozenset({
    'browser_click_element',
    'click_browser_pixel',
    'browser_input',
    'browser_select_option',
    'browser_press_key',
    'browser_drag_pixel_to_pixel',
    'browser_mouse_down',
    'browser_mouse_up',
    'execute_browser_javascript',
    'browser_subagent',
})

BROWSER_READONLY_TOOLS = frozenset({
    'open_browser_url',
    'read_browser_page',
    'list_browser_pages',
    'browser_get_dom',
    'browser_list_network_requests',
    'browser_get_network_request',
    'browser_scroll',
    'browser_scroll_down',
    'browser_scroll_up',
})

MCP_BROWSER_READONLY_SUFFIXES = (
    'snapshot',
    'screenshot',
    'navigate',
    'navigate_back',
    'open',
    'tabs',
    'tab_list',
    'tab_select',
    'console_messages',
    'network_requests',
    'close',
    'wait_for',
    'resize',
)

MCP_BROWSER_MUTATION_SUFFIXES = (
    'click',
    'type',
    'fill',
    'fill_form',
    'press_key',
    'select_option',
    'hover',
    'drag',
    'evaluate',
    'run_code',
    'file_upload',
    'handle_dialog',
)

SHELL_WRAPPERS = frozenset({'bash', 'sh', 'zsh', 'dash', 'ksh', 'mksh', 'ash'})
PYTHON_BINS = frozenset({'python', 'python3', 'python2', 'pypy', 'pypy3'})
NODE_BINS = frozenset({'node', 'nodejs', 'bun', 'deno'})
REMOTE_TOOLS = frozenset({'ssh', 'scp', 'sftp', 'mosh', 'sshfs', 'ansible', 'ansible-playbook'})
ESCALATION_TOOLS = frozenset({'sudo', 'doas', 'pkexec', 'su'})
CURL_DATA_FLAGS = frozenset({
    '-d', '--data', '--data-raw', '--data-binary', '--data-urlencode', '--data-ascii',
    '--json', '-F', '--form', '--form-string', '-T', '--upload-file',
})
WGET_MUTATION_FLAGS = frozenset({'--post-data', '--post-file', '--body-data', '--body-file'})
CURL_READONLY_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})

GH_MUTATING_SUBCOMMANDS = {
    'issue': frozenset({'create', 'close', 'reopen', 'comment', 'edit', 'delete', 'transfer', 'pin', 'unpin', 'lock', 'unlock', 'develop'}),
    'pr': frozenset({'create', 'merge', 'close', 'reopen', 'comment', 'review', 'edit', 'ready', 'lock', 'unlock', 'revert'}),
    'pr-review': frozenset({'reply', 'resolve', 'unresolve', 'submit', 'create', 'edit', 'delete'}),
    'release': frozenset({'create', 'delete', 'edit', 'upload', 'delete-asset'}),
    'repo': frozenset({'create', 'delete', 'archive', 'unarchive', 'rename', 'fork', 'edit', 'sync'}),
    'gist': frozenset({'create', 'edit', 'delete', 'rename'}),
    'workflow': frozenset({'run', 'enable', 'disable'}),
    'run': frozenset({'cancel', 'rerun', 'delete'}),
    'label': frozenset({'create', 'edit', 'delete', 'clone'}),
    'secret': frozenset({'set', 'delete', 'remove'}),
    'variable': frozenset({'set', 'delete'}),
    'ssh-key': frozenset({'add', 'delete'}),
    'gpg-key': frozenset({'add', 'delete'}),
}

AGENT_BROWSER_READONLY = frozenset({
    'open', 'read', 'snapshot', 'get', 'close', 'quit', 'status', 'is', 'wait',
    'screenshot', 'pdf', 'back', 'forward', 'reload', 'tab', 'tabs', 'list',
    'skills', 'help', 'connect', 'scroll', 'scrollintoview', 'console', 'errors',
})

AGENT_BROWSER_FLAGS_WITH_VALUE = frozenset({
    '-p', '--session', '--session-name', '--cdp', '--port', '--proxy', '--proxy-bypass',
    '--executable-path', '--user-agent', '--headers', '--args', '--profile', '--state',
    '--provider', '--timeout', '--config', '-c',
})

GIT_FLAGS_WITH_VALUE = frozenset({
    '-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix',
    '--exec-path', '--config-env',
})

GH_FLAGS_WITH_VALUE = frozenset({'-R', '--repo', '--hostname'})

ENV_ASSIGN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
DYNAMIC_CMD_RE = re.compile(r'^\$[{A-Za-z_@*?#!0-9]')
SHELL_PREFIX_KEYWORDS = frozenset({'if', 'then', 'elif', 'else', 'do', 'while', 'until', '!'})
PYTHON_OPTS_WITH_ARG = frozenset({'-W', '-X', '--check-hash-based-pycs'})
NODE_OPTS_WITH_ARG = frozenset({
    '-r', '--require', '--import', '-C', '--conditions',
    '--loader', '--experimental-loader', '--env-file', '--env-file-if-exists',
})
PY_INLINE_RISK_RE = re.compile(
    r'\b(?:socket|smtplib|ftplib|paramiko'
    r'|subprocess|os\.(?:system|popen|exec\w*|spawn\w*)|pty\.spawn|shutil\.rmtree'
    r'|__import__|importlib)\b'
    r'|\b(?:exec|eval)\s*\('
)
_PY_NON_SUBPROC_RISK_RE = re.compile(
    r'\b(?:socket|smtplib|ftplib|paramiko|ctypes'
    r'|os\.(?:system|popen|exec\w*|spawn\w*)|pty\.spawn|shutil\.rmtree'
    r'|__import__|importlib)\b'
    r'|\b(?:exec|eval|compile)\s*\('
)
_PY_SUBPROC_METHODS = frozenset({'run', 'check_output', 'check_call', 'call', 'Popen'})
_PY_SUBPROC_SAFE_KWARGS = frozenset({
    'text', 'universal_newlines', 'encoding', 'errors', 'capture_output',
    'check', 'timeout', 'cwd', 'stdout', 'stderr', 'stdin', 'input', 'shell',
})
_PY_FORBIDDEN_IMPORTS = frozenset({
    'socket', 'smtplib', 'ftplib', 'paramiko', 'pty', 'importlib', 'ctypes',
})
_VAR_REF_RE = re.compile(r'\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))')
_ASSIGN_PREFIX_CMDS = frozenset({'export', 'local', 'declare', 'typeset', 'readonly'})
PY_INLINE_HTTP_LIB_RE = re.compile(
    r'\b(?:urllib\.request|requests|httpx|aiohttp|http\.client)\b'
    r'|\bfrom\s+urllib\s+import\s+[^;\n]*\brequest\b'
)
PY_HTTP_MUTATE_RE = re.compile(
    r'\b(?:http\.client|aiohttp|urlretrieve)\b'
    r'|\.(?:post|put|patch|delete|request|send)\s*\('
    r'|[(,]\s*(?:data|json|files|body|content)\s*=(?!=)'
    r'|\bmethod\s*=\s*(?![\'"]?(?:GET|HEAD|OPTIONS)[\'"]?\b)'
)
_PY_URLOPEN_POS_DATA_RE = re.compile(
    r'\b(?:urlopen|Request)\s*\([^,)]+,\s*(?!(?:timeout|headers|context|cafile|capath|cadefault|origin_req_host|unverifiable|method)\s*=)[^\s)]'
)
NODE_INLINE_RISK_RE = re.compile(
    r'\b(?:child_process|execSync|execFile|execFileSync|spawnSync|axios|undici'
    r'|WebSocket|https?\.(?:request|get)|net\.connect|tls\.connect|dgram|fs\.rmSync|rmSync)\b'
    r'|\b(?:fetch|eval)\s*\(|\bnew\s+Function\b'
)
GENERIC_INLINE_RISK_RE = re.compile(
    r'\b(?:system|exec|qx|Socket|Net::HTTP|LWP::UserAgent|open-uri|HTTP\.|curl|wget)\b'
)
PLAYWRIGHT_MUTATE_RE = re.compile(
    r'\.(?:click|dblclick|fill|type|press|selectOption|check|uncheck|setInputFiles'
    r'|dispatchEvent|evaluate|submit|requestSubmit)\s*\('
    r'|\b(?:keyboard|mouse)\.(?:press|type|insertText|down|up|click|dblclick)\b'
    r'|\bfetch\s*\(|\bXMLHttpRequest\b'
)
SENSITIVE_REDIR_RE = re.compile(r'^(?:/etc/|/usr/|/boot/|/sys/|/dev/(?!null$|stderr$|stdout$|tty$)|~/\.ssh/|\.ssh/)')

# Relative to bank / code root; absolute paths are resolved at runtime to keep the module free of personal identifiers.
PROTECTED_RULE_FILES = ('AGENTS.md', 'views/boot.md', 'memory/PROTOCOL.md', 'docs/protocol/PROTOCOL.md')
PROTECTED_CODE_FILES = ('docs/protocol/PROTOCOL.md',)
EDIT_FILE_TOOLS = frozenset({'Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'edit_file', 'write_file', 'replace', 'apply_patch'})
PATCH_FILE_RE = re.compile(r'^\*\*\* (?:Update|Add|Delete) File: (.+)$', re.M)
INLINE_WRITE_RE = re.compile(r'write_text|write_bytes|\.write\(|open\([^)]*[\'"][wax]\+?[bt]?[\'"]|os\.replace|shutil\.(?:copy|move)|writeFile')
DEST_LAST_PROGS = frozenset({'cp', 'mv', 'install', 'ln'})
ANY_ARG_WRITE_PROGS = frozenset({'tee', 'rm', 'truncate'})
GCLOUD_PAID_VERBS = frozenset({'create', 'start', 'resume', 'submit', 'deploy', 'deploy-model', 'execute'})
GCLOUD_FREE_GROUPS = frozenset({'config', 'auth', 'components', 'info', 'help', 'topic', 'init'})
_PROTECTED: ContextVar[tuple[frozenset, str]] = ContextVar('protected_rule_files', default=(frozenset(), ''))


@dataclass(frozen=True)
class PreToolDecision:
    ask: bool
    reason: str = ''
    category: str = 'allow'


@dataclass
class ShellSegment:
    tokens: list[str]
    heredocs: list[tuple[str, bool]]  # (body, quoted_delimiter)
    redirect_targets: list[str]
    from_pipe: bool = False
    to_pipe: bool = False
    has_stdin_redir: bool = False
    has_stdin_heredoc: bool = False
    output_redirects: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- shell scanner

def _read_quoted_single(text: str, i: int) -> tuple[str, int, bool]:
    # text[i] == "'"
    end = text.find("'", i + 1)
    if end == -1:
        return '', len(text), True
    return text[i + 1:end], end + 1, False


def _read_ansi_c_single(text: str, i: int) -> tuple[str, int, bool]:
    # text[i:i+2] == "$'"
    j = i + 2
    n = len(text)
    out = []
    while j < n:
        ch = text[j]
        if ch == "'":
            return ''.join(out), j + 1, False
        if ch == '\\' and j + 1 < n:
            out.append(text[j + 1])
            j += 2
            continue
        out.append(ch)
        j += 1
    return '', n, True


def _read_backtick(text: str, i: int) -> tuple[str, int, bool]:
    # text[i] == '`'
    j = i + 1
    n = len(text)
    out = []
    while j < n:
        ch = text[j]
        if ch == '`':
            return ''.join(out), j + 1, False
        if ch == '\\' and j + 1 < n:
            nxt = text[j + 1]
            if nxt in ('`', '\\', '$', '\n'):
                if nxt != '\n':
                    out.append(nxt)
                j += 2
                continue
        out.append(ch)
        j += 1
    return '', n, True


def _read_cmd_subst(text: str, i: int) -> tuple[str, int, bool]:
    # text[i:i+2] == '$('; supports nested parens, quotes, comments, and arithmetic $((...)).
    n = len(text)
    if text.startswith('$((', i):
        j = i + 3
        depth = 2
        while j < n:
            ch = text[j]
            if ch == "'":
                _, j, err = _read_quoted_single(text, j)
                if err:
                    return '', n, True
            elif ch == '"':
                _, _, j, err = _read_double_quoted(text, j)
                if err:
                    return '', n, True
            elif text.startswith('$(', j):
                _, j, err = _read_cmd_subst(text, j)
                if err:
                    return '', n, True
            elif ch == '`':
                _, j, err = _read_backtick(text, j)
                if err:
                    return '', n, True
            elif ch == '(':
                depth += 1
                j += 1
            elif ch == ')':
                depth -= 1
                j += 1
                if depth == 0:
                    return text[i + 3:j - 2], j, False
            else:
                j += 1
        return '', n, True

    j = i + 2
    depth = 1
    while j < n:
        ch = text[j]
        if ch == '\\' and j + 1 < n:
            j += 2
            continue
        if ch == "'":
            _, j, err = _read_quoted_single(text, j)
            if err:
                return '', n, True
        elif ch == '"':
            _, _, j, err = _read_double_quoted(text, j)
            if err:
                return '', n, True
        elif text.startswith("$'", j):
            _, j, err = _read_ansi_c_single(text, j)
            if err:
                return '', n, True
        elif text.startswith('$(', j):
            _, j, err = _read_cmd_subst(text, j)
            if err:
                return '', n, True
        elif ch == '`':
            _, j, err = _read_backtick(text, j)
            if err:
                return '', n, True
        elif ch == '#':
            prev = text[j - 1]
            if prev in (' ', '\t', '\n', ';', '&', '|', '('):
                nl = text.find('\n', j)
                j = n if nl == -1 else nl + 1
                continue
            j += 1
        elif ch == '(':
            depth += 1
            j += 1
        elif ch == ')':
            depth -= 1
            j += 1
            if depth == 0:
                return text[i + 2:j - 1], j, False
        else:
            j += 1
    return '', n, True


def _read_double_quoted(text: str, i: int) -> tuple[str, list[str], int, bool]:
    # text[i] == '"'
    j = i + 1
    n = len(text)
    out = []
    substitutions: list[str] = []
    while j < n:
        ch = text[j]
        if ch == '"':
            return ''.join(out), substitutions, j + 1, False
        if ch == '\\' and j + 1 < n:
            nxt = text[j + 1]
            if nxt == '\n':
                j += 2
                continue
            if nxt in ('"', '\\', '$', '`'):
                out.append(nxt)
                j += 2
                continue
            out.append('\\')
            out.append(nxt)
            j += 2
            continue
        if text.startswith('$(', j):
            inner, new_j, err = _read_cmd_subst(text, j)
            if err:
                return '', substitutions, n, True
            substitutions.append(inner)
            out.append(text[j:new_j])
            j = new_j
            continue
        if ch == '`':
            inner, new_j, err = _read_backtick(text, j)
            if err:
                return '', substitutions, n, True
            substitutions.append(inner)
            out.append(text[j:new_j])
            j = new_j
            continue
        out.append(ch)
        j += 1
    return '', substitutions, n, True


def _extract_unquoted_heredoc_substs(body: str) -> list[str]:
    substs: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == '\\' and i + 1 < n:
            i += 2
            continue
        if body.startswith('$(', i):
            inner, new_i, err = _read_cmd_subst(body, i)
            if err:
                substs.append(body[i + 2:])
                break
            substs.append(inner)
            i = new_i
            continue
        if ch == '`':
            inner, new_i, err = _read_backtick(body, i)
            if err:
                substs.append(body[i + 1:])
                break
            substs.append(inner)
            i = new_i
            continue
        i += 1
    return substs


def scan_shell(command: str, *, _depth: int = 0) -> tuple[list[ShellSegment], bool]:
    """Parse a shell command into normalized segments plus a syntax error flag."""
    if _depth > 8:
        return [], True

    text = command or ''
    n = len(text)
    i = 0
    segments: list[ShellSegment] = []
    nested_scripts: list[str] = []
    cur_tokens: list[str] = []
    cur_heredocs: list[tuple[str, bool]] = []
    cur_redirects: list[str] = []
    pending_heredocs: list[tuple[ShellSegment, str, bool, bool]] = []
    expect_redirect_target = False
    expect_output_redirect = False
    pending_heredoc_spec: tuple[ShellSegment | None, bool] | None = None

    cur_word: list[str] = []
    in_word = False
    word_was_quoted = False

    cur_seg = ShellSegment(cur_tokens, cur_heredocs, cur_redirects)

    def flush_word():
        nonlocal in_word, word_was_quoted, expect_redirect_target, expect_output_redirect, pending_heredoc_spec
        if not in_word:
            return
        tok = ''.join(cur_word)
        cur_word.clear()
        in_word = False
        was_quoted = word_was_quoted
        word_was_quoted = False
        if pending_heredoc_spec is not None:
            seg_ref, strip_tabs = pending_heredoc_spec
            pending_heredoc_spec = None
            pending_heredocs.append((seg_ref or cur_seg, tok, strip_tabs, was_quoted))
            return
        if expect_redirect_target:
            expect_redirect_target = False
            cur_seg.redirect_targets.append(tok)
            if expect_output_redirect:
                cur_seg.output_redirects.append(tok)
                expect_output_redirect = False
            return
        cur_seg.tokens.append(tok)

    def flush_segment(*, mark_to_pipe: bool = False, next_from_pipe: bool = False):
        nonlocal cur_seg
        flush_word()
        if expect_redirect_target or pending_heredoc_spec is not None:
            return True
        if cur_seg.tokens or cur_seg.heredocs or cur_seg.redirect_targets:
            if mark_to_pipe:
                cur_seg.to_pipe = True
            segments.append(cur_seg)
        cur_seg = ShellSegment([], [], [], from_pipe=next_from_pipe)
        return False

    def consume_heredocs(pos: int) -> tuple[int, bool]:
        nonlocal pending_heredocs
        if not pending_heredocs:
            return pos, False
        for target_seg, delim, strip_tabs, quoted_delim in pending_heredocs:
            body_lines: list[str] = []
            closed = False
            while pos < n:
                nl = text.find('\n', pos)
                if nl == -1:
                    line = text[pos:]
                    pos = n
                else:
                    line = text[pos:nl]
                    pos = nl + 1
                cmp_line = line.lstrip('\t') if strip_tabs else line
                if cmp_line == delim:
                    closed = True
                    break
                body_lines.append(line + ('\n' if nl != -1 else ''))
            if not closed:
                return pos, True
            body = ''.join(body_lines)
            target_seg.heredocs.append((body, quoted_delim))
            if not quoted_delim:
                nested_scripts.extend(_extract_unquoted_heredoc_substs(body))
        pending_heredocs = []
        return pos, False

    while i < n:
        ch = text[i]

        if ch == '\\':
            if i + 1 >= n:
                return segments, True
            nxt = text[i + 1]
            if nxt == '\n':
                i += 2
                continue
            cur_word.append(nxt)
            in_word = True
            i += 2
            continue

        if ch == "'":
            inner, new_i, err = _read_quoted_single(text, i)
            if err:
                return segments, True
            cur_word.append(inner)
            in_word = True
            word_was_quoted = True
            i = new_i
            continue

        if text.startswith("$'", i):
            inner, new_i, err = _read_ansi_c_single(text, i)
            if err:
                return segments, True
            cur_word.append(inner)
            in_word = True
            word_was_quoted = True
            i = new_i
            continue

        if ch == '"':
            inner, substs, new_i, err = _read_double_quoted(text, i)
            if err:
                return segments, True
            nested_scripts.extend(substs)
            cur_word.append(inner)
            in_word = True
            word_was_quoted = True
            i = new_i
            continue

        if text.startswith('$(', i):
            inner, new_i, err = _read_cmd_subst(text, i)
            if err:
                return segments, True
            if not text.startswith('$((', i):
                nested_scripts.append(inner)
            else:
                nested_scripts.extend(_extract_unquoted_heredoc_substs(inner))
            cur_word.append(text[i:new_i])
            in_word = True
            i = new_i
            continue

        if text.startswith('<(', i) or text.startswith('>(', i):
            inner, new_i, err = _read_cmd_subst('$' + text[i + 1:], 0)
            if err:
                return segments, True
            nested_scripts.append(inner)
            cur_word.append(text[i:i + new_i])
            in_word = True
            i = i + new_i
            continue

        if ch == '`':
            inner, new_i, err = _read_backtick(text, i)
            if err:
                return segments, True
            nested_scripts.append(inner)
            cur_word.append(text[i:new_i])
            in_word = True
            i = new_i
            continue

        if ch == '#' and not in_word:
            nl = text.find('\n', i)
            if nl == -1:
                break
            i = nl
            continue

        if ch in (' ', '\t', '\r'):
            flush_word()
            i += 1
            continue

        if ch == '\n':
            if flush_segment():
                return segments, True
            i, err = consume_heredocs(i + 1)
            if err:
                return segments, True
            continue

        # Redirections (possibly prefixed with fd digits if cur_word is pure digits)
        if ch in ('<', '>') or (ch == '&' and text.startswith(('&>>', '&>'), i)):
            redir_fd = None
            if in_word and all('0' <= c <= '9' for c in cur_word):
                redir_fd = ''.join(cur_word)
                cur_word.clear()
                in_word = False
            else:
                flush_word()
            is_stdin_fd = redir_fd in (None, '0')
            if text.startswith('<<<', i):
                if is_stdin_fd:
                    cur_seg.has_stdin_redir = True
                expect_redirect_target = True
                expect_output_redirect = False
                i += 3
                continue
            if text.startswith('<<-', i):
                if is_stdin_fd:
                    cur_seg.has_stdin_redir = True
                    cur_seg.has_stdin_heredoc = True
                pending_heredoc_spec = (cur_seg, True)
                i += 3
                continue
            if text.startswith('<<', i):
                if is_stdin_fd:
                    cur_seg.has_stdin_redir = True
                    cur_seg.has_stdin_heredoc = True
                pending_heredoc_spec = (cur_seg, False)
                i += 2
                continue
            if text.startswith(('>&', '<&'), i):
                is_in = text.startswith('<&', i)
                if is_in and is_stdin_fd:
                    cur_seg.has_stdin_redir = True
                j = i + 2
                while j < n and (text[j].isdigit() or text[j] == '-'):
                    j += 1
                if j == i + 2:
                    expect_redirect_target = True
                    expect_output_redirect = not is_in
                i = j
                continue
            if text.startswith(('&>>', '&>', '>>', '>|', '<>'), i):
                if text.startswith('<>', i):
                    cur_seg.has_stdin_redir = True
                op_len = 3 if text.startswith('&>>', i) else 2
                expect_redirect_target = True
                expect_output_redirect = True
                i += op_len
                continue
            if ch == '<':
                cur_seg.has_stdin_redir = True
                expect_output_redirect = False
            else:
                expect_output_redirect = True
            expect_redirect_target = True
            i += 1
            continue

        # Command separators
        if text.startswith(('&&', '||', '|&'), i):
            is_pipe = text.startswith('|&', i)
            if flush_segment(mark_to_pipe=is_pipe, next_from_pipe=is_pipe):
                return segments, True
            i += 2
            continue
        if ch in (';', '&', '|', '(', ')'):
            is_pipe = ch == '|'
            if flush_segment(mark_to_pipe=is_pipe, next_from_pipe=is_pipe):
                return segments, True
            i += 1
            continue

        if ch in ('{', '}') and not in_word and not cur_seg.tokens:
            nxt = text[i + 1] if i + 1 < n else ' '
            if nxt in (' ', '\t', '\n', ';'):
                i += 1
                continue

        cur_word.append(ch)
        in_word = True
        i += 1

    if flush_segment():
        return segments, True
    if pending_heredocs:
        return segments, True

    for sub in nested_scripts:
        sub_segs, sub_err = scan_shell(sub, _depth=_depth + 1)
        segments.extend(sub_segs)
        if sub_err:
            return segments, True

    return segments, False


# ------------------------------------------------------------ policy evaluation

def _expand_safe_vars(raw_path: str, safe_vars: dict[str, str] | None) -> str | None:
    if '$' not in raw_path:
        return raw_path
    if not safe_vars:
        return None
    missing = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal missing
        name = match.group(1) or match.group(2)
        val = safe_vars.get(name)
        if val is None:
            missing = True
            return ''
        return val

    expanded = _VAR_REF_RE.sub(_repl, raw_path)
    if missing or '$' in expanded or '`' in expanded:
        return None
    return expanded


def _is_safe_tmp_path(raw_path: str, cwd: str, safe_vars: dict[str, str] | None = None) -> bool:
    p = raw_path.strip()
    if '$' in p:
        expanded = _expand_safe_vars(p, safe_vars)
        if expanded is None:
            return False
        p = expanded
    if not p or any(ch in p for ch in ('*', '?', '[', '$', '`')):
        return False
    if p == '~' or p.startswith('~/'):
        return False
    base = Path(cwd) if cwd else Path('/tmp')
    try:
        candidate = Path(p) if Path(p).is_absolute() else (base / p)
        # Resolve '..' lexically without requiring target existence
        parts: list[str] = []
        for part in candidate.parts:
            if part in ('', '.'):
                continue
            if part == '..':
                if len(parts) <= 1:
                    return False
                parts.pop()
            else:
                parts.append(part)
        norm = '/' + '/'.join(parts[1:]) if parts else '/'
    except (ValueError, OSError):
        return False
    for prefix in ('/tmp/', '/var/tmp/'):
        if norm.startswith(prefix) and len(norm) > len(prefix):
            return True
    return False


def _unwrap_prefix(tokens: list[str]) -> tuple[list[str], str | None]:
    """Strip shell control keywords, env assignments, and benign wrappers."""
    cur = list(tokens)
    for _ in range(16):
        while cur and (cur[0] in SHELL_PREFIX_KEYWORDS or ENV_ASSIGN_RE.match(cur[0])):
            cur.pop(0)
        if not cur:
            return [], None
        name = Path(cur[0]).name
        if name in ESCALATION_TOOLS:
            return cur, f'Privilege escalation (`{name}`) requires user confirmation.'
        if name == 'exec':
            idx = 1
            while idx < len(cur) and cur[idx].startswith('-'):
                if cur[idx] == '-a':
                    idx += 2
                    continue
                if cur[idx] == '--':
                    idx += 1
                    break
                idx += 1
            cur = cur[idx:]
            continue
        if name == 'command':
            idx = 1
            while idx < len(cur) and cur[idx].startswith('-'):
                if any(c in cur[idx] for c in ('v', 'V')):
                    return [], None
                if cur[idx] == '--':
                    idx += 1
                    break
                idx += 1
            cur = cur[idx:]
            continue
        if name == 'env':
            idx = 1
            while idx < len(cur):
                tok = cur[idx]
                if tok == '--':
                    idx += 1
                    break
                if tok in ('-u', '-C', '--unset', '--chdir', '-S', '--split-string'):
                    idx += 2
                    continue
                if tok.startswith('-') or ENV_ASSIGN_RE.match(tok):
                    idx += 1
                    continue
                break
            if idx >= len(cur):
                return [], None
            cur = cur[idx:]
            continue
        if name in ('time', 'nohup', 'setsid', 'strace'):
            idx = 1
            while idx < len(cur) and cur[idx].startswith('-'):
                if name == 'strace' and cur[idx] in ('-e', '-o', '-p', '-s', '-u'):
                    idx += 2
                    continue
                if cur[idx] == '--':
                    idx += 1
                    break
                idx += 1
            cur = cur[idx:]
            continue
        if name in ('nice', 'ionice'):
            idx = 1
            while idx < len(cur) and cur[idx].startswith('-'):
                if cur[idx] in ('-n', '-c', '-p', '-t'):
                    idx += 2
                    continue
                if cur[idx] == '--':
                    idx += 1
                    break
                idx += 1
            cur = cur[idx:]
            continue
        if name == 'timeout':
            idx = 1
            while idx < len(cur) and cur[idx].startswith('-'):
                if cur[idx] in ('-k', '-s', '--kill-after', '--signal'):
                    idx += 2
                    continue
                if cur[idx] == '--':
                    idx += 1
                    break
                idx += 1
            if idx < len(cur):
                idx += 1  # duration
            cur = cur[idx:]
            continue
        if name == 'xvfb-run':
            idx = 1
            while idx < len(cur) and cur[idx].startswith('-'):
                if cur[idx] in ('-e', '-f', '-n', '-s', '-w', '--error-file', '--auth-file', '--server-num', '--server-args', '--wait'):
                    idx += 2
                    continue
                if cur[idx] == '--':
                    idx += 1
                    break
                idx += 1
            cur = cur[idx:]
            continue
        if name == 'xargs':
            idx = 1
            while idx < len(cur) and cur[idx].startswith('-'):
                if cur[idx] in ('-a', '-d', '-E', '-I', '-L', '-n', '-P', '-s', '--arg-file', '--delimiter', '--eof', '--replace', '--max-lines', '--max-args', '--max-procs', '--max-chars'):
                    idx += 2
                    continue
                if cur[idx] == '--':
                    idx += 1
                    break
                idx += 1
            cur = cur[idx:]
            continue
        return cur, None
    return cur, None


def _check_python_subprocess_safe(code: str, cwd: str, depth: int) -> bool:
    """Allow `python -c` with `subprocess` only when all calls use safe constant list/tuple commands."""
    if _PY_NON_SUBPROC_RISK_RE.search(code):
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False

    sub_aliases: set[str] = set()
    sub_funcs: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.', 1)[0]
                if top in _PY_FORBIDDEN_IMPORTS:
                    return False
                if alias.name == 'subprocess':
                    sub_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or '').split('.', 1)[0]
            if mod in _PY_FORBIDDEN_IMPORTS:
                return False
            if node.module == 'subprocess':
                for alias in node.names:
                    if alias.name not in _PY_SUBPROC_METHODS:
                        return False
                    sub_funcs[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in ('exec', 'eval', 'compile', '__import__', 'getattr'):
                return False

    if not sub_aliases and not sub_funcs:
        return False

    safe_call_nodes: set[int] = set()
    safe_func_attr_nodes: set[int] = set()
    safe_alias_name_nodes: set[int] = set()
    call_count = 0

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        is_alias_call = (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in sub_aliases
        )
        is_direct_call = isinstance(node.func, ast.Name) and node.func.id in sub_funcs
        if not (is_alias_call or is_direct_call):
            continue
        method_name = node.func.attr if is_alias_call else sub_funcs[node.func.id]
        if method_name not in _PY_SUBPROC_METHODS:
            return False
        if len(node.args) != 1 or not isinstance(node.args[0], (ast.List, ast.Tuple)) or not node.args[0].elts:
            return False
        cmd_tokens: list[str] = []
        for elt in node.args[0].elts:
            if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
                return False
            cmd_tokens.append(elt.value)
        sub_cwd = cwd
        for kw in node.keywords:
            if kw.arg is None or kw.arg not in _PY_SUBPROC_SAFE_KWARGS:
                return False
            if kw.arg == 'shell':
                if not isinstance(kw.value, ast.Constant) or kw.value.value is not False:
                    return False
            elif kw.arg == 'cwd':
                if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    sub_cwd = kw.value.value
                elif not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                    return False
        dec = evaluate_shell_command(shlex.join(cmd_tokens), cwd=sub_cwd, _depth=depth + 1)
        if dec.ask:
            return False
        call_count += 1
        safe_call_nodes.add(id(node.func))
        if is_alias_call:
            safe_alias_name_nodes.add(id(node.func.value))
            safe_func_attr_nodes.add(id(node.func))

    if call_count == 0:
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and (node.id in sub_aliases or node.id in sub_funcs):
            if id(node) not in safe_call_nodes and id(node) not in safe_alias_name_nodes:
                return False
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in sub_aliases:
            if id(node) not in safe_func_attr_nodes:
                return False
    return True


def _check_inline_code(lang: str, code: str, *, cwd: str = '', depth: int = 0) -> PreToolDecision | None:
    if not code or not code.strip():
        return None
    if lang == 'python':
        m = PY_INLINE_RISK_RE.search(code)
        if m and not _check_python_subprocess_safe(code, cwd, depth):
            return PreToolDecision(True, f'Inline `python -c` calls `{m.group(0)}` (network/subprocess/dynamic execution).', 'wrapper-python')
        if PY_INLINE_HTTP_LIB_RE.search(code):
            mut = PY_HTTP_MUTATE_RE.search(code) or _PY_URLOPEN_POS_DATA_RE.search(code)
            if mut:
                return PreToolDecision(True, f'Inline `python -c` performs an HTTP mutation (`{mut.group(0).strip()}`).', 'wrapper-python')
    elif lang == 'node':
        m = NODE_INLINE_RISK_RE.search(code)
        if m:
            return PreToolDecision(True, f'Inline `node -e` calls `{m.group(0)}` (network/subprocess/eval).', 'wrapper-node')
    else:
        m = GENERIC_INLINE_RISK_RE.search(code)
        if m:
            return PreToolDecision(True, f'Inline `{lang} -e` calls `{m.group(0)}` (network/external command).', 'wrapper-inline')
    return None


def _python_c_code(tokens: list[str]) -> str | None:
    args = tokens[1:]
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in PYTHON_OPTS_WITH_ARG:
            i += 2
            continue
        if tok == '-c':
            return args[i + 1] if i + 1 < len(args) else None
        if tok.startswith('-c') and len(tok) > 2:
            return tok[2:]
        if tok == '--' or tok == '-m' or not tok.startswith('-'):
            return None
        i += 1
    return None


def inline_python_syntax_error(command: str) -> str:
    """Deny reason when `python3 -c` code in a shell command is guaranteed to fail with SyntaxError; '' if valid or unchecked."""
    if not isinstance(command, str) or '-c' not in command:
        return ''
    segments, parse_err = scan_shell(command)
    if parse_err:
        return ''
    for seg in segments:
        tokens, _ = _unwrap_prefix(seg.tokens)
        if not tokens:
            continue
        prog = Path(tokens[0]).name
        if prog not in ('python', 'python3') and not prog.startswith('python3.'):
            continue
        code = _python_c_code(tokens)
        # `$`/backtick may come from shell expansion not reconstructed by the scanner
        if not code or '$' in code or '`' in code:
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                compile(code, '<python -c>', 'exec')
        except SyntaxError as exc:
            line = (exc.text or '').strip()[:120]
            return (
                f'Invalid `python3 -c` code: SyntaxError line {exc.lineno}: {exc.msg}'
                + (f' (`{line}`)' if line else '')
                + '. Usually caused by escaped quotes (`\\"` or `\'`) inside shell single quotes. Rewrite as a heredoc '
                "`python3 - <<'PY'` ... `PY` without quote escaping, or save the script to a scratch file and run it."
            )
        except (ValueError, MemoryError, RecursionError):
            continue
    return ''


_HEREDOC_OPEN_RE = re.compile(r'<<-?[ \t]*(?:\'([^\']+)\'|"([^"]+)"|([A-Za-z_][A-Za-z0-9_]*))')
_HEREDOC_STDIN_PROGS = frozenset({'bash', 'sh', 'zsh', 'dash', 'ksh', 'ruby', 'perl', 'jq'})


def shell_heredoc_error(command: str) -> str:
    """Deny reason for Bash heredoc syntax/stdin bugs that always fail or silently drop piped stdin."""
    if not isinstance(command, str) or not re.search(r'<<(?![<])', command):
        return ''
    segments, parse_err = scan_shell(command)
    if parse_err:
        lines = command.splitlines()
        for m in _HEREDOC_OPEN_RE.finditer(command):
            delim = m.group(1) or m.group(2) or m.group(3)
            if not delim:
                continue
            start_line = command.count('\n', 0, m.end()) + 1
            tail_lines = lines[start_line:]
            exact_re = re.compile(rf'^\t*{re.escape(delim)}$')
            if any(exact_re.match(ln) for ln in tail_lines):
                continue
            bad_re = re.compile(rf'^\t*{re.escape(delim)}[ \t]*(?:\||&&|\|\||;|>)')
            for ln in tail_lines:
                if bad_re.match(ln):
                    return (
                        f"Malformed heredoc closing delimiter (`{ln.strip()[:80]}`): Bash requires `{delim}` "
                        f"alone on its closing line. Put pipes or `&&` on the opening line instead "
                        f"(e.g. `python3 - <<'{delim}' | ...`)."
                    )
        return ''

    for seg in segments:
        if not (seg.from_pipe and seg.has_stdin_heredoc and seg.heredocs):
            continue
        tokens, _ = _unwrap_prefix(seg.tokens)
        if not tokens:
            continue
        prog = Path(tokens[0]).name
        if prog in PYTHON_BINS or prog.startswith('python3.') or prog in NODE_BINS or prog in _HEREDOC_STDIN_PROGS:
            return (
                "Piped stdin (`| ... <<'EOF'`) is overwritten by the heredoc on fd 0, so the piped output "
                "is lost (causes `JSONDecodeError` / empty stdin). Use `| python3 -c '...'`, save the script "
                "to a scratch file (`| python3 /tmp/script.py`), or run the producer command inside Python."
            )
    return ''


def _eval_python(tokens: list[str], heredocs: list[tuple[str, bool]], cwd: str = '', depth: int = 0) -> PreToolDecision:
    args = tokens[1:]
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == '--':
            i += 1
            break
        if tok in PYTHON_OPTS_WITH_ARG:
            i += 2
            continue
        if tok == '-c' and i + 1 < len(args):
            res = _check_inline_code('python', args[i + 1], cwd=cwd, depth=depth)
            return res or PreToolDecision(False)
        if tok.startswith('-c') and len(tok) > 2:
            res = _check_inline_code('python', tok[2:], cwd=cwd, depth=depth)
            return res or PreToolDecision(False)
        if tok == '-m':
            return PreToolDecision(False)
        if tok == '-':
            for body, _ in heredocs:
                res = _check_inline_code('python', body, cwd=cwd, depth=depth)
                if res:
                    return res
            return PreToolDecision(False)
        if tok.startswith('-'):
            i += 1
            continue
        script_name = Path(tok).name
        if script_name == 'gerrit_cl.py' and '--apply' in args[i + 1:]:
            return PreToolDecision(True, 'Gerrit write operation (`gerrit_cl.py --apply`) mutates external CL state.', 'gerrit-apply')
        if script_name == 'vertex_helper.py' and args[i + 1:i + 3] == ['cache', 'create']:
            return PreToolDecision(True, '`vertex_helper.py cache create` creates a paid Vertex cache; explicit per-batch approval is required.', 'paid-resource')
        return PreToolDecision(False)
    return PreToolDecision(False)


def _eval_node(tokens: list[str], heredocs: list[tuple[str, bool]]) -> PreToolDecision:
    args = tokens[1:]
    prog = Path(tokens[0]).name
    if prog == 'deno' and args and args[0] == 'eval' and len(args) > 1:
        res = _check_inline_code('node', args[1])
        return res or PreToolDecision(False)
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == '--':
            i += 1
            break
        if tok in NODE_OPTS_WITH_ARG:
            i += 2
            continue
        if tok in ('-e', '--eval', '-p', '--print') and i + 1 < len(args):
            res = _check_inline_code('node', args[i + 1])
            return res or PreToolDecision(False)
        if tok.startswith(('--eval=', '--print=')):
            res = _check_inline_code('node', tok.split('=', 1)[1])
            return res or PreToolDecision(False)
        if tok == '-':
            for body, _ in heredocs:
                res = _check_inline_code('node', body)
                if res:
                    return res
            return PreToolDecision(False)
        if tok.startswith('-'):
            i += 1
            continue
        return PreToolDecision(False)
    return PreToolDecision(False)


def _eval_shell_wrapper(tokens: list[str], heredocs: list[tuple[str, bool]], cwd: str, depth: int) -> PreToolDecision:
    prog = Path(tokens[0]).name
    args = tokens[1:]
    if prog == 'eval':
        idx = 1 if args and args[0] == '--' else 0
        script = ' '.join(args[idx:])
        if not script.strip():
            return PreToolDecision(False)
        return evaluate_shell_command(script, cwd=cwd, _depth=depth + 1)

    i = 0
    has_c = False
    has_s = False
    while i < len(args):
        tok = args[i]
        if tok == '--':
            i += 1
            break
        if tok in ('-o', '+o'):
            i += 2
            continue
        if tok == '-c' or (tok.startswith('-') and not tok.startswith('--') and 'c' in tok[1:]):
            has_c = True
            i += 1
            break
        if tok == '-s' or (tok.startswith('-') and not tok.startswith('--') and 's' in tok[1:]):
            has_s = True
        if tok.startswith(('-', '+')):
            i += 1
            continue
        break
    if has_c:
        if i >= len(args):
            return PreToolDecision(True, f'Invocation of `{prog} -c` without an explicit script argument.', 'wrapper-shell')
        return evaluate_shell_command(args[i], cwd=cwd, _depth=depth + 1)
    if has_s or (not args and heredocs):
        for body, _ in heredocs:
            res = evaluate_shell_command(body, cwd=cwd, _depth=depth + 1)
            if res.ask:
                return res
    return PreToolDecision(False)


def _eval_git(tokens: list[str]) -> PreToolDecision:
    args = tokens[1:]
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in GIT_FLAGS_WITH_VALUE:
            i += 2
            continue
        if tok.startswith(('--git-dir=', '--work-tree=', '--namespace=', '--super-prefix=', '--exec-path=', '--config-env=')):
            i += 1
            continue
        if tok.startswith('-'):
            i += 1
            continue
        sub = tok
        rest = args[i + 1:]
        if sub == 'push':
            return PreToolDecision(True, '`git push` pushes changes to a remote and is hard to revert.', 'git-push')
        if sub == 'send-email':
            return PreToolDecision(True, '`git send-email` sends patches out via email.', 'git-send-email')
        if sub == 'reset' and '--hard' in rest:
            return PreToolDecision(True, '`git reset --hard` permanently discards local working-tree changes.', 'git-reset-hard')
        if sub == 'clean':
            for r in rest:
                if r == '--force' or (r.startswith('-') and not r.startswith('--') and 'f' in r[1:]):
                    return PreToolDecision(True, '`git clean -f` permanently deletes untracked files.', 'git-clean')
        if sub == 'remote' and rest and rest[0] in ('add', 'remove', 'rm', 'rename', 'set-url', 'set-head', 'prune'):
            return PreToolDecision(True, f'`git remote {rest[0]}` modifies remote configuration.', 'git-remote')
        return PreToolDecision(False)
    return PreToolDecision(False)


def _eval_gh(tokens: list[str]) -> PreToolDecision:
    args = tokens[1:]
    pos: list[str] = []
    i = 0
    method: str | None = None
    has_payload = False
    has_graphql_mutation = False
    inline_query = opaque_payload = False

    while i < len(args):
        tok = args[i]
        if tok in GH_FLAGS_WITH_VALUE:
            i += 2
            continue
        if tok.startswith(('--repo=', '--hostname=')):
            i += 1
            continue
        if tok in ('-X', '--method') and i + 1 < len(args):
            method = args[i + 1].upper()
            i += 2
            continue
        if tok.startswith('--method='):
            method = tok.split('=', 1)[1].upper()
            i += 1
            continue
        if tok.startswith('-X') and len(tok) > 2:
            method = tok[2:].upper()
            i += 1
            continue
        if tok in ('-f', '-F', '--field', '--raw-field', '--input'):
            has_payload = True
            val = args[i + 1] if i + 1 < len(args) else ''
            if re.search(r'\bmutation\b', val):
                has_graphql_mutation = True
            if tok == '--input' or '=@' in val:
                opaque_payload = True
            elif val.startswith('query='):
                inline_query = True
            i += 2
            continue
        if tok.startswith(('--field=', '--raw-field=', '--input=')):
            has_payload = True
            if re.search(r'\bmutation\b', tok):
                has_graphql_mutation = True
            if tok.startswith('--input=') or '=@' in tok:
                opaque_payload = True
            elif tok.split('=', 1)[1].startswith('query='):
                inline_query = True
            i += 1
            continue
        if tok.startswith('-'):
            i += 1
            continue
        pos.append(tok)
        i += 1

    if not pos:
        return PreToolDecision(False)
    group = pos[0]
    if group == 'api':
        if has_graphql_mutation:
            return PreToolDecision(True, '`gh api` executes a GraphQL mutation against GitHub.', 'gh-api-mutation')
        if method and method not in CURL_READONLY_METHODS and not (method == 'POST' and pos[1:2] == ['graphql']):
            return PreToolDecision(True, f'`gh api -X {method}` mutates GitHub API state.', 'gh-api-mutation')
        if pos[1:2] == ['graphql'] and inline_query and not opaque_payload:
            return PreToolDecision(False)
        if has_payload and method not in CURL_READONLY_METHODS:
            return PreToolDecision(True, '`gh api` with payload fields sends a POST request to the GitHub API.', 'gh-api-mutation')
        return PreToolDecision(False)

    if len(pos) >= 2:
        sub = pos[1]
        if group in GH_MUTATING_SUBCOMMANDS and sub in GH_MUTATING_SUBCOMMANDS[group]:
            return PreToolDecision(True, f'`gh {group} {sub}` mutates state on GitHub.', f'gh-{group}-{sub}')
    return PreToolDecision(False)


def _eval_curl(tokens: list[str]) -> PreToolDecision:
    args = tokens[1:]
    method: str | None = None
    has_get_flag = False
    has_payload = False
    skip_val = frozenset({
        '-H', '--header', '-A', '--user-agent', '-e', '--referer', '-u', '--user',
        '-o', '--output', '-w', '--write-out', '-m', '--max-time', '--connect-timeout',
        '--resolve', '-b', '--cookie', '-c', '--cookie-jar', '--cacert', '--cert', '--key',
        '-x', '--proxy',
    })
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == '--':
            break
        if tok in skip_val:
            i += 2
            continue
        if tok in ('-G', '--get'):
            has_get_flag = True
            i += 1
            continue
        if tok in ('-X', '--request') and i + 1 < len(args):
            method = args[i + 1].upper()
            i += 2
            continue
        if tok.startswith('--request='):
            method = tok.split('=', 1)[1].upper()
            i += 1
            continue
        if tok.startswith('-X') and len(tok) > 2:
            method = tok[2:].upper()
            i += 1
            continue
        if tok in CURL_DATA_FLAGS:
            has_payload = True
            i += 2
            continue
        if any(tok.startswith(flag + '=') for flag in CURL_DATA_FLAGS if flag.startswith('--')):
            has_payload = True
            i += 1
            continue
        if tok.startswith(('-d', '-F', '-T')) and len(tok) > 2 and not tok.startswith('--'):
            has_payload = True
            i += 1
            continue
        i += 1

    if method and method not in CURL_READONLY_METHODS:
        return PreToolDecision(True, f'`curl -X {method}` sends an HTTP mutation to an external endpoint.', 'curl-mutation')
    if has_payload and not (has_get_flag or method == 'GET'):
        return PreToolDecision(True, '`curl` with body/upload data sends an HTTP mutation request.', 'curl-mutation')
    return PreToolDecision(False)


def _eval_wget(tokens: list[str]) -> PreToolDecision:
    args = tokens[1:]
    for idx, tok in enumerate(args):
        if tok in WGET_MUTATION_FLAGS or any(tok.startswith(f + '=') for f in WGET_MUTATION_FLAGS):
            return PreToolDecision(True, f'`wget {tok.split("=", 1)[0]}` sends an HTTP mutation payload.', 'wget-mutation')
        if tok == '--method' and idx + 1 < len(args) and args[idx + 1].upper() not in CURL_READONLY_METHODS:
            return PreToolDecision(True, f'`wget --method {args[idx + 1].upper()}` sends an HTTP mutation.', 'wget-mutation')
        if tok.startswith('--method=') and tok.split('=', 1)[1].upper() not in CURL_READONLY_METHODS:
            return PreToolDecision(True, f'`wget {tok}` sends an HTTP mutation.', 'wget-mutation')
    return PreToolDecision(False)


def _eval_rsync(tokens: list[str], cwd: str, safe_vars: dict[str, str] | None = None) -> PreToolDecision:
    args = tokens[1:]
    for idx, tok in enumerate(args):
        if tok in ('-e', '--rsh') or tok.startswith('--rsh='):
            return PreToolDecision(True, '`rsync` uses a remote transport (`-e`/`--rsh`).', 'rsync-remote')
        if tok.startswith('-'):
            if tok == '--delete' or tok.startswith('--delete-'):
                targets = [a for a in args[idx:] if not a.startswith('-')]
                if not targets or any(not _is_safe_tmp_path(t, cwd, safe_vars) for t in targets):
                    return PreToolDecision(True, '`rsync --delete` outside `/tmp` risks deleting data.', 'rsync-delete')
            continue
        if tok.startswith('rsync://'):
            return PreToolDecision(True, '`rsync` accesses a remote target (`rsync://`).', 'rsync-remote')
        if ':' in tok and not tok.startswith(('/', './', '../')):
            return PreToolDecision(True, '`rsync` accesses a remote host (`host:path`).', 'rsync-remote')
    return PreToolDecision(False)


def _eval_agent_browser(tokens: list[str]) -> PreToolDecision:
    args = tokens[1:]
    pos: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in AGENT_BROWSER_FLAGS_WITH_VALUE:
            i += 2
            continue
        if tok.startswith('-') and '=' in tok:
            i += 1
            continue
        if tok.startswith('-'):
            if tok in ('-h', '--help', '--version', '-V'):
                return PreToolDecision(False)
            i += 1
            continue
        pos.append(tok)
        i += 1

    if not pos:
        return PreToolDecision(False)
    sub = pos[0].lower()
    if sub == 'find' and len(pos) >= 4:
        action = pos[3].lower()
        if action in ('text', 'html', 'value', 'attr', 'count', 'box', 'wait'):
            return PreToolDecision(False)
        return PreToolDecision(True, f'`agent-browser find ... {action}` performs an interactive/mutating browser action.', 'browser-cli')
    if sub == 'network' and len(pos) >= 2:
        if pos[1].lower() in ('requests', 'har'):
            return PreToolDecision(False)
        return PreToolDecision(True, f'`agent-browser network {pos[1]}` modifies browser network interception.', 'browser-cli')
    if sub in AGENT_BROWSER_READONLY:
        return PreToolDecision(False)
    return PreToolDecision(True, f'`agent-browser {sub}` is a mutating/interactive browser action.', 'browser-cli')


def _eval_rm(tokens: list[str], cwd: str, safe_vars: dict[str, str] | None = None) -> PreToolDecision:
    args = tokens[1:]
    recursive = False
    paths: list[str] = []
    after_dd = False
    for tok in args:
        if not after_dd and tok == '--':
            after_dd = True
            continue
        if not after_dd and tok.startswith('-') and len(tok) > 1:
            if tok in ('--recursive',):
                recursive = True
            elif not tok.startswith('--') and ('r' in tok[1:] or 'R' in tok[1:]):
                recursive = True
            continue
        paths.append(tok)

    if not paths:
        return PreToolDecision(False)
    for p in paths:
        stripped = p.rstrip('/') or '/'
        if stripped in ('/', '~', '$HOME', '.', '..') or stripped.startswith(('~/', '$HOME/')):
            if not _is_safe_tmp_path(p, cwd, safe_vars):
                return PreToolDecision(True, f'`rm` targets a critical/risky path (`{p}`).', 'rm-destructive')
        if recursive and not _is_safe_tmp_path(p, cwd, safe_vars):
            return PreToolDecision(True, f'`rm -r` on a non-tmp path (`{p}`) is destructive/irreversible.', 'rm-recursive')
    return PreToolDecision(False)



def _resolve_path(raw: str, cwd: str) -> str:
    s = raw.strip().strip('"\'')
    if not s or '\n' in s or len(s) > 1024:
        return ''
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = Path(cwd or '.') / p
    try:
        return str(p.resolve())
    except (OSError, RuntimeError):
        return str(p)


def _hits_protected(raws, cwd: str) -> bool:
    protected, _ = _PROTECTED.get()
    return bool(protected) and any(_resolve_path(r, cwd) in protected for r in raws if isinstance(r, str))


def _rule_file_ask(target: str) -> PreToolDecision:
    return PreToolDecision(True, f'Modifying global cross-agent rules ({target}); explicit user confirmation is required.', 'rule-file-edit')


def _string_values(obj, depth: int = 0):
    if depth > 4:
        return
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _string_values(value, depth + 1)
    elif isinstance(obj, list):
        for value in obj:
            yield from _string_values(value, depth + 1)


def _eval_edit_tool(args: dict | None, cwd: str) -> PreToolDecision:
    candidates = []
    for value in _string_values(args or {}):
        candidates.append(value)
        candidates.extend(m.strip() for m in PATCH_FILE_RE.findall(value))
    if _hits_protected(candidates, cwd):
        return _rule_file_ask('AGENTS.md / views/boot.md / PROTOCOL.md')
    return PreToolDecision(False)


def _segment_writes_rule_file(seg: ShellSegment, cwd: str) -> bool:
    protected, root = _PROTECTED.get()
    if not protected:
        return False
    if _hits_protected(seg.redirect_targets, cwd):
        return True
    tokens, _ = _unwrap_prefix(seg.tokens)
    if not tokens:
        return False
    prog, args = Path(tokens[0]).name, tokens[1:]
    paths = [a for a in args if not a.startswith('-')]
    if prog in ('sed', 'perl') and any(a.startswith('-i') or a.startswith('--in-place') for a in args):
        return _hits_protected(paths, cwd)
    if prog in ANY_ARG_WRITE_PROGS:
        return _hits_protected(paths, cwd)
    if prog in DEST_LAST_PROGS and paths:
        return _hits_protected(paths[-1:], cwd)
    if prog == 'dd':
        return _hits_protected([a[3:] for a in args if a.startswith('of=')], cwd)
    if prog in PYTHON_BINS or prog.startswith('python3.') or prog in NODE_BINS:
        if prog in PYTHON_BINS or prog.startswith('python3.'):
            idx = 0
            while idx < len(args) and args[idx].startswith('-') and args[idx] not in ('-c', '-'):
                idx += 1
            if idx < len(args) and Path(args[idx]).name == 'myself.py':
                sub_idx = idx + 1
                while sub_idx < len(args) and args[sub_idx].startswith('-'):
                    sub_idx += 2 if args[sub_idx] == '--root' else 1
                if sub_idx < len(args) and args[sub_idx] == 'llm':
                    return False
        from ..filesystem import code_root
        bodies = [b for b, _ in seg.heredocs] + args
        here = _resolve_path(cwd or '.', '')
        in_bank = bool(root) and (here == root or here.startswith(root + '/'))
        c_root = _resolve_path(str(code_root()), '')
        in_code = bool(c_root) and (here == c_root or here.startswith(c_root + '/'))
        names = [str(Path(root) / rel) for rel in PROTECTED_RULE_FILES] + [str(Path(c_root) / rel) for rel in PROTECTED_CODE_FILES]
        if in_bank:
            names.extend(PROTECTED_RULE_FILES)
        if in_code:
            names.extend(PROTECTED_CODE_FILES)
        return any(INLINE_WRITE_RE.search(b) and any(n in b for n in names) for b in bodies)
    return False


def _eval_gcloud(tokens: list[str]) -> PreToolDecision:
    words = [t for t in tokens[1:] if not t.startswith('-')]
    if words and words[0] in ('alpha', 'beta'):
        words = words[1:]
    if not words or words[0] in GCLOUD_FREE_GROUPS:
        return PreToolDecision(False)
    verb = next((w for w in words[1:4] if w in GCLOUD_PAID_VERBS), None)
    if verb:
        return PreToolDecision(True, f'`gcloud {" ".join(words[:3])}` creates/starts paid cloud resources; explicit per-batch approval is required.', 'paid-resource')
    return PreToolDecision(False)


def _update_safe_tmp_vars(seg: ShellSegment, cwd: str, safe_vars: dict[str, str]) -> None:
    """Track local variable assignments to safe `/tmp`/`/var/tmp` paths within the same command."""
    toks = seg.tokens
    if not toks:
        return
    idx = 0
    if Path(toks[0]).name in _ASSIGN_PREFIX_CMDS:
        idx = 1
        while idx < len(toks) and toks[idx].startswith('-'):
            idx += 1
        if idx >= len(toks):
            return
    elif not ENV_ASSIGN_RE.match(toks[0]):
        return

    assign_toks = toks[idx:]
    if not all(ENV_ASSIGN_RE.match(t) for t in assign_toks):
        return
    for tok in assign_toks:
        var_name, _, raw_val = tok.partition('=')
        if _is_safe_tmp_path(raw_val, cwd, safe_vars):
            expanded = _expand_safe_vars(raw_val.strip(), safe_vars)
            if expanded is not None:
                safe_vars[var_name] = expanded
                continue
        safe_vars.pop(var_name, None)


_LITERAL_HEAD_RE = re.compile(r'^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$')


def _update_literal_vars(seg: ShellSegment, literal_vars: dict[str, str]) -> None:
    """Track `NAME=constant` so a later unquoted `$NAME args` is judged by its word-split value."""
    if not seg.tokens or not all(ENV_ASSIGN_RE.match(t) for t in seg.tokens):
        return
    for tok in seg.tokens:
        name, _, value = tok.partition('=')
        if value.split() and not re.search(r'[$`*?\[]', value):
            literal_vars[name] = value
        else:
            literal_vars.pop(name, None)


# The scanner flattens subshells, substitutions and pipelines, where `cd` does not persist.
_CD_SCOPE_RE = re.compile(r'[(`]|\bcd\b[^;&|\n]*\|(?!\|)')


def _cd_target(args: list[str], cwd: str, known_vars: dict[str, str]) -> str:
    """New cwd after `cd`; `/` (never a safe tmp base) when the target cannot be resolved."""
    if len(args) != 1 or not cwd:
        return '/'
    target = _expand_safe_vars(args[0], known_vars)
    if not target or target.startswith(('~', '-')) or any(ch in target for ch in '*?[$`'):
        return '/'
    return os.path.normpath(os.path.join(cwd, target))


def _eval_segment(seg: ShellSegment, cwd: str, depth: int, safe_vars: dict[str, str] | None = None) -> PreToolDecision:
    for redir in seg.redirect_targets:
        if SENSITIVE_REDIR_RE.match(redir):
            return PreToolDecision(True, f'Output redirection to a sensitive path (`{redir}`).', 'redirect-sensitive')

    if not seg.tokens:
        return PreToolDecision(False)

    tokens, prefix_reason = _unwrap_prefix(seg.tokens)
    if prefix_reason:
        return PreToolDecision(True, prefix_reason, 'privilege-escalation')
    if not tokens:
        return PreToolDecision(False)

    head = tokens[0]
    if DYNAMIC_CMD_RE.match(head):
        return PreToolDecision(True, f'Dynamic command execution via shell expansion (`{head}`).', 'dynamic-command')

    prog = Path(head).name
    if prog == 'gerrit_cl.py':
        if '--apply' in tokens[1:]:
            return PreToolDecision(True, 'Gerrit write operation (`gerrit_cl.py --apply`) mutates external CL state.', 'gerrit-apply')
        return PreToolDecision(False)
    if prog in PYTHON_BINS or prog.startswith('python3.') or prog.startswith('python2.'):
        return _eval_python(tokens, seg.heredocs, cwd, depth)
    if prog in NODE_BINS:
        return _eval_node(tokens, seg.heredocs)
    if prog in SHELL_WRAPPERS or prog == 'eval':
        return _eval_shell_wrapper(tokens, seg.heredocs, cwd, depth)
    if prog in ('perl', 'ruby'):
        args = tokens[1:]
        for idx, tok in enumerate(args):
            if tok == '-e' and idx + 1 < len(args):
                res = _check_inline_code(prog, args[idx + 1])
                if res:
                    return res
        return PreToolDecision(False)

    if prog in ('dexdump', 'baksmali', 'apktool', 'jadx'):
        return PreToolDecision(
            True,
            f'Invoking `{prog}` directly produces bloated raw disassembly or triggers safety filters; use a clean structural inspection tool when available or get user confirmation.',
            'raw-disassembly',
        )
    if prog == 'javap' and any(a in ('-c', '-v', '-verbose') for a in tokens[1:]):
        return PreToolDecision(
            True,
            'Invoking `javap -c/-v` directly produces bloated bytecode dumps; use a clean structural inspection tool when available or get user confirmation.',
            'raw-disassembly',
        )
    if prog == 'objdump' and any(a in ('-d', '-D', '--disassemble', '--disassemble-all') for a in tokens[1:]):
        return PreToolDecision(
            True,
            'Invoking `objdump -d` directly produces raw disassembly that bloats context.',
            'raw-disassembly',
        )

    if prog == 'git':
        return _eval_git(tokens)
    if prog == 'gcloud':
        return _eval_gcloud(tokens)
    if prog == 'gh':
        return _eval_gh(tokens)
    if prog == 'curl':
        return _eval_curl(tokens)
    if prog == 'wget':
        return _eval_wget(tokens)
    if prog in ('http', 'https', 'xh'):
        for tok in tokens[1:]:
            if not tok.startswith('-') and tok.upper() in ('POST', 'PUT', 'PATCH', 'DELETE'):
                return PreToolDecision(True, f'`{prog} {tok.upper()}` sends an HTTP mutation.', 'http-mutation')
        return PreToolDecision(False)
    if prog in REMOTE_TOOLS:
        if any(a in ('-V', '--version', '-h', '--help') for a in tokens[1:]) and len(tokens) == 2:
            return PreToolDecision(False)
        return PreToolDecision(True, f'`{prog}` opens a session or transfers data to a remote host.', 'remote-access')
    if prog == 'rsync':
        return _eval_rsync(tokens, cwd, safe_vars)
    if prog == 'agent-browser':
        return _eval_agent_browser(tokens)
    if prog == 'rm':
        return _eval_rm(tokens, cwd, safe_vars)
    if prog == 'find':
        f_args = tokens[1:]
        if '-delete' in f_args:
            return PreToolDecision(True, '`find -delete` deletes files in bulk.', 'find-delete')
        find_roots = []
        for fa in f_args:
            if fa.startswith('-') or fa in ('(', ')', '!'):
                break
            find_roots.append(fa)
        placeholder = (
            f"{find_roots[0].rstrip('/')}/item"
            if len(find_roots) == 1 and _is_safe_tmp_path(find_roots[0], cwd, safe_vars)
            else (find_roots[0] if find_roots else '.')
        )
        idx = 0
        while idx < len(f_args):
            if f_args[idx] in ('-exec', '-execdir', '-ok', '-okdir'):
                end = idx + 1
                while end < len(f_args) and f_args[end] not in (';', '+'):
                    end += 1
                sub_tokens = [placeholder if '{}' in t else t for t in f_args[idx + 1:end]]
                if sub_tokens:
                    res = _eval_segment(ShellSegment(sub_tokens, [], []), cwd, depth + 1, safe_vars)
                    if res.ask:
                        return res
                idx = end + 1
                continue
            idx += 1
        return PreToolDecision(False)

    args = tokens[1:]
    if prog in ('npm', 'pnpm', 'yarn') and any(a in ('publish', 'unpublish', 'deprecate') for a in args):
        return PreToolDecision(True, f'`{prog} publish` publishes a package to an external registry.', 'package-publish')
    if prog == 'twine' and 'upload' in args:
        return PreToolDecision(True, '`twine upload` uploads a package to PyPI/registry.', 'package-publish')
    if prog == 'cargo' and 'publish' in args:
        return PreToolDecision(True, '`cargo publish` publishes a crate to a registry.', 'package-publish')
    if prog in ('docker', 'podman') and any(a in ('push', 'login') for a in args):
        return PreToolDecision(True, f'`{prog}` interacts with an external container registry.', 'container-registry')
    if prog in ('firebase', 'vercel', 'wrangler', 'fly', 'flyctl', 'netlify', 'heroku'):
        if any(a in ('deploy', 'publish', 'destroy', 'delete', 'rollback') for a in args):
            return PreToolDecision(True, f'`{prog}` deploys or modifies an external service.', 'cloud-deploy')
    if prog in ('terraform', 'tofu', 'pulumi') and any(a in ('apply', 'destroy') for a in args):
        return PreToolDecision(True, f'`{prog}` modifies remote infrastructure.', 'infra-apply')
    if prog in ('kubectl', 'helm') and any(a in ('apply', 'delete', 'patch', 'replace', 'create', 'upgrade', 'uninstall', 'rollback') for a in args):
        return PreToolDecision(True, f'`{prog}` modifies Kubernetes cluster state.', 'k8s-mutate')
    if prog == 'systemctl' and any(a in ('start', 'stop', 'restart', 'reload', 'enable', 'disable', 'mask', 'unmask', 'kill', 'daemon-reload') for a in args):
        return PreToolDecision(True, '`systemctl` modifies system daemon/service state.', 'systemctl-mutate')
    if prog in ('mkfs', 'fdisk', 'parted', 'wipefs', 'shred', 'reboot', 'shutdown', 'poweroff') or prog.startswith('mkfs.'):
        return PreToolDecision(True, f'Destructive system command (`{prog}`).', 'system-destructive')
    if prog == 'dd' and any(a.startswith('of=/dev/') for a in args):
        return PreToolDecision(True, '`dd` writes directly to a block device.', 'system-destructive')

    return PreToolDecision(False)


def evaluate_shell_command(command: str, *, cwd: str = '', _depth: int = 0) -> PreToolDecision:
    if _depth > 6:
        return PreToolDecision(True, 'Command wrapper nesting depth exceeded (fail-closed).', 'recursion-limit')
    if not isinstance(command, str):
        return PreToolDecision(True, 'Invalid shell command argument (fail-closed).', 'invalid-command')
    if not command.strip():
        return PreToolDecision(False)

    segments, parse_err = scan_shell(command)
    if parse_err:
        return PreToolDecision(True, 'Incomplete or unparseable shell command syntax (fail-closed).', 'shell-parse-error')

    safe_vars: dict[str, str] = {}
    literal_vars: dict[str, str] = {}
    track_cd = not _CD_SCOPE_RE.search(command)
    for seg in segments:
        if _segment_writes_rule_file(seg, cwd):
            return _rule_file_ask(' '.join(seg.tokens[:3]))
        _update_safe_tmp_vars(seg, cwd, safe_vars)
        _update_literal_vars(seg, literal_vars)
        head = _LITERAL_HEAD_RE.match(seg.tokens[0]) if seg.tokens else None
        value = literal_vars.get(head.group(1) or head.group(2)) if head else None
        if value is not None:
            seg = ShellSegment(value.split() + seg.tokens[1:], seg.heredocs, seg.redirect_targets)
        dec = _eval_segment(seg, cwd, _depth, safe_vars)
        if dec.ask:
            return dec
        if seg.tokens and seg.tokens[0] == 'cd':
            cwd = _cd_target(seg.tokens[1:], cwd, {**literal_vars, **safe_vars}) if track_cd else '/'
    return PreToolDecision(False)


def evaluate_tool_call(tool_name: str, tool_input: dict | None, *, cwd: str = '', root: str = '') -> PreToolDecision:
    """Evaluate a tool call during the PreToolUse phase."""
    from ..filesystem import code_root
    resolved_root = _resolve_path(root, '') if root else ''
    protected_paths = [str(Path(resolved_root) / rel) for rel in PROTECTED_RULE_FILES] if resolved_root else []
    if resolved_root:
        c_root = _resolve_path(str(code_root()), '')
        protected_paths.extend(str(Path(c_root) / rel) for rel in PROTECTED_CODE_FILES)
    protected = frozenset(protected_paths)
    token = _PROTECTED.set((protected, resolved_root))
    try:
        return _evaluate_tool_call(tool_name, tool_input, cwd=cwd)
    finally:
        _PROTECTED.reset(token)


def _evaluate_tool_call(tool_name: str, tool_input: dict | None, *, cwd: str = '') -> PreToolDecision:
    name = (tool_name or '').strip()
    args = tool_input if isinstance(tool_input, dict) else None

    if name in SHELL_TOOLS:
        if args is None:
            return PreToolDecision(True, f'Input payload for `{name}` is not an object (fail-closed).', 'invalid-input')
        raw_cmd = args.get('CommandLine')
        if raw_cmd is None:
            raw_cmd = args.get('command')
        if raw_cmd is None:
            raw_cmd = args.get('cmd')
        if isinstance(raw_cmd, list):
            if not raw_cmd:
                return PreToolDecision(True, f'Argument list for `{name}` is empty (fail-closed).', 'invalid-command')
            raw_cmd = ' '.join(str(x) for x in raw_cmd)
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            return PreToolDecision(True, f'Command in `{name}` is empty or invalid (fail-closed).', 'invalid-command')
        return evaluate_shell_command(raw_cmd, cwd=cwd)

    if name in EDIT_FILE_TOOLS:
        return _eval_edit_tool(args, cwd)

    if name in BROWSER_MUTATION_TOOLS:
        return PreToolDecision(True, f'Browser tool `{name}` can trigger interactive/mutating actions.', 'browser-tool')

    if name in BROWSER_READONLY_TOOLS:
        return PreToolDecision(False)

    if name == 'webview_browser':
        if args is None:
            return PreToolDecision(True, 'Invalid `webview_browser` payload (fail-closed).', 'browser-tool')
        script = args.get('Script') if 'Script' in args else args.get('script')
        if script is not None:
            if not isinstance(script, str):
                return PreToolDecision(True, 'Invalid `webview_browser` script (fail-closed).', 'browser-tool')
            if PLAYWRIGHT_MUTATE_RE.search(script):
                return PreToolDecision(True, '`webview_browser` script contains browser mutation/submit actions.', 'browser-tool')
        return PreToolDecision(False)

    low = name.lower()
    if low.startswith('mcp__') and ('browser' in low or 'playwright' in low):
        action = low.rsplit('__', 1)[-1]
        if any(action == s or action.endswith('_' + s) for s in MCP_BROWSER_READONLY_SUFFIXES):
            return PreToolDecision(False)
        if any(action == s or action.endswith('_' + s) for s in MCP_BROWSER_MUTATION_SUFFIXES):
            return PreToolDecision(True, f'MCP browser tool `{name}` can mutate the page.', 'browser-mcp')
        return PreToolDecision(True, f'MCP browser tool `{name}` is not on the read-only allowlist (fail-closed).', 'browser-mcp')

    if not name:
        return PreToolDecision(True, 'Unknown PreToolUse tool name (fail-closed).', 'unknown-tool')

    return PreToolDecision(False)
