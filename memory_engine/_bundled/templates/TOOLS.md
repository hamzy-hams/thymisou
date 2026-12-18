# Tiered Tool Catalog (Global Tier-1 Tools & Per-Project Tier-2 Tools)

This document is the canonical **Tier-1 Tools** index for global capabilities in the `myself` **Memory Bank**, standard cross-tool workflows, and federation pointers to **Tier-2 Tools** catalogs in each project repository.

Use the single-entry CLI for quick inspection on demand without loading multiple READMEs:

```bash
python3 myself.py tools
python3 myself.py tools --project <project_code>
python3 myself.py tools --workflow new-tool-registration
python3 myself.py tools friction
```

---

## 1. Tooling Catalog Hierarchy (Tier-1 vs Tier-2 Tools)

1. **Tier-1 Tools (Global in the Memory Bank — `rules/tools.md`, `memory_engine/tools_catalog.py`, & `rules/tools.local.json`):**
   - Covers tools relevant in any context: cross-agent hook & MCP management (`hooks`), zero-dependency stdio MCP server (`mcp`), context **Composer** (`context`), **Memory Bank** operations (`memory`), catalog, transcript export (`tools transcripts --since 7d --agent all|agy|claude|codex --dump-dir <dir> --json`) & friction log (`tools`), token-saving LLM worker (`llm`: `ask|map|pipe|models`), distribution exporter/initializer (`export-dist`/`init`), and isolated GUI test runner (`xvfb-run`).
   - Additional machine-specific global tools and thin project pointers live in `rules/tools.local.json` so they stay cleanly separated from core memory engine code.
2. **Tier-2 Tools (Per-Project inside each project repo — standard `docs/developer-tools/README.md`):**
   - Covers debugging, UI preview, content authoring, migration, or build tools relevant only while working on that project.
   - Stored and maintained directly inside the project repository so they stay in sync with source code and do not clutter sessions for other projects.

### Adding a Project Catalog Pointer (Tier-2 Tools) in `rules/tools.local.json`

Create or update `rules/tools.local.json` in your memory bank:

```json
{
  "schema": "myself.tools.local/v1",
  "global_tools": [],
  "workflows": {},
  "project_catalogs": {
    "atlas": {
      "key": "atlas",
      "name": "Project Atlas",
      "aliases": ["atlas", "project-atlas"],
      "repo_path": "/path/to/projects/atlas",
      "catalog_path": "/path/to/projects/atlas/docs/developer-tools/README.md",
      "inventory_path": null,
      "rules_path": "/path/to/projects/atlas/AGENTS.md",
      "summary": "One-sentence summary of Project Atlas capabilities."
    }
  }
}
```

---

## 2. Built-in Global Tools (`myself.py` — Tier-1 Tools)

| Subcommand | Nature | Usage Examples | Primary Purpose |
| --- | --- | --- | --- |
| `myself.py hooks` / `myself.py hook` | Hook / Install / Doctor | `python3 myself.py hooks status`<br>`python3 myself.py hooks doctor --agent all`<br>`python3 myself.py hooks report --days 7` | Cross-agent Memory Protocol v3 (Claude Code, Codex, Antigravity): **Session Hook** (`session-start` → `<myself-session>`, including post-compact re-injection of Contextual SOP `required` blocks), **Prompt Gate** (`prompt` → `<myself-context>`), fail-closed **Tool Guard** (`pre-tool-use`, including global rule-file guards & paid cloud resource checks), and **Stop Check** (`stop`, Claude Code only when the Router module is installed); child-session mode (`views/child.md`), non-destructive installer with backups, and calibration reports. Guide: `docs/system/hooks.md`. |
| `myself.py context` | Read-only (Composer) | `python3 myself.py context "topic" --no-core --profile focused` | Retrieves relevant memory evidence and project Tier-2 Tool pointers (plus local schedule/activity when optional Router/Observation modules are installed). Use `--no-core` after reading the [Boot Core](../views/boot.md). Child sessions (`MYSELF_SESSION_ROLE=child`): no core, default `memory-only` (`docs/protocol/DELEGATION.md`). |
| `myself.py memory` | Read / Write | `python3 myself.py memory search "topic" --profile quick --detail brief`<br>`python3 myself.py memory search -q "topic 1" -q "topic 2" --profile quick`<br>`python3 myself.py memory remember ... --stdin <<'EOF'` | Unified entry point for all `memory.py` subcommands (`search`, `read`, `show`, `history`, `remember`, `revise`, `retract`, `harmonize`, `doctor`, `audit`, `sync`, `rebuild`). Supports single-process multi-query (`-q` repeated) and 1-step escaping-free writes (`--stdin <<'EOF'`). Guides: `docs/system/retrieval.md`, `docs/protocol/PROTOCOL.md`, `docs/protocol/DELEGATION.md`. |
| `myself.py llm` | Read-only LLM Worker | `python3 myself.py llm models`<br>`<cmd> \| python3 myself.py llm pipe [-q "<question>"]`<br>`python3 myself.py llm search -q "where is X defined?" -k X src/`<br>`python3 myself.py llm ask -p "how does X call Y?" -f src/app.py`<br>`python3 myself.py llm map --spec jobs.jsonl --concurrency 4` | Offloads large file, image, or command-output reads to a cheap or local OpenAI-compatible LLM (`ask\|map\|pipe\|models`) so the primary agent context stays lean. Saves full piped output before summarizing with line numbers. Optional; inactive unless configured via `~/.config/myself/llm.toml` or `MYSELF_LLM_BASE_URL`. |
| `myself.py tools` | Read / Append log | `python3 myself.py tools`<br>`python3 myself.py tools --workflow new-tool-registration`<br>`python3 myself.py tools friction` | Displays the Tier-1 Tools catalog, project Tier-2 Tool pointers, standard workflows, and friction log management (`log-friction` / `friction`). |
| `myself.py tools transcripts` | Read / Search / Export | `python3 myself.py tools transcripts --search "<regex>" [--since 30d\|all]`<br>`python3 myself.py tools transcripts --session <id> [--role assistant,user] [--full]`<br>`python3 myself.py tools transcripts --since 7d --agent all --dump-dir /tmp/transcripts --json` | Searches past assistant replies and user prompts across Antigravity, Claude, and Codex (`--search`, default `--role assistant,user --since 30d`), inspects session timelines (`--session`), or exports normalized `calls/gens/users/replies` JSONL (`--dump-dir`). |
| `myself.py export-dist` / `init` | Export / Init | `python3 myself.py init --to ~/Documents/myself-bank`<br>`python3 myself.py export-dist /tmp/myself-dist` | Initializes a separated v2 bank & `onboarding.md`, or exports a clean distribution code package with privacy scanning and automated tests. |
| `xvfb-run` | Test Runner | `xvfb-run -a -d <gui_test_command>` | Runs GUI tests in an isolated virtual display without disturbing the user's active desktop. |

---

## 3. Auto-Registration Mandate & Zero-Derailment Metacognition

<!-- required -->
**Required when creating/modifying tools or logging friction:**
- New/changed **Tier-1 Tools** in `myself`: update `rules/tools.md` and `rules/tools.local.json` (core engine tools: `memory_engine/tools_catalog.py`) in the same session. **Tier-2 Tools** in a project repo: update `<repo>/docs/developer-tools/README.md` (`inventory.py --write` if present) and the `project_catalogs` pointer in `rules/tools.local.json`.
- Real friction (≥2 retries, ≥3 repeated manual steps, or bloated output): apply small implementation-level fixes after the main task (report + record in memory); otherwise run `myself.py tools log-friction --kind … --level … --summary … --proposal …`.
<!-- /required -->

### A. Automatic Registration When Creating/Modifying Tools
- **New/Modified Tier-1 Tool:** Update `rules/tools.local.json` (or `memory_engine/tools_catalog.py` if part of the core framework) and [rules/tools.md](tools.md) in the same session.
- **New/Modified Tier-2 Tool (in a project repo):** Update the local tool catalog in that project repository (`<repo>/docs/developer-tools/README.md` plus `python3 docs/developer-tools/inventory.py --write` if present) and update the project pointer in `rules/tools.local.json` when a new capability category is added.

### B. Zero-Derailment Metacognition Protocol (Implementation vs Design)
1. **Do not hijack the main task:** While executing a user task, focus 100% on completing it without running efficiency meta-analysis on every turn.
2. **When hitting real friction** (command fails/retries ≥ 2 times, ≥ 3 repetitive manual steps, or overly bloated tool output):
   - **Small, local implementation-level fixes:** apply them **after the main task completes**, **report directly to the user**, and **record in memory** (`myself.py memory remember/revise`).
   - **Needs separate or cross-component analysis:** log 1 append-only line (~0 context overhead) for later review:
     ```bash
     python3 myself.py tools log-friction \
       --kind <cli|context|manual-repeat|bug|design> \
       --level <implementation|design> \
       --summary "Brief description of the friction" \
       --proposal "Brief proposed fix"
     ```
3. **Periodic review after completing several tasks:**
   - Review the friction list with `python3 myself.py tools friction` and mark resolved items with `--resolve ID --note "..."`.
   - **Design & Global Rules Confirmation Gate:** Any change touching **system design/architecture** or **cross-agent rules** ([AGENTS.md](../AGENTS.md), [views/boot.md](../views/boot.md), `docs/protocol/PROTOCOL.md`) **requires explicit user confirmation** before implementation.
