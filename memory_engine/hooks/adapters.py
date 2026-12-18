"""Translates per-agent hook stdin/stdout formats into normalized events.

Schemas verified against installed binaries:
- Claude Code 2.1.325 (SessionStart, SubagentStart, UserPromptSubmit, PreToolUse, PostToolUse, Stop)
- Codex 0.167.2 (session-start, user-prompt-submit, pre-tool-use.command.input/output)
- Antigravity 1.5.10 (SessionStart, PreInvocation, PreToolUse Contract)
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json

KINDS = ('session-start', 'subagent-start', 'prompt', 'stop', 'pre-tool-use', 'post-tool-use')


@dataclass
class HookEvent:
    agent: str
    kind: str
    session_id: str
    prompt: str = ''
    source: str = 'startup'
    cwd: str = ''
    cwds: tuple[str, ...] = ()
    new_turn: bool = True
    stop_hook_active: bool = False
    transcript_path: str = ''
    tool_name: str = ''
    tool_input: dict = field(default_factory=dict)
    tool_use_id: str = ''
    parse_error: bool = False
    raw: dict = field(default_factory=dict)


def parse(agent: str, kind: str, stdin_text: str) -> HookEvent:
    if kind not in KINDS:
        raise ValueError(f'unknown event: {kind}')
    parse_error = False
    if not stdin_text or not stdin_text.strip():
        payload = {}
        if kind == 'pre-tool-use':
            parse_error = True
    else:
        try:
            payload = json.loads(stdin_text)
        except ValueError:
            payload = {}
            if kind == 'pre-tool-use':
                parse_error = True
    if not isinstance(payload, dict):
        payload = {}
        if kind == 'pre-tool-use':
            parse_error = True

    if agent in ('claude', 'codex', 'gemini'):
        cwd = str(payload.get('cwd') or '')
        tool_name = ''
        tool_input: dict = {}
        tool_use_id = ''
        if kind in ('pre-tool-use', 'post-tool-use'):
            tool_name = str(payload.get('tool_name') or '')
            tool_use_id = str(payload.get('tool_use_id') or '')
            raw_input = payload.get('tool_input')
            if isinstance(raw_input, dict):
                tool_input = raw_input
            elif isinstance(raw_input, str) and raw_input.strip().startswith('{'):
                try:
                    decoded = json.loads(raw_input)
                    tool_input = decoded if isinstance(decoded, dict) else {'raw': raw_input}
                except ValueError:
                    tool_input = {'raw': raw_input}
                    parse_error = True
            elif raw_input is not None:
                tool_input = {'raw': raw_input}
                parse_error = True
            if not tool_name:
                parse_error = True
        return HookEvent(
            agent=agent,
            kind=kind,
            session_id=str(payload.get('session_id') or 'unknown'),
            prompt=str(payload.get('prompt') or ''),
            source=str(payload.get('source') or 'startup'),
            cwd=cwd,
            cwds=(cwd,) if cwd else (),
            new_turn=True,
            stop_hook_active=bool(payload.get('stop_hook_active')),
            transcript_path=str(payload.get('transcript_path') or ''),
            tool_name=tool_name,
            tool_input=tool_input,
            tool_use_id=tool_use_id,
            parse_error=parse_error,
            raw=payload,
        )
    if agent == 'cursor':
        cwd = str(payload.get('cwd') or '')
        tool_name = ''
        tool_input = {}
        tool_use_id = ''
        if kind == 'pre-tool-use':
            if 'command' in payload and not payload.get('tool_name'):
                tool_name = 'Bash'
                tool_input = {'command': str(payload.get('command') or '')}
            else:
                tool_name = str(payload.get('tool_name') or '')
                raw_input = payload.get('tool_input')
                if isinstance(raw_input, dict):
                    tool_input = raw_input
                elif raw_input is not None:
                    parse_error = True
            if not tool_name:
                parse_error = True
        return HookEvent(
            agent=agent,
            kind=kind,
            session_id=str(payload.get('conversation_id') or payload.get('session_id') or 'unknown'),
            prompt=str(payload.get('prompt') or ''),
            source=str(payload.get('source') or 'startup'),
            cwd=cwd,
            cwds=(cwd,) if cwd else (),
            new_turn=True,
            transcript_path=str(payload.get('transcript_path') or ''),
            tool_name=tool_name,
            tool_input=tool_input,
            tool_use_id=tool_use_id,
            parse_error=parse_error,
            raw=payload,
        )
    if agent == 'agy':
        raw_paths = payload.get('workspacePaths')
        if isinstance(raw_paths, list):
            clean_paths = tuple(str(p) for p in raw_paths if isinstance(p, str) and p)
        elif isinstance(raw_paths, str) and raw_paths:
            clean_paths = (raw_paths,)
        else:
            clean_paths = ()
        invocation = payload.get('invocationNum')
        # SessionStart carries no invocationNum; PreInvocation 0 = new turn.
        new_turn = kind == 'session-start' or invocation in (0, '0', None)
        cwd = str(payload.get('cwd') or (clean_paths[0] if clean_paths else ''))
        tool_name = ''
        tool_input = {}
        tool_use_id = ''
        if kind == 'pre-tool-use':
            tool_call = payload.get('toolCall')
            if not isinstance(tool_call, dict):
                parse_error = True
            else:
                tool_name = str(tool_call.get('name') or '')
                tool_use_id = str(tool_call.get('id') or '')
                raw_args = tool_call.get('args')
                if isinstance(raw_args, dict):
                    tool_input = raw_args
                elif raw_args is not None:
                    parse_error = True
                if not tool_name:
                    parse_error = True
        return HookEvent(
            agent=agent,
            kind=kind,
            session_id=str(payload.get('conversationId') or 'unknown'),
            prompt=str(payload.get('lastUserInput') or ''),
            source='startup',
            cwd=cwd,
            cwds=clean_paths,
            new_turn=new_turn,
            transcript_path=str(payload.get('transcriptPath') or ''),
            tool_name=tool_name,
            tool_input=tool_input,
            tool_use_id=tool_use_id,
            parse_error=parse_error,
            raw=payload,
        )
    raise ValueError(f'unknown agent: {agent}')


def render_pre_tool_deny(agent: str, text: str) -> str:
    """Deny a single tool call with a reason read by the agent."""
    if agent in ('agy', 'gemini'):
        return json.dumps({'decision': 'deny', 'reason': text}, ensure_ascii=False)
    if agent == 'cursor':
        return json.dumps({
            'permission': 'deny',
            'user_message': 'Blocked by memory guard',
            'agent_message': text,
        }, ensure_ascii=False)
    if agent in ('claude', 'codex'):
        return json.dumps({
            'hookSpecificOutput': {
                'hookEventName': 'PreToolUse',
                'permissionDecision': 'deny',
                'permissionDecisionReason': text,
            }
        }, ensure_ascii=False)
    raise ValueError(f'PreToolUse deny not supported for agent: {agent}')


def render(agent: str, kind: str, text: str | None) -> str:
    """Valid stdout output for the agent. Empty ``text`` -> valid no-op."""
    if kind == 'stop':
        if agent == 'claude' and text:
            return json.dumps({'decision': 'block', 'reason': text}, ensure_ascii=False)
        return empty(agent)
    if kind == 'post-tool-use':
        if agent == 'claude' and text:
            return json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': text}},
                              ensure_ascii=False)
        return empty(agent)
    if kind == 'pre-tool-use':
        if not text:
            if agent in ('agy', 'gemini'):
                return json.dumps({'decision': 'allow'})
            if agent == 'cursor':
                return json.dumps({'permission': 'allow'})
            return empty(agent)
        if agent == 'agy':
            return json.dumps({'decision': 'force_ask', 'reason': text}, ensure_ascii=False)
        if agent == 'gemini':
            return json.dumps({'decision': 'ask', 'reason': text}, ensure_ascii=False)
        if agent == 'cursor':
            return json.dumps({'permission': 'ask', 'user_message': text, 'agent_message': text}, ensure_ascii=False)
        if agent in ('claude', 'codex'):
            return json.dumps({
                'hookSpecificOutput': {
                    'hookEventName': 'PreToolUse',
                    'permissionDecision': 'ask',
                    'permissionDecisionReason': text,
                }
            }, ensure_ascii=False)
        raise ValueError(f'unknown agent: {agent}')
    if agent in ('claude', 'codex'):
        if not text:
            return ''
        event_name = {'session-start': 'SessionStart',
                      'subagent-start': 'SubagentStart'}.get(kind, 'UserPromptSubmit')
        return json.dumps({'hookSpecificOutput': {'hookEventName': event_name, 'additionalContext': text}},
                          ensure_ascii=False)
    if agent == 'gemini':
        if not text:
            return '{}'
        event_name = 'SessionStart' if kind == 'session-start' else 'BeforeAgent'
        return json.dumps({'hookSpecificOutput': {'hookEventName': event_name, 'additionalContext': text}},
                          ensure_ascii=False)
    if agent == 'cursor':
        if not text:
            return '{}'
        return json.dumps({'additional_context': text}, ensure_ascii=False)
    if agent == 'agy':
        if not text:
            return '{}'
        return json.dumps({'injectSteps': [{'systemMessage': {'systemMessage': text}}]}, ensure_ascii=False)
    raise ValueError(f'unknown agent: {agent}')


def empty(agent: str) -> str:
    return '{}' if agent in ('agy', 'gemini', 'cursor') else ''
