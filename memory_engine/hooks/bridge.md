<!-- myself-bridge:v3 (managed by `myself.py hooks install`; do not edit manually) -->
## Shared cross-agent memory

Bank: `{root}` — code: `{code}` — protocol: `{root}/AGENTS.md` ("Memory Protocol v3" section) & `{code}/docs/system/hooks.md`.

- **Active hook path** (`<myself-session … hooks=active>` present): core context and shared rules are already loaded by hooks; do not re-read them.
- **Manual path** (no `<myself-session>` because hooks are disabled, `--bare`, or agent has no hooks): read `{root}/views/boot.md` and `{root}/AGENTS.md` via `read_file`, then follow the same retrieval gate (`{code}/docs/system/hooks.md`).
<!-- /myself-bridge -->
