# Thymisou (`tymis`) — Cross-Agent Shared Memory Bank

A local memory system built on **canonical Markdown + SQLite FTS5** for **Claude Code**, **Codex CLI**, **Gemini CLI**, **Google Antigravity**, **Cursor**, **Windsurf**, and **any MCP-compatible AI agent**—running 100% locally with no background daemon, no paid vector DB or embedding API, and **zero `pip` dependencies** (pure Python 3.11+ standard library).

*Thymisou* (Greek *θυμήσου*, "remember!") ships as the `thymisou` Python package with the short CLI command **`tymis`** (plus zero-install entrypoints `tymis.py` and legacy `myself.py`). Environment variables accept `TYMIS_*` with fallback to `MYSELF_*`.

Markdown files in `facts/`, `projects/`, and `episodes/` are the single source of truth. The search index `.index/memory.sqlite3` and compact views (`views/boot.md`, `views/child.md`, `views/active_state.md`) are fully deterministic derived artifacts that can be rebuilt at any time.

---

## Official Glossary

| Official Term | Scope, Location, & Command |
| --- | --- |
| **Memory Bank** | Canonical long-term knowledge store (`facts/`, `projects/`, `episodes/`, `sources/`, `.index/` · `tymis memory`). |
| **Boot Core** | Required cross-session core summary (`views/boot.md` max 8 KiB, `views/child.md` for child sessions). |
| **Composer** | Context assembler combining memory evidence and project tool pointers (`memory_engine/composer.py` · `tymis context` → `<myself-context>`). |
| **Session Hook** | Session-start & post-compact hook that injects Boot Core, Session Rules, and active Contextual SOPs (`session-start` → `<myself-session>`). |
| **Prompt Gate** | Deterministic per-turn pre-retrieval hook (`prompt` / `memory_engine/hooks/gate.py` → `<myself-context>`). |
| **Tool Guard** | Fail-closed safety gate before tool execution (`pre-tool-use` / `memory_engine/hooks/pre_tool.py`) that also tracks active SOPs. |
| **Stop Check** | End-of-turn synchronization hook for active Router tasks (`stop`, Claude Code only when the optional Router module is installed). |
| **Session Rules** | Always-active permanent rules (`AGENTS.md` + optional agent-specific rules in `rules/agents/<agent>.md`). |
| **Contextual SOP** | Markdown guide with a `required` block (`<!-- required -->`…`<!-- /required -->`) opened on demand and re-injected after compact. |
| **Frugal Orientation** | Pre-tool read guard blocking oversized doc reads (>400 lines / >24 KB; the first denial lists Markdown headings) until the file is oriented via `tymis llm search`/`ask`/`map`; afterwards each read stays capped. |
| **Tier-1 Tools** | Global tool catalog in this bank (`rules/tools.md`, `rules/tools.local.json`, `memory_engine/tools_catalog.py` · `tymis tools`). |
| **Tier-2 Tools** | Local tool catalog inside each project repository (`<repo>/docs/developer-tools/README.md`). |

---

## Why Thymisou (`tymis`)? (Overview & Benchmark Data)

### Problems Solved
- **Cross-session & cross-tool amnesia:** Switching from Claude Code to Antigravity IDE or Codex CLI (or opening a new session in any project directory) requires zero repetition of project context, architecture, coding style, or working rules.
- **Context token efficiency:** Stuffing every note into a single `AGENTS.md` / `CLAUDE.md` drains tokens on every turn. `tymis` injects only the **Boot Core** (`views/boot.md`, max `8 KiB`) at session start plus the memory snippets actually relevant to the current prompt.
- **Anti-hallucination & conflict-safe concurrency:** Every memory record requires source provenance and a cryptographic digest (`SHA-256`) under a file lock (`flock`), so two concurrent agents cannot silently overwrite each other's revisions.

### Performance & Efficiency (*By Data*)
1. **Search Speed (Local benchmark over 21 test queries, Recall@5 = `100%` / `1.0`):**
   - **1,000 documents:** median **`10.4 ms`** (p95: `12.4 ms`) — *8x faster than v2 (`84.2 ms`)*.
   - **10,000 documents:** median **`96.7 ms`** (p95: `102.9 ms`) — *9x faster than v2 (`879.7 ms`)*.
   - **100,000 documents:** median **`1.08 s`** (p95: `1.31 s`) — *10x faster than v2 (`10.84 s`)*.
   - **Warm query path:** `0` Markdown re-reads and `0` SQL mutation statements when files are unchanged (incremental `scandir`/`stat` `mtime_ns` checks).
2. **Token & Context Efficiency (Memory Protocol v3):**
   - **Boot Core (`views/boot.md`):** Maximum **`8 KiB`** (~2,000 tokens), loaded only **once per session** (and skipped automatically on resume when the SHA-256 hash matches).
   - **Deterministic Prompt Gate (`prompt`):** Short greetings/acknowledgments (`"ok"`, `"thanks"`, `"continue"`) and turns without strong evidence are automatically **skipped (`0 bytes`, `0 DB queries`)**. Average injected context when relevant is only **`~2.9 KB` (~750 tokens)** per turn with **`~325 ms`** median latency.
   - **Brief & Section Reading Mode:** Cuts search stdout size by **`-33.9%`** (`84.9 KB` -> `56.1 KB` across 12 benchmark queries) while passing **`25/25` (100%)** retrieval audit cases.
   - **Single-Process Multi-Query (`search -q`):** Cuts agent CLI invocation latency by up to **`~47%`**.
3. **Evidence Integrity & Reliability (*Zero Silent Corruption*):**
   - **Content-Addressable Evidence (`SHA-256`):** Byte-identical copies of local evidence are preserved under `sources/evidence/sha256/`. Cross-agent revision conflicts are saved as `disputed` proposals without corrupting active facts.
   - **Automated Test Suite:** Includes self-contained unit and integration tests in `tests/` (covering crash recovery, atomic file replacement, conflict resolution, Tool Guard, distribution sanitization, and privacy scanning).

---

## Quick Start

### Option A — 1-Paste Setup Inside Any AI Agent (Recommended)
Open your preferred AI coding agent (**Google Antigravity**, **Claude Code**, **Codex CLI**, **Gemini CLI**, **Cursor**, or **Windsurf**) in any workspace and paste:

```text
Please install and set up Thymisou (`tymis`) as my shared memory bank at ~/.tymis:
Repo: https://github.com/hamzy-hams/thymisou.git

Run the following steps in order:
1. Install the `tymis` CLI (Python >= 3.11, zero external dependencies):
   - If `uv` is installed: `uv tool install git+https://github.com/hamzy-hams/thymisou.git`
   - Else if `pipx` is installed: `pipx install git+https://github.com/hamzy-hams/thymisou.git`
   - Otherwise clone `https://github.com/hamzy-hams/thymisou.git` to `~/Documents/thymisou` and use `python3 ~/Documents/thymisou/tymis.py` in place of `tymis`.
2. Initialize my memory bank and set it as the default bank:
   `tymis init --to ~/.tymis --set-default`
3. Read `~/.tymis/onboarding.md`, then guide me through interactive onboarding (present the Layer 1 summary and ask all 5 Layer 2 sections at once with the Agree / Modify / Skip scheme). Do not guess my identity and do not write to memory before I answer.
4. Once I answer those 5 sections, execute all steps in `onboarding.md` to completion:
   - Save the onboarding decision transcript to `~/.tymis/sources/onboarding/initial-setup.md`.
   - Record all approved core facts using `tymis --root ~/.tymis memory remember --pin ... --stdin <<'EOF'`.
   - Install cross-agent hooks/MCP for my active agent(s) (`agy`, `claude`, `codex`, `gemini`, `cursor`, `windsurf`, or `all`):
     `tymis --root ~/.tymis hooks install --agent <choice>`
     then verify with `tymis --root ~/.tymis hooks status` and `tymis --root ~/.tymis hooks doctor --agent <choice>`.
   - Verify memory bank health with `tymis --root ~/.tymis memory doctor` (confirm `"ok": true` and `views/boot.md` is populated).
   - Remove `~/.tymis/onboarding.md`, tell me to open a fresh agent session so SessionStart hooks load `views/boot.md`, and show a summary of `~/.tymis/views/boot.md`.
```

### Option B — Manual Terminal Install (`uv` / `pipx` or Zero-Install Clone)

```bash
# Option B1: global CLI install via uv or pipx (Python >= 3.11, zero external deps)
uv tool install git+https://github.com/hamzy-hams/thymisou.git
# (or: pipx install git+https://github.com/hamzy-hams/thymisou.git)
tymis init --to ~/.tymis --set-default
tymis --root ~/.tymis hooks install --agent all
tymis --root ~/.tymis hooks doctor --agent all

# Option B2: zero-install directly from a git checkout
git clone https://github.com/hamzy-hams/thymisou.git ~/Documents/thymisou
python3 ~/Documents/thymisou/tymis.py init --to ~/.tymis --set-default
python3 ~/Documents/thymisou/tymis.py --root ~/.tymis hooks install --agent all
```

Then open a new session in your coding agent and ask it to guide you through `~/.tymis/onboarding.md`.

### Cross-Agent Integration Table (`hooks install`, MCP & Global Bridge)

| AI Agent | Automatic Install Command | Hook / MCP Config File | Global Bridge / Rules File |
| --- | --- | --- | --- |
| **Claude Code** | `tymis hooks install --agent claude` | `~/.claude/settings.json` (`SessionStart`, `SubagentStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) | `~/.claude/CLAUDE.md` |
| **Codex CLI** | `tymis hooks install --agent codex` | `~/.codex/hooks.json` (`SessionStart`, `UserPromptSubmit`, `PreToolUse`) | `~/.codex/AGENTS.md` *(approve hook trust once when opening `codex` TUI)* |
| **Gemini CLI** | `tymis hooks install --agent gemini` | `~/.gemini/settings.json` (`SessionStart`, `BeforeAgent`, `BeforeTool`) | `~/.gemini/GEMINI.md` |
| **Antigravity (IDE / 2.0 / CLI)** | `tymis hooks install --agent agy` | `~/.gemini/config/hooks.json` (`SessionStart`, `PreInvocation`, `PreToolUse`) | `~/GEMINI.md` |
| **Cursor** | `tymis hooks install --agent cursor` | `~/.cursor/mcp.json` (`thymisou` MCP stdio) + `~/.cursor/hooks.json` (`beforeShellExecution` guard) | `~/.cursor/rules/thymisou.mdc` (`alwaysApply: true`) |
| **Windsurf (Cascade)** | `tymis hooks install --agent windsurf` | `~/.codeium/windsurf/mcp_config.json` (`thymisou` MCP stdio) | `~/.codeium/windsurf/memories/global_rules.md` |
| **All at Once** | `tymis hooks install --agent all` | Installs all six integrations above non-destructively (with one-time backups) | Installs all six bridge/rule files above |
| **Any Other MCP Client** | Point client stdio MCP server to `tymis --root <bank> mcp` | Exposes `memory_context`, `memory_search`, `memory_read`, `memory_remember`, `memory_revise`, `memory_retract`, `llm_ask` | Resources: `thymisou://bank/boot`, `thymisou://bank/agents` |

---

## Primary CLI Commands (`tymis` / `tymis.py` / `myself.py`)

Core CLI subcommands: `context`, `memory`, `tools`, `hooks`, `hook`, `mcp`, `init`, `export-dist`, and `llm`.

```bash
# Shared context Composer (core + relevant memory + project Tier-2 Tool pointers)
tymis context "current task topic" --no-core --profile focused

# Targeted search, recent records, & single-process multi-query (Memory Bank CLI)
tymis memory search "communication preferences" --profile quick --detail brief
tymis memory search -q "topic 1" -q "topic 2" --profile quick --detail brief
tymis memory recent --since 24h

# Progressive reading & full source inspection before revising
tymis memory read <ID> --outline
tymis memory read <ID> --section "Section Heading"
tymis memory show <KEY_OR_ID>
tymis memory history <KEY>

# Record a new fact (1 step via heredoc, no shell-quoting issues)
tymis memory remember \
  --key preferences.example --title "Example Preference" \
  --topic preferences --kind preference --basis explicit \
  --source sources/conversations/2026-10-30-note.md --stdin <<'EOF'
Multiline fact or preference text here.
EOF

# Revise an existing fact (requires --expected-digest from `show`)
tymis memory revise <REVISION_ID> \
  --expected-digest <SHA256_FROM_SHOW> --basis explicit \
  --add-source sources/conversations/2026-10-30-correction.md --stdin <<'EOF'
Updated fact text.
EOF

# Memory Protocol v3 Hook management & runtime `hook` entry point
tymis hooks status
tymis hooks install --agent all
tymis hooks doctor --agent all
tymis hooks report --days 7
# Runtime entry point invoked by agent harnesses:
# tymis hook <session-start|prompt|pre-tool-use|stop> --agent <claude|codex|gemini|agy|cursor>

# Tiered Tool Catalog (Global Tier-1 & Project Tier-2), Transcripts, & Friction Log
tymis tools
tymis tools --workflow new-tool-registration
tymis tools transcripts --since 7d --agent all --dump-dir /tmp/transcripts --json
tymis tools log-friction --kind cli --summary "Example friction"
tymis tools friction

# Zero-dependency stdio MCP server (for Cursor, Windsurf, and any MCP client)
tymis --root ~/.tymis mcp

# Initialize a separated bank & export a clean distribution package
tymis init --to ~/.tymis --set-default
tymis export-dist /tmp/thymisou-dist

# Diagnostics, evidence integrity audit, and index rebuild
tymis memory doctor
tymis memory audit
tymis memory rebuild
```

### Token-Saving LLM Worker (`llm`, optional)

`tymis llm` offloads large reads to a cheap or local model so the main agent context stays lean: `pipe` (passes small outputs through verbatim; saves large outputs in full and summarizes them with line numbers), `search` (verified `path:Lx-Ly` locator), `ask` (targeted questions over files/images), `map` (parallel JSONL batch jobs), and `models`. Any OpenAI Chat Completions–compatible endpoint works: Ollama, llama.cpp `llama-server`, vLLM, LM Studio, or cloud APIs. When unconfigured, the worker is inactive and the Tool Guard will not suggest it.

Configure in `~/.config/thymisou/llm.toml` (or `$TYMIS_LLM_CONFIG`; legacy `~/.config/myself/llm.toml` / `$MYSELF_LLM_CONFIG` also supported):

```toml
default_provider = "local"

[providers.local]
base_url = "http://127.0.0.1:11434/v1"   # Ollama; llama.cpp :8080/v1, vLLM :8000/v1
timeout = 600
default_model = "qwen"

[providers.local.models.qwen]
id = "qwen3:8b"
context_tokens = 32768      # match server num_ctx; Ollama silently truncates oversized prompts
max_output_tokens = 8192

[providers.cloud]
base_url = "https://api.example.com/v1"
api_key_cmd = "pass show llm/example"   # or api_key_env = "EXAMPLE_API_KEY"
context_tokens = 128000
max_output_tokens = 16384

[providers.cloud.models.fast]
id = "vendor/model-name"
aliases = ["f"]
reasoning_efforts = ["low", "high"]     # model-supported levels; other values map to the nearest level
```

API keys are sent only to their owning provider, and the `Authorization` header is omitted when empty. Input chunk sizes are computed from `context_tokens` and `max_output_tokens`. Without a config file, simply set `TYMIS_LLM_BASE_URL` + `TYMIS_LLM_MODEL` (optional `TYMIS_LLM_API_KEY`).

```bash
tymis llm models
<command> | tymis llm pipe            # large output: raw spilled to a file, head/error lines/tail shown
<command> | tymis llm pipe -q "why did the build fail?"   # LLM digest
tymis llm search -q "where is the token refreshed?" -k refresh src/
tymis llm ask -p "how do these modules interact?" -f src/app.py notes.md:1-200
tymis llm ask -m f -p "explain this diagram" -i diagram.png
tymis llm map --spec jobs.jsonl --concurrency 4
```

---

## Directory Structure

| Directory / File (Code Repo vs Bank) | Role |
| --- | --- |
| `memory_engine/` | *(Code)* Core Memory Bank package, SQLite FTS5 index, derived views, **Composer**, tool catalog, LLM worker (`llm.py`), distribution exporter, and cross-agent hooks (`memory_engine/hooks/`). |
| [`docs/protocol/`](docs/protocol/PROTOCOL.md) & `docs/system/` | *(Code)* Protocol docs ([`PROTOCOL.md`](docs/protocol/PROTOCOL.md), [`DELEGATION.md`](docs/protocol/DELEGATION.md)) and system architecture ([`hooks.md`](docs/system/hooks.md), [`retrieval.md`](docs/system/retrieval.md), [`design.md`](docs/system/design.md)). |
| [`AGENTS.md`](templates/AGENTS.md) (in bank) | *(Bank)* Shared **Session Rules** read by all AI agents (template in `templates/AGENTS.md`). |
| `onboarding.md` (in bank) | *(Bank)* Interactive initial onboarding guide (deleted automatically once `views/boot.md` is built; backup in `templates/onboarding.md`). |
| `views/boot.md`, `views/child.md`, `views/active_state.md` | *(Bank)* **Boot Core** (max 8 KiB) & derived summaries in the memory bank. Do not edit manually. |
| `facts/`, `projects/`, `episodes/YYYY/MM/`, `sources/` | *(Bank)* Canonical source of truth (facts, projects, events/disputes, and SHA-256 evidence snapshots). |
| `rules/` | *(Bank)* User-local catalog & rules ([`rules/tools.md`](templates/TOOLS.md), `rules/tools.local.json`, and optional `rules/agents/<agent>.md`). |
| `data/` & `.index/` | *(Bank)* Runtime data (`relocations.json`, `friction.jsonl`) & derived SQLite FTS5 database (`memory.sqlite3`). |

---

## Testing & Verification

```bash
python3 -m unittest discover -s tests -v
tymis memory doctor
python3 scripts/audit_memory.py
```

All unit tests run inside isolated temporary directories without touching the user's memory files.
