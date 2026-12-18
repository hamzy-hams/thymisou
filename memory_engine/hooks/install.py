"""Installer, doctor, and calibration report for cross-agent hooks (Memory Protocol v3).

Subcommands:
  myself.py hooks install   [--agent claude|codex|agy|all] [--dry-run]
  myself.py hooks uninstall [--agent claude|codex|agy|all] [--dry-run]
  myself.py hooks status    [--agent claude|codex|agy|all] [--json]
  myself.py hooks doctor    [--agent claude|codex|agy|all] [--json]
  myself.py hooks report    [--days 7] [--json]
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from . import AGENTS, PROTOCOL_VERSION
from . import runner
from .state import ERROR_WINDOW_DAYS, error_health, read_log, state_dir
from ..argparse_help import HelpfulArgumentParser
from ..brand import PUBLIC_PACKAGE, cli_prog, entry_command_parts, env_get
from ..filesystem import bank_root, code_root

BRIDGE_START = '<!-- myself-bridge:v3'
BRIDGE_RE = re.compile(r'\n*<!-- myself-bridge:v3.*?<!-- /myself-bridge -->\n*', re.DOTALL)
HOOK_MARKER = 'myself.py hook '
AGY_KEY = 'myself-memory'
MCP_SERVER_KEY = PUBLIC_PACKAGE
CURSOR_RULE_NAME = f'{PUBLIC_PACKAGE}.mdc'
BACKUP_REL = Path('sources/maintenance/20261030-agent-hooks/original')

ORCH_OLD_1 = '(`claude -p "<instruksi dan konteks>" ...`)'
ORCH_NEW_1 = '(`MYSELF_SESSION_ROLE=child MYSELF_PARENT=agy:orchestrator claude -p "<instruksi dan konteks>" ...`)'
ORCH_OLD_2 = 'via `claude -p "..."`.'
ORCH_NEW_2 = 'via `MYSELF_SESSION_ROLE=child MYSELF_PARENT=agy:orchestrator claude -p "..."`.'


def _home(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home)
    return Path(env_get('HOOKS_HOME') or Path.home())


def _backup_dir(root: Path) -> Path:
    override = env_get('HOOKS_BACKUP_DIR')
    return Path(override) if override else (root / BACKUP_REL)


def render_bridge(root: Path, *, c_root: Path | None = None) -> str:
    template = (Path(__file__).with_name('bridge.md')).read_text()
    resolved_code = (c_root or code_root()).resolve()
    return template.format(root=root.resolve(), code=resolved_code).strip() + '\n'


def render_mcp_bridge(root: Path, *, cursor_mdc: bool = False) -> str:
    body = (
        f'{BRIDGE_START} mode=mcp -->\n'
        f'## Shared Memory Bank (`{PUBLIC_PACKAGE}` MCP)\n\n'
        f'Memory bank root: `{root.resolve()}`.\n'
        f'Use the `{MCP_SERVER_KEY}` MCP server tools for persistent memory across sessions:\n'
        '- Call `memory_context` at session start or when switching topics/projects.\n'
        '- Call `memory_search` and `memory_read` before revising existing records (to obtain `expected_digest`).\n'
        '- Call `memory_remember` for durable facts/decisions and `memory_revise` / `memory_retract` for updates.\n'
        '- Do not edit `facts/`, `projects/`, `episodes/`, or `views/` directly on disk.\n'
        '- Call `llm_ask` when offloading large documents or multi-file analysis.\n'
        '<!-- /myself-bridge -->\n'
    )
    if cursor_mdc:
        return (
            '---\n'
            f'description: Shared persistent memory bank ({PUBLIC_PACKAGE} MCP)\n'
            'alwaysApply: true\n'
            '---\n\n'
            + body
        )
    return body


def _entry_command(root: Path, event: str, agent: str, part: str | None = None, *, c_root: Path | None = None) -> str:
    parts = entry_command_parts(c_root)
    prefix = ' '.join(shlex.quote(p) for p in parts)
    bank = shlex.quote(str(root.resolve()))
    cmd = f'{prefix} --root {bank} hook {event} --agent {agent}'
    if part:
        cmd += f' --part {part}'
    return cmd


def _mcp_server_entry(root: Path, *, c_root: Path | None = None) -> dict:
    parts = entry_command_parts(c_root)
    return {
        'command': parts[0],
        'args': [*parts[1:], '--root', str(root.resolve()), 'mcp'],
    }


def _load_json_dict(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_our_hook_command(cmd: str) -> bool:
    if HOOK_MARKER in cmd:
        return True
    if ' hook ' not in cmd:
        return False
    return any(tok in cmd for tok in ('myself.py', 'tymis.py', 'tymis ', 'thymisou '))


def _is_myself_hook_group(group: dict) -> bool:
    if not isinstance(group, dict):
        return False
    if isinstance(group.get('command'), str) and _is_our_hook_command(group['command']):
        return True
    for item in group.get('hooks') or []:
        if isinstance(item, dict) and _is_our_hook_command(str(item.get('command', ''))):
            return True
    return False


def _backup_once(src: Path, backup_dir: Path, name: str, dry_run: bool = False):
    manifest_path = backup_dir / 'manifest.json'
    manifest = {}
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text())
        except ValueError:
            manifest = {}
    if name in manifest:
        return
    if dry_run:
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    if src.is_file():
        shutil.copy2(src, backup_dir / name)
        manifest[name] = {'existed': True, 'path': str(src)}
    else:
        manifest[name] = {'existed': False, 'path': str(src)}
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + '\n')


def _write_text(path: Path, content: str, dry_run: bool = False) -> bool:
    current = path.read_text() if path.is_file() else None
    if current == content:
        return False
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return True


def _upsert_bridge(text: str, bridge: str) -> str:
    clean = BRIDGE_RE.sub('\n', text or '').rstrip()
    if not clean:
        return bridge
    return clean + '\n\n' + bridge


def _remove_bridge(text: str) -> str:
    if not text:
        return ''
    cleaned = BRIDGE_RE.sub('\n', text).rstrip()
    return (cleaned + '\n') if cleaned else ''


# ----------------------------------------------------------- per-agent install

CLAUDE_PRE_TOOL_MATCHER = 'Bash|Read|Edit|Write|MultiEdit|NotebookEdit|mcp__.*browser.*|mcp__playwright.*'
CODEX_PRE_TOOL_MATCHER = 'Bash|exec_command|shell_command|apply_patch'
AGY_PRE_TOOL_MATCHER = ('run_command|read_file|view_file|edit_file|write_file|webview_browser|browser_.*|open_browser_url'
                        '|execute_browser_javascript|click_browser_pixel')
GEMINI_PRE_TOOL_MATCHER = 'run_shell_command|read_file|write_file|replace|edit_file|.*browser.*'


def _claude_codex_hook_groups(root: Path, agent: str, *, c_root: Path | None = None):
    matcher = 'startup|resume|clear|compact' if agent == 'claude' else 'startup|resume|clear|compact|fork'
    session_group = {
        'matcher': matcher,
        'hooks': [
            {'type': 'command', 'command': _entry_command(root, 'session-start', agent, 'core', c_root=c_root), 'timeout': 10},
            {'type': 'command', 'command': _entry_command(root, 'session-start', agent, 'protocol', c_root=c_root), 'timeout': 10},
        ],
    }
    prompt_group = {
        'hooks': [
            {'type': 'command', 'command': _entry_command(root, 'prompt', agent, c_root=c_root), 'timeout': 10},
        ],
    }
    return session_group, prompt_group


def _claude_codex_pre_tool_group(root: Path, agent: str, *, c_root: Path | None = None) -> dict:
    matcher = CLAUDE_PRE_TOOL_MATCHER if agent == 'claude' else CODEX_PRE_TOOL_MATCHER
    return {
        'matcher': matcher,
        'hooks': [
            {'type': 'command', 'command': _entry_command(root, 'pre-tool-use', agent, c_root=c_root), 'timeout': 10},
        ],
    }


def _claude_subagent_hook_group(root: Path, *, c_root: Path | None = None) -> dict:
    return {
        'hooks': [
            {'type': 'command', 'command': _entry_command(root, 'subagent-start', 'claude', c_root=c_root), 'timeout': 10},
        ],
    }


def _claude_post_tool_group(root: Path, *, c_root: Path | None = None) -> dict:
    return {
        'matcher': 'Bash',
        'hooks': [
            {'type': 'command', 'command': _entry_command(root, 'post-tool-use', 'claude', c_root=c_root), 'timeout': 10},
        ],
    }


def _claude_stop_hook_group(root: Path, *, c_root: Path | None = None) -> dict:
    return {
        'hooks': [
            {'type': 'command', 'command': _entry_command(root, 'stop', 'claude', c_root=c_root), 'timeout': 10},
        ],
    }


def _install_json_hooks(root: Path, agent: str, hooks_path: Path, event_groups: dict[str, list[dict]]) -> tuple[dict, Path]:
    data = _load_json_dict(hooks_path)
    hooks = data.get('hooks')
    if not isinstance(hooks, dict):
        hooks = {}
        data['hooks'] = hooks
    for ev, groups in event_groups.items():
        existing = hooks.get(ev) if isinstance(hooks.get(ev), list) else []
        hooks[ev] = [g for g in existing if not _is_myself_hook_group(g)] + groups
    return data, hooks_path


def _install_claude(root: Path, home: Path, backup_dir: Path, dry_run: bool, *, c_root: Path | None = None) -> dict:
    settings_path = home / '.claude/settings.json'
    bridge_path = home / '.claude/CLAUDE.md'
    _backup_once(settings_path, backup_dir, 'claude-settings.json', dry_run)
    _backup_once(bridge_path, backup_dir, 'claude-CLAUDE.md', dry_run)

    s_group, p_group = _claude_codex_hook_groups(root, 'claude', c_root=c_root)
    pre_group = _claude_codex_pre_tool_group(root, 'claude', c_root=c_root)
    stop_group = _claude_stop_hook_group(root, c_root=c_root)
    data, _ = _install_json_hooks(root, 'claude', settings_path, {
        'SessionStart': [s_group],
        'SubagentStart': [_claude_subagent_hook_group(root, c_root=c_root)],
        'UserPromptSubmit': [p_group],
        'PreToolUse': [pre_group],
        'PostToolUse': [_claude_post_tool_group(root, c_root=c_root)],
        'Stop': [stop_group],
    })
    new_settings = json.dumps(data, indent=2, ensure_ascii=False) + '\n'

    existing_md = bridge_path.read_text() if bridge_path.is_file() else ''
    new_md = _upsert_bridge(existing_md, render_bridge(root, c_root=c_root))
    c1 = _write_text(settings_path, new_settings, dry_run)
    c2 = _write_text(bridge_path, new_md, dry_run)
    return {'agent': 'claude', 'changed': c1 or c2, 'files': [str(settings_path), str(bridge_path)]}


def _install_codex(root: Path, home: Path, backup_dir: Path, dry_run: bool, *, c_root: Path | None = None) -> dict:
    hooks_path = home / '.codex/hooks.json'
    bridge_path = home / '.codex/AGENTS.md'
    _backup_once(hooks_path, backup_dir, 'codex-hooks.json', dry_run)
    _backup_once(bridge_path, backup_dir, 'codex-AGENTS.md', dry_run)

    s_group, p_group = _claude_codex_hook_groups(root, 'codex', c_root=c_root)
    pre_group = _claude_codex_pre_tool_group(root, 'codex', c_root=c_root)
    data, _ = _install_json_hooks(root, 'codex', hooks_path, {
        'SessionStart': [s_group],
        'UserPromptSubmit': [p_group],
        'PreToolUse': [pre_group],
    })
    new_hooks = json.dumps(data, indent=2, ensure_ascii=False) + '\n'

    # Codex bridge is fully replaced with the uniform template (old contents saved in backup).
    new_md = render_bridge(root, c_root=c_root)
    c1 = _write_text(hooks_path, new_hooks, dry_run)
    c2 = _write_text(bridge_path, new_md, dry_run)
    return {'agent': 'codex', 'changed': c1 or c2, 'files': [str(hooks_path), str(bridge_path)],
            'note': 'Open `codex` once in a terminal to approve hook trust if hooks.json changed.'}


def _install_agy(root: Path, home: Path, backup_dir: Path, dry_run: bool, *, c_root: Path | None = None) -> dict:
    hooks_path = home / '.gemini/config/hooks.json'
    bridge_path = home / 'GEMINI.md'
    _backup_once(hooks_path, backup_dir, 'agy-hooks.json', dry_run)
    _backup_once(bridge_path, backup_dir, 'agy-GEMINI.md', dry_run)

    data = _load_json_dict(hooks_path)
    data[AGY_KEY] = {
        'enabled': True,
        'SessionStart': [
            {'type': 'command', 'command': _entry_command(root, 'session-start', 'agy', c_root=c_root), 'timeout': 10},
        ],
        'PreInvocation': [
            {'type': 'command', 'command': _entry_command(root, 'prompt', 'agy', c_root=c_root), 'timeout': 10},
        ],
        'PreToolUse': [
            {
                'matcher': AGY_PRE_TOOL_MATCHER,
                'hooks': [
                    {'type': 'command', 'command': _entry_command(root, 'pre-tool-use', 'agy', c_root=c_root), 'timeout': 10},
                ],
            },
        ],
    }
    new_hooks = json.dumps(data, indent=2, ensure_ascii=False) + '\n'

    existing_md = bridge_path.read_text() if bridge_path.is_file() else ''
    updated_md = existing_md
    if ORCH_OLD_1 in updated_md:
        updated_md = updated_md.replace(ORCH_OLD_1, ORCH_NEW_1)
    if ORCH_OLD_2 in updated_md:
        updated_md = updated_md.replace(ORCH_OLD_2, ORCH_NEW_2)
    new_md = _upsert_bridge(updated_md, render_bridge(root, c_root=c_root))
    c1 = _write_text(hooks_path, new_hooks, dry_run)
    c2 = _write_text(bridge_path, new_md, dry_run)
    return {'agent': 'agy', 'changed': c1 or c2, 'files': [str(hooks_path), str(bridge_path)]}


def _install_gemini(root: Path, home: Path, backup_dir: Path, dry_run: bool, *, c_root: Path | None = None) -> dict:
    settings_path = home / '.gemini/settings.json'
    bridge_path = home / '.gemini/GEMINI.md'
    _backup_once(settings_path, backup_dir, 'gemini-settings.json', dry_run)
    _backup_once(bridge_path, backup_dir, 'gemini-GEMINI.md', dry_run)

    session_group = {
        'matcher': 'startup|resume|clear',
        'hooks': [
            {'name': f'{PUBLIC_PACKAGE}-session-start', 'type': 'command',
             'command': _entry_command(root, 'session-start', 'gemini', c_root=c_root), 'timeout': 10000},
        ],
    }
    prompt_group = {
        'matcher': '*',
        'hooks': [
            {'name': f'{PUBLIC_PACKAGE}-before-agent', 'type': 'command',
             'command': _entry_command(root, 'prompt', 'gemini', c_root=c_root), 'timeout': 10000},
        ],
    }
    tool_group = {
        'matcher': GEMINI_PRE_TOOL_MATCHER,
        'hooks': [
            {'name': f'{PUBLIC_PACKAGE}-before-tool', 'type': 'command',
             'command': _entry_command(root, 'pre-tool-use', 'gemini', c_root=c_root), 'timeout': 10000},
        ],
    }
    data, _ = _install_json_hooks(root, 'gemini', settings_path, {
        'SessionStart': [session_group],
        'BeforeAgent': [prompt_group],
        'BeforeTool': [tool_group],
    })
    new_settings = json.dumps(data, indent=2, ensure_ascii=False) + '\n'
    existing_md = bridge_path.read_text() if bridge_path.is_file() else ''
    new_md = _upsert_bridge(existing_md, render_bridge(root, c_root=c_root))
    c1 = _write_text(settings_path, new_settings, dry_run)
    c2 = _write_text(bridge_path, new_md, dry_run)
    return {'agent': 'gemini', 'changed': c1 or c2, 'files': [str(settings_path), str(bridge_path)]}


def _install_mcp_config(mcp_path: Path, root: Path, *, c_root: Path | None = None, dry_run: bool = False) -> bool:
    data = _load_json_dict(mcp_path)
    servers = data.get('mcpServers')
    if not isinstance(servers, dict):
        servers = {}
        data['mcpServers'] = servers
    servers[MCP_SERVER_KEY] = _mcp_server_entry(root, c_root=c_root)
    return _write_text(mcp_path, json.dumps(data, indent=2, ensure_ascii=False) + '\n', dry_run)


def _uninstall_mcp_config(mcp_path: Path, dry_run: bool) -> bool:
    if not mcp_path.is_file():
        return False
    data = _load_json_dict(mcp_path)
    servers = data.get('mcpServers')
    if not isinstance(servers, dict) or MCP_SERVER_KEY not in servers:
        return False
    servers.pop(MCP_SERVER_KEY, None)
    return _write_text(mcp_path, json.dumps(data, indent=2, ensure_ascii=False) + '\n', dry_run)


def _install_cursor(root: Path, home: Path, backup_dir: Path, dry_run: bool, *, c_root: Path | None = None) -> dict:
    mcp_path = home / '.cursor/mcp.json'
    hooks_path = home / '.cursor/hooks.json'
    rule_path = home / '.cursor/rules' / CURSOR_RULE_NAME
    _backup_once(mcp_path, backup_dir, 'cursor-mcp.json', dry_run)
    _backup_once(hooks_path, backup_dir, 'cursor-hooks.json', dry_run)
    _backup_once(rule_path, backup_dir, f'cursor-{CURSOR_RULE_NAME}', dry_run)

    c1 = _install_mcp_config(mcp_path, root, c_root=c_root, dry_run=dry_run)

    hdata = _load_json_dict(hooks_path)
    hdata.setdefault('version', 1)
    hooks = hdata.get('hooks')
    if not isinstance(hooks, dict):
        hooks = {}
        hdata['hooks'] = hooks
    existing = hooks.get('beforeShellExecution') if isinstance(hooks.get('beforeShellExecution'), list) else []
    cleaned = [item for item in existing if not _is_myself_hook_group(item)]
    cleaned.append({
        'command': _entry_command(root, 'pre-tool-use', 'cursor', c_root=c_root),
        'timeout': 10,
        'failClosed': True,
    })
    hooks['beforeShellExecution'] = cleaned
    c2 = _write_text(hooks_path, json.dumps(hdata, indent=2, ensure_ascii=False) + '\n', dry_run)
    c3 = _write_text(rule_path, render_mcp_bridge(root, cursor_mdc=True), dry_run)
    return {'agent': 'cursor', 'changed': c1 or c2 or c3, 'files': [str(mcp_path), str(hooks_path), str(rule_path)]}


def _install_windsurf(root: Path, home: Path, backup_dir: Path, dry_run: bool, *, c_root: Path | None = None) -> dict:
    mcp_path = home / '.codeium/windsurf/mcp_config.json'
    rules_path = home / '.codeium/windsurf/memories/global_rules.md'
    _backup_once(mcp_path, backup_dir, 'windsurf-mcp_config.json', dry_run)
    _backup_once(rules_path, backup_dir, 'windsurf-global_rules.md', dry_run)

    c1 = _install_mcp_config(mcp_path, root, c_root=c_root, dry_run=dry_run)
    existing_md = rules_path.read_text() if rules_path.is_file() else ''
    new_md = _upsert_bridge(existing_md, render_mcp_bridge(root, cursor_mdc=False))
    c2 = _write_text(rules_path, new_md, dry_run)
    return {'agent': 'windsurf', 'changed': c1 or c2, 'files': [str(mcp_path), str(rules_path)]}


def _uninstall_json_hooks(hooks_path: Path, events: tuple[str, ...], dry_run: bool) -> bool:
    if not hooks_path.is_file():
        return False
    data = _load_json_dict(hooks_path)
    hooks = data.get('hooks')
    if not isinstance(hooks, dict):
        return False
    for ev in events:
        if isinstance(hooks.get(ev), list):
            hooks[ev] = [g for g in hooks[ev] if not _is_myself_hook_group(g)]
            if not hooks[ev]:
                hooks.pop(ev, None)
    return _write_text(hooks_path, json.dumps(data, indent=2, ensure_ascii=False) + '\n', dry_run)


def _uninstall_agent(agent: str, root: Path, home: Path, backup_dir: Path, dry_run: bool) -> dict:
    manifest = _load_json_dict(backup_dir / 'manifest.json')
    changed = False
    files = []

    if agent == 'claude':
        settings_path = home / '.claude/settings.json'
        bridge_path = home / '.claude/CLAUDE.md'
        files = [str(settings_path), str(bridge_path)]
        changed |= _uninstall_json_hooks(settings_path, ('SessionStart', 'SubagentStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'), dry_run)
        if bridge_path.is_file():
            changed |= _write_text(bridge_path, _remove_bridge(bridge_path.read_text()), dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'claude-settings.json', settings_path, dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'claude-CLAUDE.md', bridge_path, dry_run)

    elif agent == 'codex':
        hooks_path = home / '.codex/hooks.json'
        bridge_path = home / '.codex/AGENTS.md'
        files = [str(hooks_path), str(bridge_path)]
        changed |= _uninstall_json_hooks(hooks_path, ('SessionStart', 'UserPromptSubmit', 'PreToolUse'), dry_run)
        backup_bridge = backup_dir / 'codex-AGENTS.md'
        if backup_bridge.is_file():
            changed |= _write_text(bridge_path, backup_bridge.read_text(), dry_run)
        elif bridge_path.is_file():
            changed |= _write_text(bridge_path, _remove_bridge(bridge_path.read_text()), dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'codex-hooks.json', hooks_path, dry_run)

    elif agent == 'agy':
        hooks_path = home / '.gemini/config/hooks.json'
        bridge_path = home / 'GEMINI.md'
        files = [str(hooks_path), str(bridge_path)]
        if hooks_path.is_file():
            data = _load_json_dict(hooks_path)
            if AGY_KEY in data:
                data.pop(AGY_KEY, None)
                changed |= _write_text(hooks_path, json.dumps(data, indent=2, ensure_ascii=False) + '\n', dry_run)
        if bridge_path.is_file():
            text = _remove_bridge(bridge_path.read_text())
            text = text.replace(ORCH_NEW_1, ORCH_OLD_1).replace(ORCH_NEW_2, ORCH_OLD_2)
            changed |= _write_text(bridge_path, text, dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'agy-hooks.json', hooks_path, dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'agy-GEMINI.md', bridge_path, dry_run)

    elif agent == 'gemini':
        settings_path = home / '.gemini/settings.json'
        bridge_path = home / '.gemini/GEMINI.md'
        files = [str(settings_path), str(bridge_path)]
        changed |= _uninstall_json_hooks(settings_path, ('SessionStart', 'BeforeAgent', 'BeforeTool'), dry_run)
        if bridge_path.is_file():
            changed |= _write_text(bridge_path, _remove_bridge(bridge_path.read_text()), dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'gemini-settings.json', settings_path, dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'gemini-GEMINI.md', bridge_path, dry_run)

    elif agent == 'cursor':
        mcp_path = home / '.cursor/mcp.json'
        hooks_path = home / '.cursor/hooks.json'
        rule_path = home / '.cursor/rules' / CURSOR_RULE_NAME
        files = [str(mcp_path), str(hooks_path), str(rule_path)]
        changed |= _uninstall_mcp_config(mcp_path, dry_run)
        changed |= _uninstall_json_hooks(hooks_path, ('beforeShellExecution',), dry_run)
        if rule_path.is_file():
            if not dry_run:
                rule_path.unlink()
            changed = True
        _restore_if_matches_backup(backup_dir, manifest, 'cursor-mcp.json', mcp_path, dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'cursor-hooks.json', hooks_path, dry_run)
        _restore_if_matches_backup(backup_dir, manifest, f'cursor-{CURSOR_RULE_NAME}', rule_path, dry_run)

    elif agent == 'windsurf':
        mcp_path = home / '.codeium/windsurf/mcp_config.json'
        rules_path = home / '.codeium/windsurf/memories/global_rules.md'
        files = [str(mcp_path), str(rules_path)]
        changed |= _uninstall_mcp_config(mcp_path, dry_run)
        if rules_path.is_file():
            changed |= _write_text(rules_path, _remove_bridge(rules_path.read_text()), dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'windsurf-mcp_config.json', mcp_path, dry_run)
        _restore_if_matches_backup(backup_dir, manifest, 'windsurf-global_rules.md', rules_path, dry_run)

    return {'agent': agent, 'changed': changed, 'files': files}


def _restore_if_matches_backup(backup_dir: Path, manifest: dict, name: str, target: Path, dry_run: bool):
    if dry_run:
        return
    backup = backup_dir / name
    info = manifest.get(name) or {}
    if info and not info.get('existed') and not backup.is_file():
        if target.is_file():
            if target.suffix == '.json':
                try:
                    data = json.loads(target.read_text())
                except ValueError:
                    return
                if data in ({}, {'hooks': {}}, {'mcpServers': {}}, {'version': 1, 'hooks': {}}):
                    target.unlink()
            elif not target.read_text().strip():
                target.unlink()
        return
    if not backup.is_file() or not target.is_file():
        return
    if target.suffix == '.json':
        try:
            if json.loads(backup.read_text()) == json.loads(target.read_text()):
                shutil.copy2(backup, target)
        except ValueError:
            pass
    else:
        if backup.read_text().strip() == target.read_text().strip():
            shutil.copy2(backup, target)


def _target_agents(arg: str) -> tuple[str, ...]:
    return AGENTS if arg == 'all' else (arg,)


def install_agents(root: Path, agents: tuple[str, ...] = AGENTS, *, home: Path | None = None,
                   dry_run: bool = False, c_root: Path | None = None) -> list[dict]:
    home = _home(home)
    backup_dir = _backup_dir(root)
    results = []
    for agent in agents:
        if agent == 'claude':
            results.append(_install_claude(root, home, backup_dir, dry_run, c_root=c_root))
        elif agent == 'codex':
            results.append(_install_codex(root, home, backup_dir, dry_run, c_root=c_root))
        elif agent == 'agy':
            results.append(_install_agy(root, home, backup_dir, dry_run, c_root=c_root))
        elif agent == 'gemini':
            results.append(_install_gemini(root, home, backup_dir, dry_run, c_root=c_root))
        elif agent == 'cursor':
            results.append(_install_cursor(root, home, backup_dir, dry_run, c_root=c_root))
        elif agent == 'windsurf':
            results.append(_install_windsurf(root, home, backup_dir, dry_run, c_root=c_root))
    return results


def uninstall_agents(root: Path, agents: tuple[str, ...] = AGENTS, *, home: Path | None = None,
                     dry_run: bool = False) -> list[dict]:
    home = _home(home)
    backup_dir = _backup_dir(root)
    return [_uninstall_agent(agent, root, home, backup_dir, dry_run) for agent in agents]


# ------------------------------------------------------- status / doctor / report

def _has_hooks(hp: Path, required_events: tuple[str, ...]) -> bool:
    hooks = _load_json_dict(hp).get('hooks')
    if not isinstance(hooks, dict):
        return False
    return all(any(_is_myself_hook_group(g) for g in (hooks.get(ev) if isinstance(hooks.get(ev), list) else ()))
               for ev in required_events)


def agent_status(root: Path, agent: str, *, home: Path | None = None) -> dict:
    home = _home(home)
    if agent == 'claude':
        hp, bp = home / '.claude/settings.json', home / '.claude/CLAUDE.md'
        hook_ok = _has_hooks(hp, ('SessionStart', 'SubagentStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'Stop'))
    elif agent == 'codex':
        hp, bp = home / '.codex/hooks.json', home / '.codex/AGENTS.md'
        hook_ok = _has_hooks(hp, ('SessionStart', 'UserPromptSubmit', 'PreToolUse'))
    elif agent == 'agy':
        hp, bp = home / '.gemini/config/hooks.json', home / 'GEMINI.md'
        cfg = _load_json_dict(hp).get(AGY_KEY)
        pre_tool = cfg.get('PreToolUse') if isinstance(cfg, dict) else None
        pre_tool_ok = isinstance(pre_tool, list) and any(
            _is_myself_hook_group(g) for g in pre_tool if isinstance(g, dict)
        )
        hook_ok = isinstance(cfg, dict) and bool(
            cfg.get('enabled', True) and cfg.get('SessionStart') and cfg.get('PreInvocation') and pre_tool_ok
        )
    elif agent == 'gemini':
        hp, bp = home / '.gemini/settings.json', home / '.gemini/GEMINI.md'
        hook_ok = _has_hooks(hp, ('SessionStart', 'BeforeAgent', 'BeforeTool'))
    elif agent == 'cursor':
        mp = home / '.cursor/mcp.json'
        hp = home / '.cursor/hooks.json'
        bp = home / '.cursor/rules' / CURSOR_RULE_NAME
        servers = _load_json_dict(mp).get('mcpServers')
        mcp_ok = isinstance(servers, dict) and isinstance(servers.get(MCP_SERVER_KEY), dict)
        hook_ok = mcp_ok and _has_hooks(hp, ('beforeShellExecution',))
    elif agent == 'windsurf':
        hp = home / '.codeium/windsurf/mcp_config.json'
        bp = home / '.codeium/windsurf/memories/global_rules.md'
        servers = _load_json_dict(hp).get('mcpServers')
        hook_ok = isinstance(servers, dict) and isinstance(servers.get(MCP_SERVER_KEY), dict)
    else:
        raise ValueError(f'unknown agent: {agent}')
    bridge_ok = bp.is_file() and BRIDGE_START in bp.read_text(errors='replace')
    return {'agent': agent, 'hooks_installed': hook_ok, 'bridge_installed': bridge_ok,
            'hooks_path': str(hp), 'bridge_path': str(bp)}


def status_report(root: Path, agents: tuple[str, ...] = AGENTS, *, home: Path | None = None) -> dict:
    sdir = state_dir()
    sessions = len(list(sdir.glob('*-*.json'))) if sdir.is_dir() else 0
    recent = read_log(days=7)
    return {
        'protocol_version': PROTOCOL_VERSION,
        'bank_root': str(root.resolve()),
        'state_dir': str(sdir),
        'active_session_files': sessions,
        'decisions_7d': len(recent),
        'agents': [agent_status(root, a, home=home) for a in agents],
    }


def run_doctor(root: Path, agents: tuple[str, ...] = AGENTS, *, home: Path | None = None) -> dict:
    checks = []
    for rel in ('views/boot.md', 'views/child.md', 'AGENTS.md'):
        exists = (root / rel).is_file()
        checks.append({'check': f'file:{rel}', 'ok': exists,
                       'bytes': (root / rel).stat().st_size if exists else 0})
    hooks_doc = code_root() / 'docs/system/hooks.md'
    if not hooks_doc.is_file():
        hooks_doc = root / 'memory/HOOKS.md'
    checks.append({'check': 'file:docs/system/hooks.md', 'ok': hooks_doc.is_file(),
                   'bytes': hooks_doc.stat().st_size if hooks_doc.is_file() else 0})

    # Real log (before state_dir is redirected to doctor's temporary directory).
    log_dir = (home / '.cache' / 'myself' / 'hooks') if (home and not env_get('HOOKS_STATE')) else None
    health = error_health(read_log(days=ERROR_WINDOW_DAYS, directory=log_dir))
    checks.append({'check': 'log:error-rate', 'ok': not health['alert'],
                   **{k: health[k] for k in ('prompts', 'errors', 'error_rate', 'top_error',
                                             'top_error_count', 'ongoing', 'last_error_at')}})

    with tempfile.TemporaryDirectory(prefix='myself-doctor-') as tmp:
        saved_env = {
            k: os.environ.get(k)
            for k in (
                'MYSELF_HOOKS_STATE', 'MYSELF_SESSION_ROLE', 'MYSELF_HOOKS',
                'TYMIS_HOOKS_STATE', 'TYMIS_SESSION_ROLE', 'TYMIS_HOOKS',
            )
        }
        os.environ['MYSELF_HOOKS_STATE'] = tmp
        os.environ['TYMIS_HOOKS_STATE'] = tmp
        for k in ('MYSELF_SESSION_ROLE', 'MYSELF_HOOKS', 'TYMIS_SESSION_ROLE', 'TYMIS_HOOKS'):
            os.environ.pop(k, None)
        try:
            for agent in agents:
                st = agent_status(root, agent, home=home)
                checks.append({'check': f'{agent}:installed',
                               'ok': st['hooks_installed'] and st['bridge_installed'], **st})

                if agent in ('cursor', 'windsurf'):
                    from ..mcp_server import McpServer
                    srv = McpServer(root)
                    init_res = srv.handle_message({
                        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                        'params': {'protocolVersion': '2024-11-05'},
                    }) or {}
                    tools_res = srv.handle_message({
                        'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {},
                    }) or {}
                    tool_names = {t.get('name') for t in ((tools_res.get('result') or {}).get('tools') or [])}
                    mcp_ok = (
                        (init_res.get('result') or {}).get('serverInfo', {}).get('name') == PUBLIC_PACKAGE
                        and {'memory_context', 'memory_search', 'memory_read', 'memory_remember', 'memory_revise'} <= tool_names
                    )
                    checks.append({'check': f'{agent}:mcp', 'ok': mcp_ok, 'tools': len(tool_names)})
                    if agent == 'cursor':
                        sid = f'doc-{agent}'
                        pt_ro = runner.handle('cursor', 'pre-tool-use', json.dumps({
                            'conversation_id': sid, 'command': 'git status', 'cwd': '/tmp',
                        }), root=root)
                        pt_mut = runner.handle('cursor', 'pre-tool-use', json.dumps({
                            'conversation_id': sid, 'command': 'git push origin main', 'cwd': '/tmp',
                        }), root=root)
                        pt_deny = runner.handle('cursor', 'pre-tool-use', json.dumps({
                            'conversation_id': sid,
                            'command': f'tee {root / "facts" / "bad.md"} <<< "hi"',
                            'cwd': str(root),
                        }), root=root)
                        try:
                            cur_ok = (
                                json.loads(pt_ro).get('permission') == 'allow'
                                and json.loads(pt_mut).get('permission') == 'ask'
                                and json.loads(pt_deny).get('permission') == 'deny'
                            )
                        except ValueError:
                            cur_ok = False
                        checks.append({'check': 'cursor:pre-tool-use', 'ok': cur_ok})
                    continue

                # 1. session-start
                sid = f'doc-{agent}'
                if agent in ('claude', 'codex'):
                    inp = json.dumps({'session_id': sid, 'source': 'startup', 'cwd': '/tmp',
                                      'hook_event_name': 'SessionStart'})
                    out_core = runner.handle(agent, 'session-start', inp, root=root, part='core')
                    out_proto = runner.handle(agent, 'session-start', inp, root=root, part='protocol')
                    try:
                        d_core = (json.loads(out_core).get('hookSpecificOutput') or {}).get('additionalContext', '')
                        d_proto = (json.loads(out_proto).get('hookSpecificOutput') or {}).get('additionalContext', '')
                    except ValueError:
                        d_core, d_proto = '', ''
                    ok = ('<myself-session' in d_core and 'part=core' in d_core and len(d_core) <= runner.PART_LIMIT
                          and '<myself-session' in d_proto and 'part=protocol' in d_proto
                          and len(d_proto) <= runner.PART_LIMIT)
                    checks.append({'check': f'{agent}:session-start', 'ok': ok,
                                   'core_chars': len(d_core), 'protocol_chars': len(d_proto)})
                elif agent == 'gemini':
                    inp = json.dumps({'session_id': sid, 'source': 'startup', 'cwd': '/tmp',
                                      'hook_event_name': 'SessionStart'})
                    out = runner.handle('gemini', 'session-start', inp, root=root)
                    try:
                        hso = json.loads(out).get('hookSpecificOutput') or {}
                        ctx = hso.get('additionalContext', '')
                        ev_ok = hso.get('hookEventName') == 'SessionStart'
                    except ValueError:
                        ctx, ev_ok = '', False
                    checks.append({'check': 'gemini:session-start', 'ok': ev_ok and '<myself-session' in ctx,
                                   'chars': len(ctx)})
                else:
                    inp = json.dumps({'conversationId': sid, 'workspacePaths': ['/tmp'], 'lastUserInput': 'hello'})
                    out = runner.handle('agy', 'session-start', inp, root=root)
                    try:
                        steps = json.loads(out).get('injectSteps') or []
                        ctx = ((steps[0].get('systemMessage') or {}).get('systemMessage', '') if steps else '')
                    except (ValueError, IndexError, AttributeError):
                        ctx = ''
                    checks.append({'check': 'agy:session-start', 'ok': '<myself-session' in ctx, 'chars': len(ctx)})

                # 2. prompt skip (ack)
                p_ack = (json.dumps({'conversationId': sid, 'invocationNum': 0, 'lastUserInput': 'hello'})
                         if agent == 'agy' else json.dumps({'session_id': sid, 'prompt': 'hello'}))
                out_ack = runner.handle(agent, 'prompt', p_ack, root=root)
                checks.append({'check': f'{agent}:prompt-skip', 'ok': 'gate=skip' in out_ack})

                # 3. prompt retrieval (temporal)
                p_temp = (json.dumps({'conversationId': sid, 'invocationNum': 0,
                                      'lastUserInput': 'what class do I have tomorrow?'})
                          if agent == 'agy' else json.dumps({'session_id': sid, 'prompt': 'what class do I have tomorrow?'}))
                t0 = time.perf_counter()
                out_temp = runner.handle(agent, 'prompt', p_temp, root=root)
                ms = round((time.perf_counter() - t0) * 1000)
                ok_temp = ((('gate=focused' in out_temp and 'day_offset=+1' in out_temp)
                            or 'reason=no-evidence' in out_temp) and ms < 1000)
                checks.append({'check': f'{agent}:prompt-focused',
                               'ok': ok_temp,
                               'ms': ms})

                # 4. long prompt with partial match against real Store (strong_match path).
                #    Empty output cannot be distinguished from skip, so verify via temporary log.
                p_sid = f'{sid}-partial'
                p_text = 'graphify is very effective for helping agents find relationships across files'
                p_part = (json.dumps({'conversationId': p_sid, 'invocationNum': 0, 'lastUserInput': p_text})
                          if agent == 'agy' else json.dumps({'session_id': p_sid, 'prompt': p_text}))
                runner.handle(agent, 'prompt', p_part, root=root)
                rec = next((r for r in reversed(read_log(days=1))
                            if r.get('kind') == 'prompt' and r.get('session') == p_sid), {})
                checks.append({'check': f'{agent}:prompt-partial',
                               'ok': bool(rec) and not rec.get('error') and 'found' in rec,
                               'error': rec.get('error'), 'found': rec.get('found'), 'kept': rec.get('kept')})

                if agent == 'claude':
                    st_noop = runner.handle('claude', 'stop', json.dumps({
                        'session_id': sid, 'cwd': '/tmp', 'stop_hook_active': False, 'hook_event_name': 'Stop'
                    }), root=root)
                    st_loop = runner.handle('claude', 'stop', json.dumps({
                        'session_id': sid, 'cwd': '/tmp', 'stop_hook_active': True, 'hook_event_name': 'Stop'
                    }), root=root)
                    checks.append({'check': 'claude:stop', 'ok': st_noop == '' and st_loop == ''})
                    post_small = runner.handle('claude', 'post-tool-use', json.dumps({
                        'session_id': sid, 'cwd': '/tmp', 'tool_name': 'Bash', 'tool_input': {'command': 'echo ok'},
                        'tool_response': {'stdout': 'ok\n', 'stderr': ''}, 'hook_event_name': 'PostToolUse'
                    }), root=root)
                    checks.append({'check': 'claude:post-tool-use', 'ok': post_small == ''})

                # 5. PreToolUse gate: read-only allow, arg-string no false positive, mutation ask, corrupt fail-closed
                if agent == 'agy':
                    pt_ro = runner.handle('agy', 'pre-tool-use', json.dumps({
                        'conversationId': sid, 'hookEventName': 'PreToolUse',
                        'toolCall': {'id': 't1', 'name': 'run_command', 'args': {'CommandLine': 'git status'}},
                    }), root=root)
                    pt_fp = runner.handle('agy', 'pre-tool-use', json.dumps({
                        'conversationId': sid, 'hookEventName': 'PreToolUse',
                        'toolCall': {'id': 't2', 'name': 'run_command', 'args': {'CommandLine': 'git commit -m "git push"'}},
                    }), root=root)
                    pt_mut = runner.handle('agy', 'pre-tool-use', json.dumps({
                        'conversationId': sid, 'hookEventName': 'PreToolUse',
                        'toolCall': {'id': 't3', 'name': 'run_command', 'args': {'CommandLine': 'git push origin main'}},
                    }), root=root)
                    pt_bad = runner.handle('agy', 'pre-tool-use', '{corrupt-json', root=root)
                    try:
                        ro_ok = json.loads(pt_ro).get('decision') == 'allow'
                        fp_ok = json.loads(pt_fp).get('decision') == 'allow'
                        mut_ok = json.loads(pt_mut).get('decision') == 'force_ask'
                        bad_ok = json.loads(pt_bad).get('decision') == 'force_ask'
                    except ValueError:
                        ro_ok, fp_ok, mut_ok, bad_ok = False, False, False, False
                    checks.append({'check': 'agy:pre-tool-use',
                                   'ok': ro_ok and fp_ok and mut_ok and bad_ok})
                elif agent == 'gemini':
                    pt_ro = runner.handle('gemini', 'pre-tool-use', json.dumps({
                        'session_id': sid, 'hook_event_name': 'BeforeTool',
                        'tool_name': 'run_shell_command', 'tool_input': {'command': 'git status'},
                    }), root=root)
                    pt_fp = runner.handle('gemini', 'pre-tool-use', json.dumps({
                        'session_id': sid, 'hook_event_name': 'BeforeTool',
                        'tool_name': 'run_shell_command', 'tool_input': {'command': 'git commit -m "git push"'},
                    }), root=root)
                    pt_mut = runner.handle('gemini', 'pre-tool-use', json.dumps({
                        'session_id': sid, 'hook_event_name': 'BeforeTool',
                        'tool_name': 'run_shell_command', 'tool_input': {'command': 'git push origin main'},
                    }), root=root)
                    pt_bad = runner.handle('gemini', 'pre-tool-use', '{corrupt-json', root=root)
                    try:
                        ro_ok = json.loads(pt_ro).get('decision') == 'allow'
                        fp_ok = json.loads(pt_fp).get('decision') == 'allow'
                        mut_ok = json.loads(pt_mut).get('decision') == 'ask'
                        bad_ok = json.loads(pt_bad).get('decision') == 'ask'
                    except ValueError:
                        ro_ok, fp_ok, mut_ok, bad_ok = False, False, False, False
                    checks.append({'check': 'gemini:pre-tool-use',
                                   'ok': ro_ok and fp_ok and mut_ok and bad_ok})
                else:
                    pt_ro = runner.handle(agent, 'pre-tool-use', json.dumps({
                        'session_id': sid, 'hook_event_name': 'PreToolUse',
                        'tool_name': 'Bash', 'tool_input': {'command': 'git status'},
                    }), root=root)
                    pt_fp = runner.handle(agent, 'pre-tool-use', json.dumps({
                        'session_id': sid, 'hook_event_name': 'PreToolUse',
                        'tool_name': 'Bash', 'tool_input': {'command': 'git commit -m "git push"'},
                    }), root=root)
                    pt_mut = runner.handle(agent, 'pre-tool-use', json.dumps({
                        'session_id': sid, 'hook_event_name': 'PreToolUse',
                        'tool_name': 'Bash', 'tool_input': {'command': 'git push origin main'},
                    }), root=root)
                    pt_bad = runner.handle(agent, 'pre-tool-use', '{corrupt-json', root=root)
                    try:
                        mut_hso = json.loads(pt_mut).get('hookSpecificOutput') or {}
                        bad_hso = json.loads(pt_bad).get('hookSpecificOutput') or {}
                        mut_ok = mut_hso.get('hookEventName') == 'PreToolUse' and mut_hso.get('permissionDecision') == 'ask'
                        bad_ok = bad_hso.get('hookEventName') == 'PreToolUse' and bad_hso.get('permissionDecision') == 'ask'
                    except ValueError:
                        mut_ok, bad_ok = False, False
                    checks.append({'check': f'{agent}:pre-tool-use',
                                   'ok': pt_ro == '' and pt_fp == '' and mut_ok and bad_ok})

                if agent == 'agy':
                    # Subprocess fast-path latency check for invocationNum > 0
                    sub_in = json.dumps({'conversationId': sid, 'invocationNum': 2, 'lastUserInput': 'hello'})
                    myself_script = code_root() / 'myself.py'
                    if not myself_script.is_file():
                        myself_script = root / 'myself.py'
                    if not myself_script.is_file():
                        myself_script = code_root() / 'tymis.py'
                    sub_cmd = ([sys.executable, str(myself_script)] if myself_script.is_file()
                               else entry_command_parts())
                    sub_argv = [*sub_cmd, '--root', str(root), 'hook', 'prompt', '--agent', 'agy']
                    t0 = time.perf_counter()
                    proc = subprocess.run(sub_argv,
                                          input=sub_in, text=True, capture_output=True, check=False)
                    sub_ms = round((time.perf_counter() - t0) * 1000)
                    if sub_ms >= 250:
                        t0 = time.perf_counter()
                        proc = subprocess.run(sub_argv,
                                              input=sub_in, text=True, capture_output=True, check=False)
                        sub_ms = min(sub_ms, round((time.perf_counter() - t0) * 1000))
                    checks.append({'check': 'agy:fastpath-subprocess',
                                   'ok': proc.returncode == 0 and proc.stdout.strip() == '{}' and sub_ms < 250,
                                   'ms': sub_ms})
        finally:
            for k, val in saved_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    return {'ok': all(c['ok'] for c in checks), 'checks': checks}


def build_report(days: int = 7) -> dict:
    records = read_log(days=days)
    prompts = [r for r in records if r.get('kind') == 'prompt']
    by_level = Counter('error' if r.get('error') else r.get('level', 'unknown') for r in prompts)
    by_reason = Counter('error' if r.get('error') else r.get('reason', 'unknown') for r in prompts)
    by_agent = Counter(r.get('agent', 'unknown') for r in records)
    latencies = sorted(int(r.get('ms', 0)) for r in prompts if isinstance(r.get('ms'), (int, float)))
    injected_bytes = [int(r.get('bytes', 0)) for r in prompts if r.get('level') in ('memory-only', 'focused', 'full')]

    def pct(values, p):
        if not values:
            return 0
        idx = min(len(values) - 1, max(0, int(round((p / 100) * (len(values) - 1)))))
        return values[idx]

    return {
        'days': days,
        'total_events': len(records),
        'prompt_events': len(prompts),
        'by_agent': dict(by_agent),
        'by_level': dict(by_level),
        'by_reason': dict(by_reason),
        'errors': error_health(records),
        'latency_ms': {'p50': pct(latencies, 50), 'p95': pct(latencies, 95), 'max': max(latencies, default=0)},
        'avg_injected_bytes': round(sum(injected_bytes) / len(injected_bytes)) if injected_bytes else 0,
        'recent_samples': [
            {'agent': r.get('agent'), 'level': 'error' if r.get('error') else r.get('level'),
             'reason': r.get('reason'), 'error': r.get('error'),
             'kept': r.get('kept'), 'bytes': r.get('bytes'), 'ms': r.get('ms'), 'prompt': r.get('prompt')}
            for r in prompts[-15:]
        ],
    }


def main(argv=None, root: Path | None = None) -> int:
    if root is None:
        root = bank_root()
    parser = HelpfulArgumentParser(
        prog=f'{cli_prog()} hooks',
        description='Cross-agent hook & MCP integration management (Memory Protocol v3)',
    )
    sub = parser.add_subparsers(dest='action', required=True)
    _ACTION_HELP = {
        'install': 'Install Memory Protocol v3 hooks non-destructively (backing up existing configs)',
        'uninstall': 'Uninstall Memory Protocol v3 hooks without disturbing other hooks',
        'status': 'Check hook installation status in each agent config',
        'doctor': 'Run schema, latency, error-rate, and PreToolUse probe diagnostics',
    }
    for name in ('install', 'uninstall'):
        p = sub.add_parser(name, help=_ACTION_HELP[name])
        p.add_argument('--agent', choices=(*AGENTS, 'all'), default='all', help='Target agent (default: all)')
        p.add_argument('--dry-run', action='store_true', help='Preview changes without writing config files')
        p.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')
    for name in ('status', 'doctor'):
        p = sub.add_parser(name, help=_ACTION_HELP[name])
        p.add_argument('--agent', choices=(*AGENTS, 'all'), default='all', help='Target agent (default: all)')
        p.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')
    rep = sub.add_parser('report', help='Summary of gate decision telemetry, latency, and fail-open errors')
    rep.add_argument('--days', type=int, default=7, help='Log window in days (default: 7)')
    rep.add_argument('--json', action='store_true', help='Compatibility flag; output is always JSON')

    args = parser.parse_args(argv)
    if args.action == 'install':
        res = install_agents(root, _target_agents(args.agent), dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.action == 'uninstall':
        res = uninstall_agents(root, _target_agents(args.agent), dry_run=args.dry_run)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.action == 'status':
        res = status_report(root, _target_agents(args.agent))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.action == 'doctor':
        res = run_doctor(root, _target_agents(args.agent))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res['ok'] else 1
    if args.action == 'report':
        res = build_report(days=args.days)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    return 1
