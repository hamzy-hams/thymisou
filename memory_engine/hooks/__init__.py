"""Cross-agent hooks & MCP integrations (Claude Code, Codex, Antigravity, Gemini CLI, Cursor, Windsurf).

Single entry point (`tymis hook` / `myself.py hook`), single gate, single renderer.
Design and troubleshooting: docs/system/hooks.md.
"""
PROTOCOL_VERSION = 3
HOOK_AGENTS = ('claude', 'codex', 'agy', 'gemini', 'cursor')
AGENTS = ('claude', 'codex', 'agy', 'gemini', 'cursor', 'windsurf')
