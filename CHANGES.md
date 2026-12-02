# Changelog

## Final round: data flow, Utility rule, JS objects

- Waves follow data flow: a procedure that writes a table now migrates before every object that reads it (previously a view and the loader that fills its table could share a wave). Calls and references stay hard ordering; a data-flow edge that would close a loop is dropped instead of creating a cycle, and a call always wins over data flow
- Utility: a procedure that reads tables and writes tables (a loader) is never Utility, however many callers it has; log writers and read-only checks still are
- JS: `m.sql` reads only the objects `m` can be (an object variable, a list element via `[i]`, `for...of`, `.forEach`, `.push`), so an unused `{sql: ...}` elsewhere in the body no longer adds tables; a spread, computed key, method, `xs[i] = ...`/`unshift`/`splice`, or any assignment to the property falls back to every value, as before. `o['sql'] = ...` is now read too
- Verified, not in the suite: 9,000 generated object/list programs (no leak from unused lists, no crash) and 9,000 more general JS programs; 2,200-object scale check, waves endpoint as fast as before
- Sample dataset: SP_LOAD_FACT_INVENTORY goes from Utility to Transformation; waves 31/30/6/3/3 become 31/13/9/4/10/3/3; edges and dynamic flags unchanged
- Tests: 270 total

## Round 5: cross-browser, API docs, adversarial pass

- Status: saving the status an object already has no longer writes a "Migrated → Migrated" history entry (the response says `"changed": false`)
- API: an object whose name ends in `/history` (e.g. `REPORT/history`) opens itself instead of returning `REPORT`'s history; the raw path tells `%2F` from a real `/`
- Split: a line that only mentions `CALL` inside a message or comment stays in the LOGIC node (one rule, `SQLAnalyzer.is_call_line`, for the split, the preview and call detection)
- Inventory: virtual rows show why their status is locked ("Split from X: unsplit to change") as text, not only on hover
- Verified, not in the suite: full walkthrough, touch graph and hostile names in Chrome, Firefox and WebKit (Safari's engine), no errors and identical results; Swagger "Try it out" (GET, PATCH with a body, a name with `/`) works offline in all three; 9,000 generated JS procedures: no crash, fallback, invented, truncated or commented-out table
- Sample dataset: no analysis changes (73/73)
- Tests: 245 total

## Helpers, names with '/', touch graph

- JS: a helper function's parameters take the arguments of every call (`function run(sql)`, `const exec = (q) => ...`, `obj.go = function (q)`), so SQL routed through a helper is analyzed; expression-bodied arrows are scopes too; a helper that is never called stays dynamic
- SQL: a `CALL` inside a string literal counts only when the string is itself a CALL statement (`EXECUTE IMMEDIATE 'CALL ...'`); `'step 3: CALL X failed'` is text
- API: object names may contain `/` (`/objects/{name:path}`, split, unsplit, preview, history); previously such objects returned 404
- Graph on touch screens: the first tap shows the node summary ("Tap again to open"), a second tap opens the code, tapping elsewhere dismisses it; taps pick the nearest node within 22 screen pixels at any zoom (a hit on a node's shape wins); double-tap zoom is off; the tooltip stays inside the viewport. Mouse behaviour is unchanged
- Sample dataset: no analysis changes (73/73 identical to the previous commit)
- Tests: 241 total

## JS: SQL held in variables

- `sqlText: q` now resolves `q` to every string assigned to it (`var`/`let`/`const`, reassignment, `+=`, `+` concatenation; double, single and backtick quotes); `snowflake.createStatement` and `snowflake.execute` alike
- Runtime parts (`${...}`, non-literal operands, unresolvable expressions) become a placeholder; any table touching it is dropped whole, never truncated; `has_dynamic_sql` is set only when a statement really contains one
- SQL and `CALL`s inside JS comments are ignored
- (first commit) Inline `sqlText: "..."` path unchanged; sample-dataset results unchanged (73/73 identical); superseded below
- Hardening: `q = q + ...` is an append; `\xHH`, `\uHHHH`, `\u{...}` escapes and line continuations are decoded; quoted `"sqlText"` keys, the `{sqlText}` shorthand and parenthesized concatenations are resolved; an unterminated string is never trusted
- Hardening: a resolver failure is logged and the procedure keeps its previous analysis instead of breaking the import; chained assignments (`a = b = ...`) scan linearly (20,000-deep chain: 39 s to 0.3 s); bodies over 2 MB are flagged dynamic without resolution
- Resolution moved to `backend/services/js_sql.py` and extended: known variables inside concatenations, ternaries (both branches), array elements (`[i]`, `for...of`, `.forEach`/`.map` callbacks, `.push`), object properties (`m.sql`), `.replace`/`.replaceAll`/`.toUpperCase`/`.toLowerCase`/`.trim`/`.concat`; function, parameter and `let`/`const` block scoping; regex literals are skipped when stripping comments
- Inline `sqlText: "..." + x` concatenations are evaluated whole (previously only the first string was read); a statement assembled from non-literal parts counts as dynamic SQL even when its values are known
- `CREATE TABLE ... AS SELECT` inside JS is a write; a name sqlglot cuts short (`DW.INNER` read as a JOIN keyword) is dropped instead of becoming `DW.`; CALL detection skips the full parse on bodies over 200 KB (3 MB body: 69 s to 1.6 s)
- Sample dataset: SP_JS_GENERATE_REPORT and SP_JS_MULTI_TABLE_SYNC gain their tables; SP_JS_ERROR_HANDLER, SP_JS_PARTITION_CLEANUP and SP_JS_VALIDATE_SCHEMA are now flagged dynamic; waves 32/29/6/3/3 become 31/30/6/3/3; graph edges 106 to 115; categories unchanged
- Tests: 229 total

## Pre-defense deep test, round 3

- Analyzer: comment stripping is string-aware (SQL `'a--b'`, `'/*'` and JS `"http://..."` no longer delete real code); sample-dataset results unchanged
- Dashboard: object names travel in `data-*` attributes with one delegated click handler (apostrophes and backslashes in names broke inline `onclick`)
- Category filter keeps its selection after split/unsplit; a status change re-renders the filtered table and reports network errors
- Code viewer: the newest request wins and it opens scrolled to the top; the graph stops the previous force simulation before rebuilding
- Scale check (not in the suite): 2,200 synthetic objects import in 3.4 s, API responses under 70 ms, page ready in 0.9 s, full dependency graph stays responsive
- Known limit: an object name containing `/` cannot be opened (it splits the URL path)
- Tests: 196 total

## Pre-defense deep test, round 2

- History timestamps are sent as UTC with an offset, so the dashboard shows local time (were off by the UTC offset)
- `.dockerignore` keeps proprietary inputs, local databases and `kpi/` out of images; containers import the sample data before serving
- Analyzer: audit columns such as `ETL_UPDATED_AT` no longer trigger "ETL Control"; concatenated dynamic SQL no longer yields a bogus `DW.` table; `CREATE TABLE ... AS` counts as a write
- Clusters: tables read or written by any object are no longer listed as orphans (STANDALONE held all 31 tables)
- Split nodes: `EXECUTE AS CALLER` is no longer treated as a CALL; LOGIC keeps the parent's reads in the graph; list and detail agree on LOC
- Dashboard: singular "1 object"
- Tests: 187 total

## Pre-defense deep test

- Split nodes work in every view: their detail and history open (Unsplit is reachable from the UI), they appear in migration waves, callers of a split procedure follow its ORCH node, and header totals match inventory rows
- Status is disabled on split nodes (it belongs to the original object) with an explanatory API error
- Dashboard: status changes refresh the migration waves, the graph rebuilds after split/unsplit, Escape closes the code viewer, empty inventory explains how to load data
- Clusters skip split (hidden) objects
- Importer: rejects malformed files with a one-line error instead of a traceback; sqlglot parser warnings no longer flood the console
- Default database path resolves inside the repo, so the app starts from any working directory
- Tests: 10 new split-node tests in `test_phase2.py`, `test_robustness.py` (12) (174 total)

## Pre-defense hardening

- Migration waves now include read dependencies: views and procedures land after the tables and views they read (previously every view sat in Wave 0)
- Call graph: bounded repulsion, centering gravity and zoom-to-fit, so disconnected groups no longer drift off-canvas
- `/docs` serves a vendored Swagger UI 5.17.14; ReDoc disabled (it required a CDN)
- Inline favicon; inventory table and tab bar scroll horizontally on narrow screens
- Pydantic models use `ConfigDict` instead of the deprecated `class Config`
- Tests: `test_offline.py` (5) guards against external assets; wave test for view-after-table (152 total)

## Phase 5 — Release hygiene

- Added `evaluate_corpus.py`: standalone analyzer that prints summary stats without importing to a database
- Updated `README.md` with accurate architecture, API endpoints, test counts, and feature descriptions
- Reviewed `.gitignore`: proprietary files excluded, vendor assets included
- Added `CHANGES.md` (this file)

## Phase 4 — Missing UI scope

### New API endpoints
- `GET /api/waves` — topological sort using Kahn's algorithm, returns migration waves and detected cycles
- `GET /api/objects/{name}/history` — change log entries for a named object

### Dashboard enhancements
- **Migration Order tab** — wave cards showing which objects can migrate in parallel, with cycle detection warnings
- **Language badge** — SQL, JS, SF Script badges in inventory table and detail modal
- **Legacy flags** — `Legacy`, `Refs Legacy`, `Dynamic SQL` flag badges in inventory table and detail modal
- **Split controls** — split/unsplit buttons in the detail modal for Hybrid procedures
- **Change history panel** — shows ChangeLog entries at the bottom of the detail modal
- **Syntax highlighting** — JavaScript procedures highlighted as JS instead of SQL

### Tests added
- `test_phase4.py`: 18 tests covering wave computation, cycle detection, history endpoint, and language/legacy API fields

## Phase 3 — Realistic fictitious dataset

- Expanded `lab_dataset.json` from 43 to 73 objects:
  - 31 procedures (20 SQL, 8 JavaScript, 3 Snowflake Scripting)
  - 11 views (including legacy-referencing and nested CTE views)
  - 31 tables (including 7 new tables for JS procedure targets)
- Added single-quote body procedure (`SP_COMPACT_UPSERT`)
- Added cross-language orchestrator (`SP_MASTER_PIPELINE` calling JS + scripting procs)
- Demonstrated `references_legacy` via `V_SALES_DRIFT_CHECK` referencing `FACT_SALES_BAK`

## Phase 2 — Legacy as a flag, not a category

### Analyzer changes
- Removed "Legacy" from `CATEGORIES` and `VIEW_CATEGORIES` lists
- Added `LEGACY_PATTERNS` class attribute: configurable list of `(regex, label)` tuples
- Added `check_legacy(name, schema_name)` — checks object's own name and schema, not DDL body
- `classify_procedure` and `classify_view` no longer return "Legacy" — they always return a real structural category
- All `analyze_*` methods return `is_legacy`, `legacy_reason`, `references_legacy` fields

### Model changes
- Added `is_legacy` (Boolean), `legacy_reason` (Text), `references_legacy` (Boolean) columns to `SourceObject`

### Import changes
- Second pass after import computes `references_legacy` by checking if any deps/calls/targets reference legacy-named objects

### Tests
- Updated 8 existing legacy tests to assert real categories + `is_legacy` flag
- Added `TestLegacyFlag` class with 7 tests for `check_legacy`, configurable patterns, false positive guards

## Phase 1 — JavaScript procedure support

### Analyzer changes
- Added language detection: `sql`, `javascript`, `snowflake_scripting`
- Added JS string tokenizer: extracts `sqlText:` values from `snowflake.createStatement()` patterns
- Added single-quote delimited body extraction (`AS '...'` with `''` escape handling)
- Added `EXECUTE IMMEDIATE` dynamic SQL detection
- Added MERGE double-counting fix: strip MERGE blocks before counting INSERT/UPDATE/DELETE
- `_strip_comments` preserves `//` comments (needed by JS tokenizer)

### Model changes
- Added `language` (String), `has_dynamic_sql` (Boolean), `parse_method` (String) columns to `SourceObject`

### API changes
- `ObjectResponse` includes `language`, `has_dynamic_sql`, `parse_method` fields

### Tests
- Added `TestLanguageDetection` (8 tests), `TestJavaScriptProcedures` (6 tests), `TestSingleQuoteBody` (3 tests), `TestExecuteImmediate` (2 tests), `TestMergeCount` (2 tests)
