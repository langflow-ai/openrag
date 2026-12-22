# Agent Instructions

This repository ships with **agent skills** that any compliant agent can use to help users install OpenRAG, integrate the SDK, run the local dev stack, and remediate CVEs. The canonical skill files are markdown with YAML frontmatter (the [Agent Skills](https://github.com/anthropics/skills) format), and live under `plugins/openrag/skills/`.

## Available skills

| Skill | File | Purpose |
| --- | --- | --- |
| `openrag_install` | [`plugins/openrag/skills/install/SKILL.md`](plugins/openrag/skills/install/SKILL.md) | Plan and execute a minimal OpenRAG installation, verify locally. |
| `openrag_sdk` | [`plugins/openrag/skills/sdk/SKILL.md`](plugins/openrag/skills/sdk/SKILL.md) | Guide SDK integration (Python, TypeScript, MCP) with code examples. |
| `openrag_dev_stack` | [`plugins/openrag/skills/dev-stack/SKILL.md`](plugins/openrag/skills/dev-stack/SKILL.md) | Start, monitor, restart, or stop the local dev stack (Docker infra + host backend + host frontend). |
| `cve-remediation` | [`plugins/openrag/skills/cve-remediation/SKILL.md`](plugins/openrag/skills/cve-remediation/SKILL.md) | Investigate and remediate CVEs in dependencies and container images. |
| `pr-review` | [`plugins/openrag/skills/pr-review/SKILL.md`](plugins/openrag/skills/pr-review/SKILL.md) | Review a PR or diff and write comments in the standard six-part format (severity, issue, resources, reference implementation, suggested solution, prompt for AI). |

## How to use these skills

Pick the path that matches your agent runtime.

### Claude Code (this repo)

`.claude/skills/` symlinks into the plugin, so after cloning the repo the skills are auto-discovered by Claude Code — invoke with `/install`, `/sdk`, `/dev-stack`, `/cve-remediation`, or `/pr-review`, or let Claude trigger them automatically based on the description fields.

### Claude Code (install globally, any repo)

```
/plugin marketplace add langflow-ai/openrag
/plugin install openrag@openrag
```

### Claude Agent SDK / other skill-aware runtimes

Point your skill loader at `plugins/openrag/skills/`. Each subdirectory is one skill.

### Any other agent (generic)

Read the `SKILL.md` files directly. The frontmatter `description` tells you when the skill is relevant; the body is the instruction set to follow.

## Skill authoring notes

- Skill bodies are intentionally kept agent-neutral. Do not add references to tools or features that only exist in one runtime (for example, do not name specific slash commands, hook systems, or task-tracking tools).
- Claude-Code-specific plumbing belongs in `plugin.json` or `.claude/`, not in `SKILL.md`.
- See `plugins/README.md` for the full layout and distribution model.

## Frontend tests

Two suites live in `frontend/`, and **the file extension names the runner**:

| Pattern | Runner | Command | Needs a backend? |
|---|---|---|---|
| `**/*.test.ts(x)` | Vitest | `npm test` (`test:watch`) | No |
| `tests/**/*.spec.ts` | Playwright | `npx playwright test` | Yes — full Docker stack |

- **Co-locate** Vitest files with their source: `lib/metrics.ts` → `lib/metrics.test.ts`, `components/task-dialog/filters.tsx` → `components/task-dialog/filters.test.tsx`.
- `tests/` is Playwright's `testDir` and holds only `.spec.ts`. Shared Vitest infrastructure lives in `test-utils/`, never in `tests/`.
- Query by accessible role/label/text. Do not assert on class names or add test-only ids — tests should fail on user-visible behaviour changes, not markup refactors.
- Never `vi.mock` a module in `app/api/queries/` or `app/api/mutations/`. Mock the network instead, so the URL, `response.ok` handling, payload shape, and react-query wiring stay under test.
- Use `renderWithProviders` from `test-utils/render.tsx`, not `app/providers.tsx`. The latter monkey-patches `window.fetch` for 401 redirects, and `app/api/get-query-client.ts` memoizes one client per browser process, which leaks cache between tests.

**The provider harness.** `app/layout.tsx` nests eight contexts and 69 of the 124 client components consume at least one of them, so `renderWithProviders` mounts the **real** providers on request and drives their state through MSW:

```tsx
renderWithProviders(<ConnectorCard />, {
  providers: ["auth", "brand", "task"],  // dependencies are added automatically
  auth: authPresets.viewer,              // installs the /api/auth/* handlers
  brand: "ibm",                          // seeds localStorage before mount
  handlers: [http.get("/api/connectors", ...)],  // wins over the auth scenario
});
```

- **Name the contexts the component uses, not the whole tree.** `providers: ["consoleStatus"]` pulls in auth, task, and knowledgeFilter on its own. `providers: "all"` mounts the full layout stack — for page-level tests. Naming two or three keeps failures readable.
- **Auth scenarios live in `test-utils/fixtures/auth.ts`**, one per branch of `checkAuth`: `admin`, `viewer`, `noAuthMode`, `ibmAuthMode`, `unauthenticated`, `rbacDisabled`. Vary one field with `withAuth(preset, {...})` rather than adding a preset per permutation. The three cases that break gates are the ones where "signed in", "allowed", and "has permissions" come apart — no-auth mode grants everything while holding no user, and RBAC-disabled grants everything while holding no permissions.
- **Per-test handlers go in the `handlers` option, not `server.use()`.** The harness installs the auth scenario at render time, which would be prepended over an override set earlier in the test body.
- **Provider state is async** — auth alone is three fetches, so the first paint is always the loading state. Assert with `await screen.findBy…`, never a bare `getBy…` on the first tick (except when you are deliberately asserting the loading state).
- **Fixtures** for `Task`, `TaskFileEntry`, and `Settings` are in `test-utils/fixtures/`. `makeTask()` derives its file counts from the `files` map so they agree; pass counts explicitly only when testing an inconsistent payload.
- **`next/navigation` is mocked globally** in `test-utils/setup.ts` — the one place the "mock the network, not the module" rule does not apply, because it is framework plumbing with no network beneath it. Drive and assert it through `test-utils/router.ts` (`setMockLocation`, `mockRouter.push`). Navigation that must actually re-render a route belongs in Playwright.
- **Default handlers in `test-utils/msw/handlers.ts` cover only what a provider fetches on mount** (`/api/auth/me`, `/api/users/me`, `/api/onboarding-status`, `/api/tasks/enhanced`, `/api/settings`). Anything a *component* fetches belongs in that component's test. Note `/api/auth/me` must always answer: `checkAuth` reschedules itself via `setTimeout` on a 5xx, so an unmocked call does not fail the test — it retries until the test times out.

**Diff coverage gate.** PRs must cover the lines they change: `npm run test:diff-coverage` runs the suite and then `scripts/check-diff-coverage.mjs`, which fails when under 80% of *changed executable lines* are covered. Enforced by the `diff-coverage` job in `test-frontend-unit.yml`.

The gate is on changed **lines**, not changed files — a one-line fix to an untested legacy file is not blocked, but new logic must come with tests. It diffs the merge base against the working tree, so it also reports on uncommitted work locally. Tune with `--threshold` / `--base` or `DIFF_COVERAGE_THRESHOLD` / `DIFF_COVERAGE_BASE`.

There is deliberately **no global coverage threshold** (overall is ~5%). A global floor rewards writing the cheapest tests; the diff gate makes new code carry its own weight, and existing gaps get closed by churn priority instead — target the files git history shows are repeatedly fixed, not the ones that look most complex.

**What does not belong in Vitest.** jsdom has no CSS engine and no layout: `getBoundingClientRect()` returns zeros, and `pointer-events`, `opacity`, and other style-driven guards are never applied. Anything whose behaviour depends on real geometry or real CSS — ag-grid virtualization, `use-stick-to-bottom`, `disabled:pointer-events-none` on a Radix trigger — belongs in Playwright. A component's *disabled attribute* is testable in Vitest; the *click being blocked by CSS* is not.

Design notes and phased rollout: `local/plans/frontend-testing-foundation.md`.

## UI text and translations

The frontend uses `next-intl` with no URL locale prefix; the locale comes from the `NEXT_LOCALE` cookie.

- The root layout reads that cookie and `Accept-Language` on the server, so every page renders per request instead of being prerendered. This is deliberate: it gives the first paint the right language without a flash of English. Don't make the layout static again without moving locale detection to the client.
- The language switcher writes the cookie from the browser and calls `router.refresh()`. Don't replace it with a server action: Next.js rejects server actions when a proxy rewrites `Host` without forwarding `X-Forwarded-Host`. `i18n/request.ts` ignores a cookie that names a locale not in `OPENRAG_UI_LOCALES`.

- Add user-visible strings to `frontend/messages/en/<namespace>.json`. Each file is one top-level namespace named after the file (`settings.json` holds `settings.*`), so PRs for different feature areas don't conflict. The English files are the source of truth. A new namespace needs its file plus an import in `frontend/messages/en/index.ts`, which builds the message types. Other locales mirror the file names under `messages/<locale>/` and may leave files out; missing keys fall back to English.
- Read them with `useTranslations("namespace")` in client components and `getTranslations` in server components. Do not hard-code UI text in JSX.
- Put generic words (Save, Cancel, Delete, Close, Back, Loading...) in `common` and read them with `useTranslations("common")`. Keep a feature key when the wording or context is specific ("Save changes", "Delete connector").
- `app/settings/_components/settings-nav.tsx` is the reference conversion; copy its pattern. In tests, pass `i18n: { locale, messages, enabledLocales }` to `renderWithProviders`.
- A Biome GritQL plugin (`frontend/biome-plugins/no-literal-ui-text.grit`) flags literal text in JSX. It is applied through an override in `frontend/biome.json`, which excludes files that are not yet converted. When you convert a file, remove it from that list (regenerate with `node scripts/list-untranslated-files.mjs`) so the list only shrinks. A test in `scripts/list-untranslated-files.test.ts` fails when the list and the script's output differ.
- Messages are ICU: `"versionValue": "v{version}"` is read as `t("versionValue", { version })`. Use `{count, plural, one {# file} other {# files}}` for plurals and `t.rich` for embedded markup.
- `app/global-error.tsx` renders its own `<html>` outside the provider, so never call `useTranslations` there.
- When you convert a component, switch its test from plain RTL `render` to `renderWithProviders`; without the provider the translation hooks throw.
- The lint rule only sees JSX text and the `placeholder`, `title`, `label`, `aria-label` and `alt` props (string, template or ternary/`&&` forms). Strings outside JSX (toasts, module constants, aria text built in code) are not linted, so convert them by hand.
- Only components and hooks can read translations. A mutation hook calls `useTranslations` at its top and uses `t` in its `onSuccess`/`onError` toasts. A plain function in `lib/` that shows text becomes a hook that returns the function (`hooks/use-limit-search-input.ts` is the example), or takes the already-translated text from its caller. Text from the backend (`err.message`) is not translated here.
- Format dates and numbers with `useFormatter()` (`getFormatter` on the server), never `toLocaleString()`/`toLocaleDateString()` or `Intl.*` directly, so they follow the UI language. Use a named format from `frontend/i18n/formats.ts`: `format.dateTime(date, "date")`. Add a name there rather than passing one-off options. `app/settings/_components/api-keys-section.tsx` is the example.
- Dates render in the browser's time zone. `components/time-zone-sync.tsx` saves it in the `NEXT_TIMEZONE` cookie and `i18n/request.ts` reads it, so the server renders the same text as the browser; until the cookie exists the zone is UTC. `renderWithProviders` uses UTC unless a test passes `i18n: { timeZone }`.
- When a module-level table holds labels, store a message key, not text, and type the field as in `settings-nav.tsx` (`keyof Messages["settings"]["nav"]`).
- `npm run i18n:check` (also a CI job) reports keys missing from other locales as warnings and fails on keys that are not in the English files.
- `OPENRAG_UI_LOCALES` (comma-separated, default `en`) sets which locales the language switcher offers. It is read on the server at request time. `fr` stays hidden until it is listed, and should not be enabled by default until the French translation is complete.

## Operational constraints

**Single-worker only (until Redis cache lands).** The RBAC permission cache and OAuth-subject→DB-id cache are both per-process (`cachetools.TTLCache`). Running with multiple uvicorn workers or multiple helm replicas means a role grant or revoke takes effect in only one process; the others serve stale permissions for up to `OPENRAG_PERM_CACHE_TTL` seconds (default 60). The startup event in `src/main.py` enforces `UVICORN_WORKERS<=1` and `CACHE_BACKEND=memory` and hard-fails otherwise. To horizontally scale, swap the cache to Redis first.

**Filter membership survives a lost worker.** Ingests that carry `filter_ids` (or replace a document that was in a filter) save their intent in the `collection_membership_intent` table before the task starts; the request fails if it cannot be saved. The ingest process records the document it wrote as each file finishes, and the outcome after labeling (`applied`, or `abandoned` for failed/cancelled files). `TaskService` runs `services.membership_ledger.reconcile_pending` 60s after startup and every 10 minutes, finishing rows that no live task owns; its writes are idempotent. Rows are abandoned after `OPENRAG_MEMBERSHIP_MAX_ATTEMPTS` (default 5) failed passes, and a plain upload that never recorded a document id is abandoned rather than matched by filename.

**RBAC is opt-in.** `OPENRAG_RBAC_ENFORCE` defaults to `false`, which makes OpenRAG behave like the pre-RBAC release: every authenticated user has full access; API-key role overrides are also bypassed. To turn the permissions system on (admin/developer/user/viewer roles, `require_permission` gates, audit denials), set `OPENRAG_RBAC_ENFORCE=true`. Available in all `OPENRAG_RUN_MODE` values — operators own the trade-off. The startup event logs the enforcement state on every boot.

**Dev-local with backend on host.** When you run `make dev-local-cpu` (or `dev-local`) and then `make backend` on the host, OpenSearch needs to resolve `openrag-backend` to the host machine so it can fetch JWKS for OIDC validation. Langflow also needs that name for backend ingest callbacks. The base `docker-compose.yml` does NOT add this alias — it would break CI, where the backend is a docker-compose service. To enable the host-backend mode, layer the override file:

```bash
docker compose -f docker-compose.yml -f docker-compose.host-backend.yml up -d opensearch dashboards langflow
make backend     # in another terminal
make frontend    # in another terminal
```

The override only adds `extra_hosts: openrag-backend:host-gateway` to the OpenSearch and Langflow services. Without it, OIDC and ingest callbacks work because docker DNS routes `openrag-backend` to the in-compose backend container.
