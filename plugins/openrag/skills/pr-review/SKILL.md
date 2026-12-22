---
name: pr-review
description: Review an OpenRAG pull request or local diff and write review comments in the standard six-part format (severity, issue, resources, reference implementation, suggested solution, prompt for AI). Use when the user asks to "review PR #N", "review this diff/branch", "write review comments", or respond to review feedback.
---

# OpenRAG PR review

Source: "OpenRAG: Agentic PR Workflow Proposal" (section 4 review comment standard, section 8 area focus, section 10 agent instructions). The goal is that every comment is actionable on its own: the author (or their agent) can fix it without a follow-up conversation.

## Process

1. **Get the change.** For a PR, fetch the diff (`gh pr diff <n>` / `gh pr view <n>`, or `https://github.com/<owner>/<repo>/pull/<n>.diff` for public repos). For local work, diff against the merge base. Read the PR description, linked issue, and existing review threads, including bot reviews.
2. **Read the surrounding code**, not just the diff. Check callers of every changed function.
3. **Identify the areas touched** and apply the matching checklist in "Area focus" below.
4. **Verify before claiming.** Run the code or tests when feasible (for example, probe a regex with sample inputs). State what you did not verify (CI status, tests not run).
5. **Write comments** in the six-part format. Only comment on things that matter; skip what linters already enforce. Do not repeat bot findings you agree with; reference them.
6. **Finish with a verdict**: approve, comment, or request changes, plus a short summary of what the PR does and what is out of scope.

Never claim a test passed without running it. Never resolve or dismiss threads on the author's behalf.

## Comment format

Every comment, from a human or an agent, uses these six parts:

| Part | Content |
| --- | --- |
| 1. Severity | Critical, Major, Normal or Minor (definitions below) |
| 2. Issue | What is wrong, where (`file:line`), and the concrete failure scenario or user impact |
| 3. Resources | Links to authoritative external docs that explain why (see the resource library) |
| 4. Reference implementation | Where the same logic is already done correctly, preferably in this repo (`file:line`), otherwise a well-known external project |
| 5. Suggested solution | A concrete fix (suggestion block or code sketch) plus the test that should prove it |
| 6. Prompt for AI | A self-contained prompt the author can paste into their agent: file paths, constraints, tests to add, command to run |

Template:

````markdown
**[Critical | Major | Normal | Minor]** <one-line title>

**Issue**
What is wrong, where (`path/to/file.py:123`), and the concrete failure scenario / user impact.

**Resources**
- <external doc link>

**Reference implementation**
- <path/to/file.py:line, or external link>

**Suggested solution**
```suggestion
<proposed code>
```
Test that should prove it: <test file + case>

**Prompt for AI**
> In `<file>`, <what to change and why>. Constraints: <repo rules that apply>.
> Add/update `<test file>` covering <cases>. Run `<command>` and confirm it passes.
````

Rules:
- Cite only links and `file:line` references you have verified exist. If there is no good reference implementation or external source, write "None found" rather than inventing one.
- One issue per comment. Put the severity in the title so it is visible in lists.
- Use a GitHub `suggestion` block only when the fix is a small, self-contained edit to the commented lines.

### Severity

| Level | Synonyms | Meaning | Examples | Merge rule |
| --- | --- | --- | --- | --- |
| Critical | Showstopper, S1 | Core feature or system failure, no workaround, halts release | Crash on launch, login impossible, data corruption or loss | Must be fixed before merge; only the reviewer resolves the thread |
| Major | High, S2 | Major functionality broken, partial workaround may exist | Security vulnerability, core flow failing | Fix, or reviewer signs off in the thread |
| Normal | Medium, S3 | Non-core feature affected, workaround exists | Filtering broken, minor performance degradation | Fix now or link a follow-up issue |
| Minor | Low, S4 | Cosmetic or low impact | Typos, misalignment, rare edge cases | Optional; author decides |

### Resolution rules

- Critical and Major threads are resolved by the reviewer, not the author.
- AI-reviewer findings (CodeRabbit, Bugbot) must be fixed or answered with a reason; no silent resolution.
- A reply to a fixed comment links the commit ("Fixed in abc1234").
- Disagreement after two rounds moves to a short call; write the outcome back into the thread.
- Re-review: look only at the delta since the last review unless the change was structural. Authors post a "Changes since last review" summary: threads addressed with commit links, anything declined with the reason, new tests added.

## Worked example

````markdown
**[Major]** Keyword-only mode skips the ACL filter

**Issue**
In `src/services/search_service.py` the `search_mode == "keyword"` branch builds its bool query
without the `allowed_principals` filter, so a user can retrieve chunks from documents they cannot access.

**Resources**
- OpenSearch document-level security: https://docs.opensearch.org/latest/security/access-control/document-level-security/
- OpenSearch bool query (filter context): https://docs.opensearch.org/latest/query-dsl/compound/bool/

**Reference implementation**
- The hybrid branch in the same function applies the filter for every mode.
- Principal model: `src/utils/acl_utils.py`; tests: `tests/integration/core/test_group_acl_dls.py`

**Suggested solution**
Apply the same access filter in the shared query builder so all three modes inherit it.
Add a parametrised test over hybrid / vector / keyword asserting a non-member gets 0 hits.

**Prompt for AI**
> In `src/services/search_service.py`, move the ACL filter into the code path shared by all
> `search_mode` values. Add a test parametrised over ["hybrid","vector","keyword"] in
> `tests/integration/core/test_group_acl_dls.py` proving a non-member sees no results.
````

## Self-review checklist (also use as a reviewer)

Repository rules (from `AGENTS.md` and `.coderabbit.yaml`):
- Logging uses `get_logger` from `utils.logging_config`; no stdlib `logging` imports.
- `os.environ` / `os.getenv` read only in `src/config/settings.py`.
- New services are created in the lifespan block and injected via `src/dependencies.py`, not instantiated in route handlers.
- No business logic in route handlers; public/stable endpoints live under `src/api/v1/`.
- Every new or changed route has `require_permission(...)` or a stated reason it is public.
- Nothing assumes more than one uvicorn worker (per-process `TTLCache`).
- Frontend: no `vi.mock` of `app/api/queries/` or `app/api/mutations/`; network mocked with MSW; `renderWithProviders` used; queries by role / label / text; UI strings in `messages/en/*.json`.
- Credentials and tokens never logged or returned in error bodies.
- Every bug fix ships a regression test at the lowest layer that reproduces it.

## Area focus

Apply the section for each area the diff touches. Also check the run-mode x RBAC matrix: feature flags are AND-ed with `OPENRAG_RUN_MODE`, and RBAC is opt-in via `OPENRAG_RBAC_ENFORCE`; most "works on my machine" bugs come from testing one combination only.

**Search and retrieval** (`src/api/search.py`, `src/api/v1/search.py`, `src/services/search_service.py`, `src/utils/opensearch_utils.py`, `flows/`)
- Access filters (allowed principals / DLS) apply on every mode: hybrid, vector, keyword.
- `filter_ids` / knowledge-filter resolution behaves the same across UI, REST v1, SDK and MCP.
- Index mapping and embedding-model field changes work with existing indices, or a migration / re-index path is documented.
- Scoring changes come with an eval run, not intuition.
- Date-range filtering respects `OPENRAG_DATE_RANGE_V2_ENABLED` and run mode.
- Tests: parametrised unit tests per `search_mode`; `tests/integration/core/test_group_acl_dls.py`; `frontend/tests/core/search.spec.ts`; `tests/integration/sdk/test_search.py`.

**RBAC and auth** (`src/auth/**`, `src/services/api_key_service.py`, `src/services/auth_service.py`, `src/api/oidc.py`)
- Narrowest permission on every route (for example `kf:edit:own`, not an admin permission).
- Correct with `OPENRAG_RBAC_ENFORCE` false (all authenticated users have full access, API-key overrides bypassed) and true.
- Denials audited; errors do not leak permission details.
- No-auth mode, IBM auth mode and RBAC-disabled mode are where "signed in", "allowed" and "has permissions" diverge. Check all three.
- No cross-process cache invalidation assumptions (`OPENRAG_PERM_CACHE_TTL`).
- New permissions added to the catalog and seeded idempotently.
- Tests: per role (admin / developer / user / viewer); `tests/unit/dependencies/test_require_permission.py`, `test_rbac_kill_switch.py`; frontend `authPresets` / `withAuth`.

**SDK, public API and MCP** (`src/api/v1/**`, `sdks/python/`, `sdks/typescript/`, `src/mcp_http/`, `sdks/mcp/`)
- `/api/v1` changes are backward compatible, or marked breaking with a migration note.
- Python and TypeScript SDKs change together: names, parameters, defaults, error classes.
- HTTP status to error mapping matches `OpenRAGError` and subclasses.
- SDK READMEs, API reference and MCP tool list updated; version bump follows semver.
- Tests: `tests/integration/sdk/*`, `sdks/typescript/tests`, `sdks/python/tests`.

**Feature flags** (`src/config/settings.py`, `src/utils/*_flag.py`, `frontend/lib/date-range-filter.ts`, `.env.example`)
- Default off; read only in `config/settings.py`, per call.
- Run-mode eligibility explicit in a `utils/*_flag.py` module.
- Frontend gate mirrors the backend gate exactly.
- Tests for flag on and off in each eligible and ineligible run mode.
- Documented in `.env.example`; cleanup issue exists; rollback note says a restart is needed.

**Connectors, ACL, DLS** (`src/connectors/**`, `src/services/dls_principal_service.py`, `src/services/group_acl_service.py`, `src/utils/acl_utils.py`)
- Subclass `connectors/base.py`; register through `connectors/service.py`.
- Credentials never logged; errors surface cleanly to the UI.
- Pagination, rate limiting and partial failures handled; source ACLs preserved into DLS principals.
- Tests: `tests/unit/connectors/`, `tests/integration/core/test_group_acl_dls.py`.

**Ingestion, flows, Docling** (`flows/*.json`, `src/api/langflow_ingest.py`, `src/services/langflow_*`, `src/services/docling_*`)
- Flow JSON compatible with the pinned Langflow image.
- Retry, skip-failed and partial-failure paths covered.
- Docling compatibility job passes.

**Database migrations** (`alembic/versions/`, `src/db/`)
- Downgrade implemented and tested; safe on existing data (no destructive change without backfill); long-running migrations flagged.
- Tests: `tests/unit/db/migrations/`, `tests/integration/core/test_runtime_migration.py`.

**Frontend** (`frontend/app`, `components`, `contexts`, `stores`)
- Biome (not ESLint); React Query for server state, Zustand for client state.
- Co-located Vitest; diff coverage at 80%; layout / CSS / virtualisation behaviour belongs in Playwright, not jsdom.
- Screenshots or a recording for visible changes.

**Infra, Docker, operator** (`Dockerfile*`, `docker-compose*.yml`, `kubernetes/operator/`)
- Base compose file keeps working in CI; host-backend mode uses `docker-compose.host-backend.yml`.
- Operator changes follow controller-runtime reconciliation and update status conditions.
- Startup guards (`UVICORN_WORKERS<=1`, `CACHE_BACKEND=memory`) are not weakened.

## Release-window PRs

If the PR is labelled `release-blocker` or `release-candidate` (inside 72 hours of a release tag, or after the release branch is cut), also check:
- Allowed: `fix:`, `docs:`, reverts, and `feat:` only behind a flag that defaults to off.
- Soft cap ~200 changed lines, single area; no dependency bumps, lockfile changes, flow JSON changes or Alembic migrations unless that is the blocker; no refactoring alongside the fix.
- Two human approvals, at least one a CODEOWNER; release owner gives go / no-go.
- Full `test-ci` suite, SDK suite if `src/api/**` or `sdks/**` changed, Playwright core, retrieval eval if search or flows changed, Docling job, zero open Critical / Major findings.
- Revert PR or flag-off path ready; release notes updated.

## External resource library

Prefer primary sources (official docs, specs) over blog posts.

| Area | Sources |
| --- | --- |
| React | react.dev: Rules of Hooks, You Might Not Need an Effect, Keys and lists |
| Next.js | nextjs.org/docs/app: Server and Client Components, Caching, Route Handlers, Middleware |
| Server / client state | TanStack Query (tanstack.com/query), Zustand (zustand.docs.pmnd.rs) |
| Frontend testing | Testing Library, Vitest, MSW, Playwright best practices (playwright.dev/docs/best-practices) |
| UI / accessibility | Radix UI, WAI-ARIA Authoring Practices (w3.org/WAI/ARIA/apg), Tailwind |
| Python backend | FastAPI (dependencies, security, response models), Pydantic v2, pytest / pytest-asyncio |
| Database / migrations | SQLAlchemy, Alembic (autogenerate limits, downgrade) |
| Search | OpenSearch docs (docs.opensearch.org): Query DSL, k-NN, hybrid search, document-level security, mappings |
| Auth / security | OWASP API Security Top 10, OWASP ASVS, OAuth 2.0 (RFC 6749), OpenID Connect Core, JWT BCP (RFC 8725) |
| Feature flags | Martin Fowler "Feature Toggles", OpenFeature (openfeature.dev) |
| SDK / API design | semver.org, Google API Design Guide (cloud.google.com/apis/design), MCP spec (modelcontextprotocol.io) |
| Flows / ingestion | Langflow docs (docs.langflow.org), Docling docs (docling-project.github.io/docling) |
| Infra | Docker build best practices (docs.docker.com/build/building/best-practices), Kubernetes controller-runtime |
| Review practice | Conventional Comments (conventionalcomments.org), Google Engineering Practices: code review |

## Reference implementations in this repo

Point comments at these "golden" examples. Confirm the file and line still exist before citing, because line numbers drift.

| Pattern | Reference | Tests to mirror |
| --- | --- | --- |
| RBAC route gate | `src/api/knowledge_filter.py` (`Depends(require_permission("kf:create"))`) | `tests/unit/dependencies/test_require_permission.py`, `test_rbac_kill_switch.py`, `test_require_api_key_permission.py` |
| Feature flag (backend) | `src/config/settings.py` raw flag + `src/utils/date_range_flag.py` run-mode gate | `tests/unit/utils/test_date_range_flag.py`, `tests/unit/config/test_url_connector_flag.py` |
| Feature flag (frontend mirror) | `frontend/lib/date-range-filter.ts` (`isDateRangeFilterEnabled`) | `frontend/lib/date-range-filter.test.ts` |
| Search modes | `src/services/search_service.py` (hybrid / vector / keyword) | `frontend/tests/core/search.spec.ts`, `tests/integration/sdk/test_search.py` |
| ACL / DLS principals | `src/utils/acl_utils.py` | `tests/integration/core/test_group_acl_dls.py`, `test_shared_flag_dls.py` |
| SDK error hierarchy | `sdks/python/openrag_sdk/exceptions.py` | `tests/integration/sdk/test_errors.py` |
| Diff-coverage gate | `frontend/scripts/check-diff-coverage.mjs` | n/a |
| Frontend provider tests | `frontend/test-utils/render.tsx`, `test-utils/fixtures/auth.ts` | auth presets: admin, viewer, noAuthMode, ibmAuthMode, rbacDisabled |
| Migrations | `alembic/versions/` | `tests/unit/db/migrations/`, `tests/integration/core/test_runtime_migration.py` |

## Output shape

When reviewing a whole PR, reply with:

1. **Verdict** (approve / comment / request changes) and a two-to-three sentence summary of what the PR does.
2. **What was and was not verified** (diff read, tests run, CI status).
3. **Comments** ordered by severity, each in the six-part format. Omit Minor comments if the user asked only for Critical, Major and Normal.
4. **Suggested next steps**, including any tests to add.

When the user asks you to post comments on GitHub, show the drafted comments first and post only after they confirm.
