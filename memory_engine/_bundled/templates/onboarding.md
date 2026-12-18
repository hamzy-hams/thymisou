# Thymisou (`tymis`) — Cross-Agent Memory Bank Onboarding Guide

> **Instructions for the Agent (Claude Code / Codex / Antigravity / Gemini / Cursor / Windsurf):**
> As long as this `onboarding.md` file exists in the memory bank root, **prioritize guiding the user through onboarding** before working on any other task.
> Do not guess the user's identity and do not write to memory without user confirmation.
> *(CLI note: run `tymis --root <bank_path> ...` if `tymis` is installed on `PATH`, or `python3 <bank_path>/tymis.py ...` — `myself.py` in `<bank_path>` is an identical compatibility shim.)*

---

## How This Onboarding Works

This memory system has **two layers of rules**:

1. **Layer 1 — Built-in System Rules (Permanent in `AGENTS.md` & `docs/`):**
   Already active automatically to maintain **Memory Bank** integrity:
   - **Memory Protocol v3:** **Session Hook** (`session-start` → `<myself-session>`) injects the **Boot Core** (`views/boot.md`) + **Session Rules** (`AGENTS.md` & optional `rules/agents/<agent>.md`) and re-injects `required` blocks from **Contextual SOPs** after compact; **Prompt Gate** (`prompt` → `<myself-context>`) injects relevant evidence from the **Composer**; **Tool Guard** (`pre-tool-use`) protects external/destructive actions and global rule files fail-closed (plus **Stop Check** in Claude Code when the Router module is installed); while the **Memory Bank** CLI (`myself.py memory`) is used by the model for targeted search and source reading (`search -q`, `read --outline/--section`, `show`).
   - **Evidence-Backed Truth & CAS:** Canonical facts are stored as Markdown with JSON frontmatter in `facts/`, `projects/`, and `episodes/`. Writes require `--source`; revisions require `--expected-digest` from `show` to prevent cross-agent overwrites.
   - **Automatic Derived Views:** `views/boot.md` (max 8 KiB) and `views/child.md` (~2 KiB) are generated deterministically by the engine from `--pin` facts. Never edit `views/boot.md` manually.
   - **Child-Session Isolation (`MYSELF_SESSION_ROLE=child`):** Subagents/workers read only `views/child.md` and do not write to memory without an explicit `--delegated` mandate.
   - **Tiered Tool Catalog & Zero-Derailment Metacognition:** **Tier-1 Tools** (global) and **Tier-2 Tools** pointers (per project) are managed via `myself.py tools`, while recurring friction is logged via `myself.py tools log-friction`.
   - **Code Change Discipline (Coding Tasks):** The reuse-first & minimal-diff discipline is active in `AGENTS.md` (read callers/tests first, preference order codebase → stdlib → installed dependencies → minimal code, preserve validation/security/non-trivial tests, report skipped checks & risks).

2. **Layer 2 — User Identity & Preferences (Configured via This Onboarding):**
   Chosen by the user using **Agree (use default)**, **Modify (customize)**, or **Skip (omit)** to build the user's initial `views/boot.md`.

---

## Step 1: Ask the User the Following 5 Sections

Present a concise summary of all 5 sections below to the user (all at once in one structured message to stay brief), then ask the user to fill in Section 1 and answer **Agree / Modify / Skip** for Sections 2–5:

### Section 1 — Identity & Nickname (`identity.aliases`) *(Required)*
Ask the user for:
- **Primary nickname / alias** to use when addressing them (e.g., first name, handle).
- **Full name & primary role/occupation** (e.g., software engineer, student, researcher).
- **GitHub / GitLab username** *(optional)*.
- **Primary timezone** *(defaults to local OS timezone, e.g., `UTC` or `Asia/Jakarta`)*.

### Section 2 — Communication Style & Language (`preferences.communication`) *(Agree / Modify / Skip)*
- **Recommended Defaults:**
  - Default language follows the user's language, using accurate technical terminology.
  - Concise, direct sentences with proportional depth and no terminal emojis.
  - Critical and anti-yesman: test premises, assumptions, and potential gaps honestly; never rubber-stamp ideas with technical risks.
  - Present code as clear snippets/diffs with file references; back technical claims with sources/evidence.

### Section 3 — Work Autonomy, Child Sessions & Agent Hooks (`preferences.workflow` + `preferences.child_sessions`) *(Agree / Modify / Skip)*
- **Recommended Defaults:**
  - Safe local read, search, analysis, and test steps run directly without asking for repeated confirmation.
  - Destructive operations, paid/batch API calls, and changes to architecture/design or global rules require explicit user confirmation first.
  - Git commits use the user's identity without AI attribution/trailers unless required by the target repo.
  - For coding tasks, follow the minimal-diff & reuse-first discipline in `AGENTS.md` (preserve validation, security, and tests for non-trivial logic); note any custom stack/style standards to adjust.
  - Keep session context lean: offload read-only exploration of ≥4 files or >300 log lines to `myself.py llm` or child sessions (`MYSELF_SESSION_ROLE=child` / subagent), with strict context warnings enforced at **`90k` / `130k` / `150k` tokens** without `/compact` reminders.
  - **Automatic Hook & MCP Installation Choice:** Ask which agents are used on this machine for Thymisou integration: `claude` (Claude Code), `codex` (Codex CLI), `gemini` (Gemini CLI), `agy` (Antigravity), `cursor` (Cursor MCP + shell guard), `windsurf` (Windsurf Cascade MCP), `all`, or `none` (manual path).

### Section 4 — Workweek Boundaries & Break Reminders (`preferences.workweek` & `preferences.wellbeing_support`) *(Agree / Modify / Skip — Optional)*
- **Recommended Defaults:**
  - Primary/client work is prioritized on weekdays (Monday–Friday); weekends (Saturday–Sunday) are reserved for rest, personal projects, or free exploration unless urgent.
  - Occasionally offer a brief, warm reminder during long conversations to rest, eat/hydrate, and stretch, without intrusive scheduled notifications.

### Section 5 — Initial Project & Tool Catalog Registration (`rules/tools.local.json` & `project.<code>`) *(Optional)*
- Ask whether the user has 1–2 active local project repositories they want registered right away in memory and as **Tier-2 Tools** catalog pointers (`project name`, `repo directory path`, and a `1-sentence summary`).

---

## Step 2: Confirm & Build `views/boot.md`

After the user responds:

1. **Summarize the user's choices** briefly. Once clear and confirmed by the user, proceed directly to the execution steps below.
2. **Save the onboarding transcript evidence** to `sources/onboarding/initial-setup.md` (using `write_file` or a shell command):
   - Include the setup date and a summary of the user's explicit answers as the canonical source (`--source sources/onboarding/initial-setup.md`).
3. **Record each approved core fact in the memory engine** using `--stdin <<'EOF'` and `--pin`:

   - **1) Identity (`identity.aliases`):**
     > Important: Use `--title "Identity and aliases of <Nickname>"` and `--alias "<Nickname>"` so the `# Core context for <Nickname>` heading in `views/boot.md` and greeting detection in the Prompt Gate automatically use the user's name.
     ```bash
     python3 myself.py memory remember \
       --key identity.aliases \
       --title "Identity and aliases of <Nickname>" \
       --topic identity --kind fact --basis explicit \
       --alias "<Nickname>" \
       --pin --summary "<1-2 sentence summary of identity, aliases, role, and GitHub account>" \
       --source sources/onboarding/initial-setup.md --stdin <<'EOF'
     <Full description of the user's identity, nickname, role, timezone, and GitHub account>
     EOF
     ```

   - **2) Communication Style (`preferences.communication`)** *(if agreed/modified)*:
     ```bash
     python3 myself.py memory remember \
       --key preferences.communication \
       --title "Communication style" \
       --topic preferences --kind preference --basis explicit \
       --pin --summary "<Concise summary of communication style, language, anti-yesman stance, code formatting>" \
       --source sources/onboarding/initial-setup.md --stdin <<'EOF'
     <Full description of the user's chosen communication and language preferences>
     EOF
     ```

   - **3) Workflow & Child-Session Rules (`preferences.workflow` and `preferences.child_sessions`)** *(if agreed/modified)*:
     ```bash
     python3 myself.py memory remember \
       --key preferences.workflow \
       --title "Cross-agent workflow rules" \
       --topic workflow --kind preference --basis explicit \
       --pin --summary "<Summary of work autonomy, confirmation gates, Git commit rules, and context hygiene>" \
       --source sources/onboarding/initial-setup.md --stdin <<'EOF'
     <Full description of the user's chosen cross-agent workflow rules>
     EOF

     python3 myself.py memory remember \
       --key preferences.child_sessions \
       --title "Child-session rules" \
       --topic workflow --kind preference --basis explicit \
       --summary "Child sessions (MYSELF_SESSION_ROLE=child) work from the parent briefing, read only views/child.md, do not write memory without --delegated, and write reports to the parent path." \
       --source sources/onboarding/initial-setup.md --stdin <<'EOF'
     Child sessions (MYSELF_SESSION_ROLE=child) load only views/child.md, skip the parent session-start protocol, and do not write to memory unless explicitly granted --delegated.
     EOF
     ```

   - **4) Workweek & Wellbeing Reminders (`preferences.workweek` / `preferences.wellbeing_support`)** *(if chosen)*:
     Save with `--key preferences.workweek` and/or `--key preferences.wellbeing_support` (`--kind preference --basis explicit --pin`).

   - **5) Projects & Local Tool Catalog** *(if the user registers projects)*:
     - Store each project fact with `--key project.<code> --title "<Project Name>" --topic projects --kind state --basis explicit --source sources/onboarding/initial-setup.md`.
     - Create or update `rules/tools.local.json` to register **Tier-2 Tools** catalog pointers:
       ```json
       {
         "schema": "myself.tools.local/v1",
         "global_tools": [],
         "workflows": {},
         "project_catalogs": {
           "project_code": {
             "key": "project_code",
             "name": "Project Name",
             "aliases": ["project_code"],
             "repo_path": "/path/to/repo",
             "catalog_path": "/path/to/repo/docs/developer-tools/README.md",
             "inventory_path": null,
             "rules_path": "/path/to/repo/AGENTS.md",
             "summary": "Brief summary of project capabilities."
           }
         }
       }
       ```

4. **Install Cross-Agent Hooks & Integrations:**
   - **For all supported agents (`claude`, `codex`, `gemini`, `agy`, `cursor`, `windsurf`, or `all`):**
     ```bash
     python3 tymis.py hooks install --agent <choice>
     python3 tymis.py hooks status --agent <choice>
     python3 tymis.py hooks doctor --agent <choice>
     ```
     *(Or `tymis --root <bank_path> hooks install --agent <choice>` when installed globally via `uv`/`pipx`. Note for Codex CLI users: remind them to launch `codex` once in the terminal to approve the hook trust prompt when `hooks.json` is newly created or updated.)*
   - **For other AI agents (Cline, Aider, or `--bare` / `none` mode):**
     If the user uses an additional agent without a built-in hook/MCP adapter, help add a bridge block pointing to `<root>/views/boot.md` + `<root>/AGENTS.md` and `python3 <root>/tymis.py context "<message>" --no-core --profile focused` per the Memory Protocol v3 Prompt Gate.

5. **Verify Memory Bank Health & Derived Views:**
   ```bash
   python3 myself.py memory doctor
   ```
   Confirm `"ok": true` and that `views/boot.md` and `views/child.md` contain the user's core rules.

6. **Remove `onboarding.md`:**
   Once `views/boot.md` is verified healthy and `memory doctor` passes, **delete `onboarding.md` in the bank root**:
   ```bash
   rm onboarding.md
   ```
   *(Note: a backup template copy remains safely stored in `templates/onboarding.md` if ever needed again.)*

7. **Report to the user** that onboarding is complete, show a concise summary of the newly generated `views/boot.md`, and ask what they would like to work on next.
