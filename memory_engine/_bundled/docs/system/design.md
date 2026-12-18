# Memory Engine v3 Design

October 22, 2026. Standard Python/Linux + SQLite FTS5, with no daemon, embeddings, external APIs, or extra pip dependencies. Markdown remains the canonical source of truth; `.index/` and `views/` are derived artifacts that can always be rebuilt. Index schema version 3 is distinct from the `memory-engine:v2` view marker, which is intentionally preserved for backward compatibility with legacy view checksum protection.

Evidence update (October 25): new local sources are preserved byte-identically under `sources/evidence/sha256/<digest>.source`, using the same file lock and atomic I/O. No index or retrieval schema changes were required. `show` surfaces the verified snapshot paths. `audit` separates changes at the original source location from still-verifiable historical evidence; original-path changes remain visible and corrupted copies fail `audit`. Contract and retention details: [PROTOCOL](../protocol/PROTOCOL.md).

## Data Flow and Authority

```mermaid
flowchart LR
    M["Canonical Markdown"] --> S["Incremental stat"]
    S --> I["SQLite FTS5 transaction"]
    I --> C["Metadata / snippet candidates"]
    C --> A["Agent selects evidence"]
    A --> R["show selected source"]
    A --> W["remember / revise + ID and digest"]
    W --> M
    M --> B["Deterministic boot"]
    T["Router DB and semester config"] --> E["data/optional schedule export"]
    E --> S
```

`facts/` stores facts and preferences; `projects/` stores project context; `episodes/YYYY/MM/` stores dated events and conflict proposals; `rules/` stores rules, concise SOPs, and local tool catalogs; `reference/` stores environment and reference guides; `sources/` stores raw evidence and snapshots; while engine and protocol documentation live under `docs/` in the code repository. `sources/`, credentials, the Router DB, and Graphify caches are excluded from normal search. Guides in `rules/`, `reference/`, desktop setup docs, and schedule references remain indexed in the bank; `history/archive/`, `history/imports/claude_sources.md`, and `history/` files are labeled `historical`.

Router owns schedules, tasks, overrides, external inboxes, and Drive links. The memory engine only indexes the optional schedule export as a reference—it never writes back to the Router DB or infers personal facts from sync runs. Router export reads are scoped to the optional schedule export under the Router root; alternate roots must be passed explicitly for testing. All agents follow the same `AGENTS.md`/protocol; `CLAUDE.md` imports `AGENTS.md` and Gemini uses `context.fileName=AGENTS.md`.

## Documents, Evidence, and Time

Frontmatter remains JSON (a valid YAML 1.2 subset). Required fields remain `id`/`key`/`scope`/`title`/`topic`/`kind`/`basis`/`status`/`recorded_at`/`sources`. `id` uniquely identifies a permanent revision; `key`/`scope` identify a fact. `supersedes` points to a single predecessor; graph validation rejects duplicate IDs, cycles, branches, missing predecessors, and multiple heads. Graph validation uses iterative traversal with linear memoization rather than walking entire chains from every node.

Legacy optional fields: `observed_at`, `valid_from`, `valid_until`, `review_after`, `aliases`, `pinned`, `summary`, `boot_order`. Newer optional fields: `actor`, `source_digests`, `conflicts_with`, `conflict`. There are no extra version numbers or confidence scores: `id` and `supersedes` already define versioning, while evidence and `basis` define authority. Legacy metadata lacking `actor`/`source_digests` remains valid and is never rewritten; missing `actor` renders as `unknown`. `actor` records proposer attribution, not authentication.

`basis` (`explicit`/`observed`/`reported`/`inferred`/`legacy`) remains orthogonal to `status` (`active`/`historical`/`retracted`/`disputed`) and freshness (`current`/`needs_review`/`future`/`out_of_period`). `inference` records must use `basis=inferred` and cannot supersede `explicit`. `review_after` suggests re-verification rather than asserting a fact is false. `recorded_at` is when the system stored the revision; `observed_at` is the evidence timestamp; `valid_from`/`valid_until` are inclusive validity bounds.

The revision chain head for writes differs from the version effective on a query date. An older version remains effective until its successor takes effect. Supersession boundaries are computed from the earliest effective date of the successor and its descendants: `null` means no successor, an empty string means immediate replacement without an explicit effective date. Expiring a successor's `valid_until` does not resurrect its predecessor. `--as-of` evaluates validity under currently recorded knowledge rather than reconstructing a historical snapshot as of a past `recorded_at`.

## Writes, Conflicts, and Recovery

`Store` is the shared normal write API used by the CLI. `remember` validates metadata, local sources, body, proposed revision graph, and boot byte budget before committing. `revise`/`retract` require the exact revision ID and SHA-256 `expected_digest` from a prior `show`. Both are checked under `flock` with a 30-second timeout and last-holder PID metadata. Never refresh a stale token automatically without reading and reconciling the diff.

If the base changed, the full proposal is stored as an `event`/`reported`/`disputed` episode under a unique conflict key. Its `conflict` metadata preserves the expected ID/hash, observed head, proposed source directory, proposed metadata, and `actor`. `basis=reported` reflects a reported proposal, not endorsement of its payload. `RevisionConflict` / CLI failure reports the proposal ID and path. Active facts are not chosen by writer order. Search candidates and `show` for a key with open proposals carry `requires_reconciliation` and `unresolved_conflicts`; pinned boot entries mark the dispute. The first writer remains the recorded source, but its value is not endorsed as the winner. Flags persist until the proposal is explicitly closed after reconciliation.

After reconciling via `revise` on the current head, close the proposal via `retract` with a reason and a `--source` pointing to the canonical revision. `conflicts_with` allows cross-key contradictions to be marked explicitly; the engine does not detect all semantic contradictions across free prose. External graph corruption causes search to fail visibly; `audit` collects all graph errors.

`BankFiles` pins I/O to directory file descriptors, uses `O_NOFOLLOW`, verifies regular files, writes `0600` tempfiles, `fsync`s the file, atomically replaces the target, and `fsync`s the directory. Checks cover parent paths, lock files, evidence snapshots, and derived views. SQLite pins the index directory via `/proc/self/fd` and rejects pre-existing DB or sidecar symlinks. Permissions are `0700` for `.index/` and new directories, `0600` for DB/lock files. Agents running under the same OS user can still modify files via external editors or Python directly: this enforces API write-path discipline, not inter-process sandboxing against hostile processes sharing the same UID.

`show` can still read sources when derived views fail. Conflict proposals are still saved if view-budget preflight fails; the saved ID/path are reported in the error so evidence is never lost and summary recovery can proceed via the API. I/O errors occurring after source publication also identify the saved ID/path, noting that durability should be verified.

Canonical source commits happen before index/view updates. If a derived step fails, the error reports the saved ID/path; the next `sync` recovers derived artifacts. Generation metadata and view stat manifests detect partial updates. The kernel releases `flock` when a process dies; the mere presence of `write.lock` does not imply the lock is held. Leftover source/rebuild tempfiles are not indexed and can be inspected during maintenance; never delete the main DB journal before SQLite recovery.

`rebuild`/`rebuild-index` reads and validates every canonical source, builds a temporary DB, verifies SQLite integrity and FTS consistency, closes connections, `fsync`s, and atomically renames the DB into place. Failures prior to publication leave the previous DB untouched. Canonical sources are never modified. Legacy migrations also run metadata/graph/budget preflight and writes under lock; `restore --apply` acquires the lock while dry-run leaves the bank untouched.

## Index and Retrieval Path

Update (October 25): `chunk_version` 3 splits headings, paragraphs, and top-level list items; bumping the version rebuilds chunks/FTS inside a transaction without altering Markdown. By default, `historical` sources rank behind current sources; `--history` disables that demotion. Alias matches, exact query-term coverage, title phrase/coverage, weighted BM25, passage phrase matches, and source tier determine ranking; dates are never treated as proof of truth. Partial matches backed by title/alias hits can qualify; body-only hits sharing a single common term on a two-term query are rejected. All FTS candidate pages are evaluated before document deduplication and `limit` slicing so re-ranking never depends on SQL page boundaries. `match` reports match reasons and `missing_terms`, not semantic confidence. Brief/read/output packing and trace limits: [targeted retrieval guide](retrieval.md).

Schema initialization runs from [schema.sql](../../memory_engine/schema.sql). `documents` retains `path`/`digest`/`record_id`/`metadata_json`/`stat_json` and adds `scope`/`kind`/`basis`/`status`/`superseded_from`/`valid_from`/`valid_until` as derived filter columns. `chunks`, external-content FTS5 tables, and triggers are preserved. `aliases` indexes alias terms per document; `provenance` indexes exact sources; `index_meta` tracks generation, document count, last external changes, and the view manifest. Foreign-key cascades clean up derived rows for removed documents. Version 1/2 migrations add columns and re-read sources to populate caches; canonical Markdown requires no bulk migration.

Every request checks file metadata via `scandir`/`stat`. `mtime_ns`/`ctime_ns`/size/inode/device are compared; only changed files are read and hashed. The warm path loads no bodies, does not decode collection-wide metadata, skips graph validation and view rebuilds, and runs zero per-document `UPDATE`s. Metadata scanning remains O(N); there is no claim of constant latency or detection of arbitrary edits that deliberately spoof every filesystem stat signal. Full `audit` re-hashes all sources as a separate check.

Source changes update inside a SQLite transaction. Renames become delete + insert paths with the same revision ID; deletions clean up chunks/FTS/aliases/provenance. External edits are surfaced via `external_changes` and last-sync metadata. Manual edits create no revision history; pre-edit content cannot be guaranteed recoverable without backups. Corrupted indexes are rejected and can be rebuilt.

Status/scope/kind/basis/period/source filters apply in SQL ahead of the 300-candidate page. Aliases expand strictly from canonical metadata through the `aliases` index. The entire candidate page is scored before deduplicating per document ID/path and applying `limit`. Retrieval remains lexical; paraphrases require agent query expansion, and zero results never prove a fact does not exist.

CLI search defaults to metadata + summary; `--detail snippet` returns cached index snippets; `show` reads the selected source with full digest and provenance. The Python API `Store.search` keeps snippets by default for caller compatibility, with `detail='metadata'` available. `quick`/`standard`/`deep` profiles supply starting caps of 3/5/12 results, 10,000/16,000/32,000 bytes, and 1/2/4 explicit query expansions. Agents pick profiles by task complexity; the engine uses no LLM classification. Caps may be raised explicitly. There is no automatic learning from retrieval frequency.

`--stats` separates canonical reads, statted index files, DML statements, FTS candidates, forwarded results, output bytes, and token estimates. `canonical_reads`/`files_statted` exclude lock and view I/O. `sql_writes`/`sql_mutations` count traced statements, including no-op `UPDATE`s, rather than modified rows or disk writes. Token estimates use Unicode character count / 4, not a model-specific tokenizer. Benchmarks can optionally use an already-installed `tiktoken` encoding by explicit name without installing packages. JSON output enforces budgets by dropping lower-ranked results so output is always valid JSON; `context --json` preserves candidate-list compatibility without boot, exposing `core_revision` via `--stats`.

## Boot, Audit, and Retention

Boot is capped at 8,192 bytes including markers, and `active_state` at 2,048 bytes. Both are generated deterministically from metadata and summaries with no LLM calls. Pinned source digests feed into the boot fingerprint, so body edits with an unchanged summary still bump the core revision. Day rollovers check validity/review dates and regenerate views if needed. Generation/stat manifests avoid redundant view reads; manual view edits are rejected via checksum verification before overwriting. Passing a full `--known-core` digest avoids re-emitting an unchanged boot.

`audit` neither syncs nor mutates the DB or views. It verifies every source and revision graph, evidence references, available evidence digests, local links, index hashes/metadata/chunks/filters, SQLite integrity, FTS consistency on a temporary copy, and expected derived views. `conversation:` labels, web URIs, and legacy external pointers are reported without network access. Broken legacy prose links emit warnings; missing required provenance and open conflicts fail `audit`. `doctor` preserves its maintenance behavior: `sync` followed by `audit`.

`sources/` is never loaded by default. New evidence is restricted to allowed local paths or provenance labels/URIs—no symlinks, `file:`/`data:` URIs, or network fetches. Keep only relevant excerpts; never store credentials. New local sources record SHA-256 digests. Default retention performs no automatic deletion, including old proposals and revisions. Corrections use `revise`/`retract`. `audit --deletion-impact KEY` maps the revision chain and referenced sources for deletion review; shared sources, cross-references, backups/snapshots, and external services must be checked before permanent removal. After explicit maintenance, `rebuild` propagates changes to the index and views.

Repeatable measurement: `scripts/benchmark_memory.py` generates temporary synthetic 1k/10k/100k banks with a fixed seed covering projects, episodes, superseded revisions, retracted facts, and future records. Compare a pre-change `--engine-root` snapshot against new code using the exact same harness and parameters. Benchmarks are separate from normal requests and unit tests.

Local v3 benchmark baseline (21 queries, fresh `Store` per sample, seed `20261022`, `history/audits/benchmark-before-20261022.json` vs `history/audits/benchmark-after-20261022.json` in the bank):
- `1,000` documents: median/p95 `84.237 / 97.628 ms` → `10.434 / 12.409 ms` (Recall@5 `1.0`)
- `10,000` documents: median/p95 `879.695 / 1020.040 ms` → `96.773 / 102.934 ms` (Recall@5 `1.0`)
- `100,000` documents: median/p95 `10842.763 / 14387.143 ms` → `1082.851 / 1319.620 ms` (Recall@5 `1.0`)
- Warm searches re-read `0` canonical bodies and execute `0` DML statements. In the October 25 retrieval efficiency evaluation (`chunk_version 3` + `brief` mode), 12 fixed queries cut stdout from `84,925` bytes (legacy `snippet`) to `56,171` bytes (`brief`, `-33.9%`) with `25/25` retrieval audit cases passing (v3 retrieval audit).
