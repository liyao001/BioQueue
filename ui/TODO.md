# ui3 follow-ups

- [x] DAG explorer as a JS island (Cytoscape) with ui3 `/dag/graph/` (ui2 `/jobs/dag/` port)
- [x] Job file browser (list/sort/filter/preview/download/delete, offset load-more)
- [x] Job rename (+ dry-run), history, dependents/dependencies
- [x] Bulk terminate / rerun / delete on job monitor
- [x] Bulk / array job creation (batch create from table / array settings)
- [x] New job page parity (clone, combos, parameter scaffold, upload/history pickers)
- [x] Protocol shortcuts
- [x] Workspaces and virtual environments pages
- [x] Compile Tailwind/DaisyUI instead of CDN for production
- [ ] Optional table view for job monitor (card view is the default)
- [ ] Keyboard shortcuts for job monitor
- [x] Inline edit workspace / runner / array setting on cards
- [ ] Samples (`/ui/register-sample/` …) — skipped; see `CHANGELOG.md`
- [ ] Learning / predictions UI — skipped; see `CHANGELOG.md`
- [ ] Share protocol with peer — skipped; see `CHANGELOG.md`

## BioQueue agent integrations (deferred)

Resume after current priorities are complete. Keep permissions and job validation in BioQueue. Build the Python client first so scripts and MCP tools use the same API calls.

### 1. REST API and skill

- [ ] Check API discovery against the [skill](../.agents/skills/bioqueue/SKILL.md) and [endpoint reference](../.agents/skills/bioqueue/reference.md). Document fallback behavior for older servers.
- [ ] Add a repeatable integration test for workspace creation, runner selection, batch submission, progress checks and result retrieval using an isolated test database.

### 2. Python client

- [ ] Build a lightweight client for `/api/v1/` with `BioQueue.from_env()`, timeouts and token redaction.
- [ ] Cover workspaces, runners, protocols, jobs, status summaries, logs, file checks, downloads and dependencies.
- [ ] Handle pagination and safe retries. Preserve idempotency keys across retries, handle partial batches and avoid duplicate jobs.
- [ ] Test a synthetic 1,134-job workload with explicit runner assignment and compact responses. Verify one job per input and matching results.

### 3. MCP server

- [ ] Wrap the Python client in an optional MCP server. Start with local stdio and read-only tools for discovery, monitoring and results.
- [ ] Add clearly labeled tools for submitting jobs, creating workspaces, previewing renames and changing assignments. Test access checks and locked jobs.
- [ ] Verify that the same workflow produces equivalent results through Python and MCP.

### 4. Packaging and documentation

- [ ] Document installation, authentication, examples and troubleshooting for scripts and MCP clients.
- [ ] Update the skill to use MCP or the Python client when available and retain direct HTTP access.
- [ ] Test clean installs and prepare versioned releases of the client, MCP server and skill.
