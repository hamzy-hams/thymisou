# Changelog

## 0.1.0 — Thymisou Public Packaging, MCP Server, Multi-Agent Hooks & LLM Worker

### Summary of Changes
- **Zero-dependency public packaging (`thymisou` / `tymis`):** Added PEP 621 `pyproject.toml`, `tymis.py` entrypoint, and dynamic branding (`memory_engine/brand.py`) with `TYMIS_*` environment variables falling back to `MYSELF_*` for backward compatibility.
- **Built-in stdlib MCP `stdio` server (`tymis mcp`):** Supports both NDJSON and `Content-Length` framing, exposing 7 tools (`memory_context`, `memory_search`, `memory_read`, `memory_remember`, `memory_revise`, `memory_retract`, `llm_ask`) and `thymisou://bank/{boot,agents}` resources with zero third-party dependencies.
- **Expanded multi-agent installers & diagnostics (`hooks install|status|doctor|uninstall`):** Added native support for **Gemini CLI** (`--agent gemini`), **Cursor** (`--agent cursor`), and **Windsurf** (`--agent windsurf`) alongside **Claude Code**, **Codex CLI**, and **Antigravity**.
- **Provider-agnostic LLM worker & transcript auditor:** Added `llm` (`ask`, `map`, `pipe`, `models`) for any OpenAI-compatible cloud or local endpoint, and read-only cross-agent session transcript auditing via `tools transcripts`.

## Layout v2 — Separating the Code Repository & Memory Bank

### Summary of Changes
- **Pure code repository:** The distribution directory no longer stores `facts/`, `projects/`, `episodes/`, `sources/`, `views/`, `.index/`, root compatibility indexes, or the user's live `AGENTS.md`; all starter templates live under `templates/`.
- **Layout marker & unified root resolution (`memory_engine/filesystem.py`):**
  - A v2 bank is marked with `.myself-layout` (`{"schema": "myself.layout/v2"}`).
  - `bank_root()` resolution order: (1) `MYSELF_BANK_ROOT`, (2) pointer `~/.config/myself/bank`, (3) the code directory only if it still uses legacy layout (v1).
  - Legacy layout detection is fail-closed on normal commands (`doctor`, `hooks status`, `hooks doctor`, and hooks still emit safe diagnostics/warnings).
- **v2 bank initialization (`myself.py init`):** Creates the v2 bank directory structure, `.myself-layout`, `rules/tools.md`, `AGENTS.md`, initial derived views, and `onboarding.md`.
- **Generic system & protocol documentation (`docs/`):** Split into `docs/protocol/` (`PROTOCOL.md`, `DELEGATION.md`) and `docs/system/` (`design.md`, `hooks.md`, `retrieval.md`), with consistency verified by `export-dist`.
