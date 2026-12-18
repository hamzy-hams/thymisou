# Cross-Agent Child Sessions

<!-- required -->
**Required (parent):**
- The parent sets `MYSELF_SESSION_ROLE=child MYSELF_PARENT=<agent>:<label>` (built-in subagents: first sentence of the briefing `"You are a child session of ..."`), provides a briefing with goal, scope, mandatory constraints, and report path, then verifies the report and records memory itself. Children do not write memory unless `--delegated` is granted and do not spawn nested child sessions without explicit permission in the briefing.
<!-- /required -->

Applies to new CLI sessions spawned by an agent (`agy`, `claude -p`, `codex exec`, etc.) and built-in Claude/Codex subagents.

## Principles

- **The parent owns responsibility** for sessions it invokes: choosing the task, writing the briefing, verifying outputs, and recording memory.
- **Children work from the briefing.** They do not read `views/boot.md` or run full `context`. They read memory only when the briefing lacks needed context, starting with `memory search --profile quick --detail brief`.
- **Children do not write memory.** They report findings and memory proposals. Exception: the briefing explicitly delegates memory writes, in which case the child passes `--delegated`.
- **Mandatory constraints still apply.** Capable models receive them in the briefing. Smaller/cheaper models—or whenever the parent is unsure—must read `views/child.md` (~1–2 KB, generated from `preferences.child_sessions` and `preferences.workflow`).
- Children do not spawn further child sessions unless the briefing allows it. Responsibility always rolls up to the top-level parent.

## Markers and Enforcement

The parent sets environment variables on spawn:

```bash
MYSELF_SESSION_ROLE=child MYSELF_PARENT=claude:audit-module agy --model <model>-<effort> -i "<briefing>"
MYSELF_SESSION_ROLE=child MYSELF_PARENT=gemini:parse-log claude -p "<briefing>"
MYSELF_SESSION_ROLE=child MYSELF_PARENT=claude:check-tests codex exec "<briefing>"
```

Built-in subagents cannot receive custom env vars; mark them in the first sentence of the briefing (`"You are a child session of ..."`).

When `MYSELF_SESSION_ROLE=child`, `myself.py` enforces:

| Command | Behavior |
| --- | --- |
| `myself.py context` | No core; defaults to `--profile memory-only` (schedule/tasks can still be requested with `--profile focused/full`) |
| `memory search`/`context` | Defaults to `--profile quick`; `context` omits core |
| `memory boot` | Prints `views/child.md` |
| `memory remember/revise/retract` | Rejected unless `--delegated` is passed; actor recorded as `<actor>:child-of:<MYSELF_PARENT>` |
| `--stats` | Includes `session_role` |

## Briefing Template (Parent)

```text
You are a child session of <parent agent> (MYSELF_SESSION_ROLE=child). Do not run session-start protocol.
Goal: <concrete deliverable>.
Scope: <files/directories/boundaries>; do not modify anything outside this scope.
Already checked/ruled out: <...>.
Mandatory constraints: <copy relevant rules> | Read <bank>/views/child.md before starting.
Memory: do not write; read only if the briefing is insufficient.
Report: write to <path>, using the DELEGATION.md format.
```

## Report Template (Child)

```markdown
# Report: <task>
## Results
## Evidence and Modified Files
## Blockers / Uncertainties
## Memory Proposals
- key: <key> · basis: explicit/observed/reported/inferred · source: <path/quote>
  text: <proposed memory text>
```

The parent reads the report, verifies the evidence, and runs `remember`/`revise` itself. A child agent's summary is not new evidence; the parent cites the original source.
