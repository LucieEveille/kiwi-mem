# Event ledger scope and read-only reconciliation

W2-05 defines how a chat request chooses one immutable scope and how operators audit the event ledger without rewriting history.

## Shared base and private project layer

Global semantic memories, locked memories, calendar pages, and Dream scenes form a shared base. A live project adds its own instructions, files, memories, handoff source, and conversations. Project-private content never flows into global chats or another project.

The ledger's historical attribution and the request's current read authorization are deliberately separate. A conversation may still be historically attributed to a deleted project while the current request is forbidden from reading that project's orphaned rows.

## Request scope modes

Every `/v1/chat/completions` request resolves one five-field snapshot before prompt construction, tool routing, provider calls, or ledger writes:

- `global`: write a known-global ledger scope and read only the shared base. Conversation search uses the existing `"none"` sentinel to mean global-only.
- `live_project`: write the live project ID and read the shared base plus that project's private layer.
- `quarantined_project`: used for deleted or unverified project identities. It preserves any provable historical ledger attribution, reads only the shared base, hides memory/conversation drawer categories, disables project handoff, and skips automatic extraction with `skip_unverified`.

Missing or explicit-null `project_id` means global. A non-empty project ID must exist before it can grant project reads. Invalid request shapes are rejected with `invalid_project_id` before provider or database work.

The snapshot is reused when the response is written to the ledger. Tombstones and reset generation are still rechecked inside the write transaction, but scope is not recomputed after model generation.

## Historical rows

W2-05 does not backfill old ledger rows. Rows with `scope_known = FALSE` remain a historical archive and are excluded from future scope-aware readers. This avoids guessing project or turn identity from incomplete historical material.

## Reconciliation

Run:

```bash
python scripts/ledger_reconcile.py --json
```

The command opens one PostgreSQL `REPEATABLE READ, READ ONLY` snapshot, counts the entire selected ledger, and limits only the returned integer ID samples. It never returns message bodies, session IDs, project IDs, API keys, or DSNs.

Exit codes are:

- `0`: every unexplained bucket is empty;
- `2`: at least one unexplained bucket is non-zero;
- `64`: invalid command arguments.

Three survivor buckets have priority over every benign explanation: rows that remain after a matching session, turn, or message tombstone. Other explained buckets require exact database evidence or are explicitly marked weak. A non-zero unexplained bucket blocks a consumer cutover; it does not modify the database.

## Chat-drawer memory scope (W2-05b)

The W2-05b implementation closes the drawer scope follow-up on the integration branch, pending acceptance and release. The shared global collection remains a foundation visible inside every live project; a project's private layer is visible only inside that project. This one-way boundary lets projects recall shared facts without exposing another project's memories.

The five drawer tools (`search_memory`, `save_memory`, `get_recent`, `lock_memory`, `unlock_memory`) use a private database executor after the existing quarantine check. Global scope (including `scope=None`) reads only global memories; a live project reads global plus its own memories. Search/recent totals and the post-save total use that same collection, exclude digested, deleted and expired memories, and do not shrink with the result limit. Saves write to the current project, or to global when there is no project.

Lock/unlock uses one scope-filtered `UPDATE … RETURNING`: live projects may change their own and global memories. A user lock atomically writes `lock_source='user'`; neither stale-lock retirement (whose UPDATE re-checks the source atomically) nor Dream's promote action changes it. Explicit unlock clears the source. Missing and out-of-scope IDs share one refusal message without a reason lookup. Boolean and string IDs are refused. Content/title are stripped for storage, importance is clamped to 1–10, and result limits to 1–50. Tool failures emit one redacted `drawer_memory_tool_failed` event and a fixed result.

These drawer calls no longer loop back through `GATEWAY_BASE` or `/debug/*`; the existing embedding provider calls within search/save remain. The public MCP still exposes six tools (including `trigger_digest`); the drawer still discovers the same five memory schemas in the same order. Public MCP functions, the three debug handlers, old database calls without `visible_scope`, and W2-05 quarantine/routing behavior retain their existing contracts.

Database callers opt in using keyword-only `visible_scope=("global", None)` or `("live_project", project_id)`; combining this with `project_id`, or passing an invalid/quarantined scope, raises `ValueError`. Evidence: frozen `T-W2-05b-01…07` real-PG16 guards and `docs/acceptance/evidence/kiwi_w2_05b_knives.json` (13 mutations). This closes the implementation debt required before W2-06a; it does not authorize consumer cutover or deployment.


### Dream promotion and stale-lock writes (LOCK-01)

An explicit user lock must survive background promotion and retirement. Dream
still reads user-locked memories as context, but promotion updates only global
rows (`project_id IS NULL`) whose source is distinct from `user`. The atomic
UPDATE returns whether a row changed. A business rejection becomes
`success=false, reason=user_locked_or_out_of_scope`, with one fixed
`dream_promote_skipped` event; it neither retries nor changes Dream statistics.
Database infrastructure failures retain the existing Dream error path.

Retirement keeps its SELECT, configuration and age cutoff. Its UPDATE rechecks
that each selected row is still permanent and still auto/dream-locked, then uses
`RETURNING id` for the count, titles and log. Thus a user lock applied after
selection survives the write. Age is still evaluated at SELECT time; refreshing
last_accessed after selection is outside this protection. No historical data is
rewritten. The seven guards include a simulated stale SELECT with real PG writes;
that case does not claim two-connection concurrency scheduling.

## Project memory: where extraction reads and writes (KIWI-PROJ-02)

### Why

Three rules, in order of weight. They are the product intent; the implementation is judged against them, not the other way round.

1. **What is extracted inside a project stays in that project.** It never becomes a global memory. This is a hard rule with no switch: a user who separates work, daily life and fiction into projects must be able to rely on the separation without configuring anything. The rule has one precondition, the event ledger gate (`memory_event_ledger_write_enabled`, default on). It is enforced from the scope recorded on each ledger row, and rows written while the gate is off carry none, so for turns written in that period global extraction cannot tell project words apart and reads them (see *Switches* below).
2. **A sentence belongs to where it was said.** Moving a conversation out of a project later does not move the memories already stored, and the turns it had inside the project never feed global extraction. Attribution is therefore taken from each ledger row at the time it was written, not from the conversation's current project.
3. Whether a project also *sees* the shared global base is a separate, per-project choice planned for a later release. Today every live project reads the shared base plus its own layer.

Before this change, extraction material was "the latest N ledger rows" regardless of scope, so a global extraction could read project turns inside its window and store them as global memories. Project turns themselves were never extracted.

### Reading the ledger by scope

`database.get_recent_conversation` and `snapshot_recent_conversation` accept a keyword-only `ledger_scope`:

| `ledger_scope` | Rows read | Used by |
|---|---|---|
| `("global", None)` | `scope_known = TRUE AND project_id IS NULL` | global extraction |
| `("live_project", id)` | `scope_known = TRUE AND project_id = id` | extraction inside that project |
| `("global_or_unknown", None)` | everything except rows known to belong to a project | global extraction while the ledger gate is off |
| omitted | every row (the previous signature and meaning) | no production caller |

The filter is part of the same single SELECT that reads bodies, source revisions and the reset generation, so the snapshot contract of W2-04 is unchanged, and `LIMIT` counts rows after filtering. An invalid scope raises `ValueError`. `main._extraction_ledger_scope` is the one place that chooses the scope for an extraction.

### Which scope a regenerated turn is written with

`/v1/chat/completions` is the only entry that writes the ledger, in two forms. A new turn is written with the scope the request resolved to before any prompt work. A regenerate (`is_regenerate`) replaces the answer of the conversation's latest turn, and that turn may have been written before the conversation was moved. Whatever a client offers on top (continuing a reply, editing and resending, switching between versions, branching) reaches the ledger as one of these two forms or not at all.

- **The conversation is in a project now** (the request's ledger scope is a project): the whole turn, question and new answer, is written into that project. The new answer was produced there, with that project's instructions, files and memories. Inheriting the turn's old scope would record it as global (conversation moved from global into a project) or as another project's (moved between projects), and the next extraction of that scope would carry the project's material out. This is rule 2 applied to the answer: it belongs to where it was written.
- **The question moves with the answer.** A turn is the unit extraction reads, and its rows always share one scope (the reconciler reports a `scope_split` otherwise). Regenerating is doing the turn again where the conversation is now; moving the answer alone would leave a question without an answer in one scope and an answer without its question in the other. Earlier turns of the conversation are not touched.
- **The conversation is not in a project now** (global, or a project claim that cannot be verified): the turn keeps the scope it was written with. A turn asked inside a project stays that project's after the conversation has left it, so regenerating never turns project words global. Here rule 1 takes precedence over a literal reading of rule 2.
- **A turn without a turn anchor** (written while the ledger gate was off, or before the upgrade) has no scope and keeps none; the new answer is written without scope as well. Rows of unknown scope feed nothing while the gate is on.

A turn can therefore move from global into a project, or from one project to another, and never back to global. A conversation whose project has been deleted counts as "in a project" here, as it does for a new turn: the turn is recorded under that project and read by no one. Before this change the answer always inherited the turn's scope; `T-W2-03-8` asserted that and now asserts the rule above.

### Extraction

- **Global turn** (`context_mode = global`): material is `("global", None)`. The "existing memories" pool given to the extraction model is the search result for the turn plus the 30 most recent *global* memories.
- **Live project turn**: material is `("live_project", id)`, results are saved with that `project_id`, and the pool is the project-visible search result (shared base plus the project) plus the project's 30 most recent memories. Duplicate and contradiction handling use the same project-visible set as before.
- **Quarantined project turn** (deleted or unverified project): unchanged, `skip_unverified`, nothing is read.
- **Cadence.** The global counter advances on global turns only. Each project has its own counter (in process memory, keyed by project ID); a trigger word extracts immediately in the turn's own scope without resetting counters; a regenerated turn does not advance any counter; a failed extraction re-arms only its own scope. Two limits that global extraction has always had apply to projects as well: the retry reads the same window (the latest `2 × extract_interval` rows of the scope), so the oldest turn of the failed batch drops out; and an extraction that raises instead of returning a failure does not re-arm.
- **Switches.** `project_memory_extract_enabled` (site-wide, default on) turns project extraction off again: project turns answer `skip_project` as in 1.x. Project extraction also requires `memory_event_ledger_write_enabled`, because rows written with that gate off carry no scope. `project_memory_extract_enabled` does not affect the global filter. The ledger gate does: with it off, global extraction reads `("global_or_unknown", None)`. It cannot tell unattributed rows apart, so a project turn written during that period is read and rule 1 does not hold for it; rows recorded as unknown while the gate was on (an unverifiable project claim) are read in that state too. Rows already recorded as a project's remain excluded, and turning the gate back on excludes the unattributed rows again.
- **Manual extraction.** `POST /admin/extract-now` uses the same scopes: no `project_id` (absent, `null` or empty string) extracts global; a `project_id` must name an existing project, otherwise the answer is 400 `invalid_project_id` and nothing is read (a value containing NUL included). A body that is not a JSON object is answered with 400 `invalid_request` instead of being read as "no project". If a source row is deleted while the model is working, the material is read a second time with the same scope.

### Other consumers of fragments

- `GET /debug/memories`: `scope=global` lists global memories only; `project_id=<id>` lists (or, with `q`, searches) that project only; both together, an unknown `scope`, or a `scope` / `project_id` that is present but blank, answer 400 `invalid_request`. A search with `project_id` is narrowed to that project inside the query (`search_memories(..., project_only=True)`), so the page size and recall tracking apply to that project's rows only; asking `search_memories` for `project_only` without a project id raises instead of searching the global scope. `category_id` and `min_importance` are part of the query in the same way, for global and project searches, through the keyword route and the vector route. (With `offset`, recall is still recorded on the rows that were paged past; that predates this ticket.) Without either parameter the response is what it was: the list spans every scope and search is global. Every row carries `project_id`. A `project_id` containing NUL answers 400 `invalid_request`. A `category_id` or `min_importance` outside the database's integer range is answered as a row-by-row comparison would: no category has such an id and no memory is that important, so the page is empty, and a minimum below the range filters nothing.
- Public MCP `get_recent` and `search_memory` request `scope=global`. This supersedes the statement in the W2-05b section above that public MCP functions keep their previous contract: neither tool lists project memories. The tool schemas are unchanged.
- The manual daily digest (`/admin/daily-digest`, MCP `trigger_digest`) and the fragment outline of calendar day pages read global fragments only. Project fragments are neither merged into global digests nor marked as digested.
- Backup: `memories.json` entries carry `project_id`. On restore, a missing key, `null` or an empty string means global; a non-blank string of at most 128 characters is kept as written even when no such project exists in the target (the memory is then read by no conversation, and never becomes global); any other value skips that memory.

### What is not done

No backfill of earlier project conversations and no detection of project content that had already reached global memory. No per-project digest, cleanup or Dream. Deleting a project does not delete its memories. The panel does not yet filter or label memories by project. Calendar day pages still read chat history by the conversation's current project. See [KNOWN_ISSUES](../KNOWN_ISSUES.md#kiwi-proj-02).

### Ownership (for a future multi-user layout)

| Item | Kind | Owner |
|---|---|---|
| `project_memory_extract_enabled` | configuration key | site (one value for the whole deployment) |
| per-project cadence counters | in-process state | user (must gain a user dimension when users are separated) |
| `scope` / `project_id` on `GET /debug/memories` | request parameters | not persisted |

No table, column or background task is added.

### Evidence

`scripts/test_kiwi_proj_02.py` (218 assertions on real PostgreSQL 16; the extraction model, embedding and providers are faked, and assertions are made on the material actually handed to the extraction model) and `scripts/kiwi_proj_02_knives.py` with its ledger `docs/acceptance/evidence/kiwi_proj_02_knives.json` (101 mutations: 36 remove a filter, validation or column, 10 make a filter take too much away, 11 cover the search scope, 21 cover search with vectors on and the category and importance filters, 6 cover the scope of a regenerated turn, 8 cover values the database cannot hold and bodies that are not an object, 9 cover what an independent review found unguarded: the second reading of the material, what a project batch may replace or be compared with, the comparison pool, an unstorable backup entry and `scope=all` with a project). Two earlier arms that asserted "a live project turn skips extraction" (`T-W2-03-23` and the W2-05 extraction arm) are reversed, `T-W2-03-8` now asserts where a regenerated turn is written instead of plain inheritance, and three frozen fingerprints are reissued (the `mcp_server.py` blob twice and the `debug_memories` handler hash four times, after the search and parameter changes) (`snapshot_recent_conversation` in `T-W2-05-10`; the `mcp_server.py` blob and the `debug_memories` handler hash in the W2-05b baseline fixture).
