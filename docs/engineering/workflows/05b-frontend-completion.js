export const meta = {
  name: 'codelens-frontend-completion',
  description: 'CodeLens AI frontend, resumed: the 13 remaining API-layer files, then the shell, hooks and all six feature areas',
  whenToUse: 'Resumes 05-frontend.js after it was stopped mid-wave-1. The 27 UI primitives, types/index.ts and api/endpoints.ts are already on disk and verified — this script must NOT rewrite them.',
  phases: [
    { title: 'API layer' },
    { title: 'Shell + data' },
    { title: 'Features' },
  ],
}

// ---------------------------------------------------------------------------
// RESUMED RUN. `05-frontend.js` was stopped part-way through wave 1. Already on
// disk, verified (tsc clean on both tsconfigs, vitest 15/15, eslint 0 errors)
// and committed as 1ae9142:
//
//   * all 27 components in src/components/ui/  (+ __smoke.test.tsx)
//   * src/types/index.ts      — 98 exports, every API type
//   * src/api/endpoints.ts    — the ENDPOINTS URL map
//
// So `ui-primitives-1`, `ui-primitives-2` are dropped entirely and `api-layer`
// is cut to the 13 files it never wrote. Waves 2 and 3 are byte-identical to
// the original script.
//
// Peak concurrency is 3 (user asked for a maximum of 5). Every agent is a thunk
// (`() => agent(...)`), so each `parallel([...])` is a real barrier — a bare
// `const x = agent(...)` would start immediately and silently break the wave.
// ---------------------------------------------------------------------------
const ROOT = 'C:/Users/abhis/Desktop/project/codeLens'
const SRC = ROOT + '/frontend/src'

const PREAMBLE = `You are building the web dashboard for **CodeLens AI** — a GitHub App that analyses Pull
Requests for bugs, dependency risk and missing tests.

Product framing that should shape every design decision: **the GitHub PR is the primary
interface; this dashboard is the secondary, deeper-investigation surface.** It is a
developer tool, used by engineers reading code and risk. Aim for the density and calm of
Linear / Vercel / GitHub's own UI — information-dense, keyboard-friendly, no marketing
fluff, no gratuitous animation. Dark mode is the primary theme.

Repository root: ${ROOT}
Frontend source: ${SRC}   (path alias \`@/\` -> \`src/\`)

BEFORE WRITING ANY CODE you MUST read:
  1. ${ROOT}/docs/engineering/build-contract.md  — sections 5 (API routes), 6 (response
     shapes) and 12 (frontend layout). NORMATIVE.
  2. ${ROOT}/docs/openapi.json — **the generated OpenAPI document from the running API.**
     The backend is now BUILT and green (463 tests, 93 routes, 39 documented paths, 73
     component schemas). This file is machine-generated from the real FastAPI app, so it is
     the most authoritative description of the wire format that exists — more so than the
     contract or docs/api.md, both of which are prose. Read the component schema for every
     response you consume and mirror its properties **field-for-field, in snake_case**. Do
     NOT camelCase API fields. \`required\` in the schema tells you what is non-optional;
     everything else must be typed optional in TypeScript.
  3. ${ROOT}/backend/app/schemas/*.py — the Pydantic models behind that document, when you
     need the docstring explaining what a field MEANS rather than its type.
  4. ${ROOT}/backend/app/models/enums.py — the exact enum string VALUES.
  5. These already exist — read them and use them, do not duplicate:
       ${SRC}/index.css            (CSS variables: background, foreground, card, popover,
                                    primary, secondary, muted, accent, destructive, border,
                                    input, ring, chart-1..5, risk-*, severity-*, added, removed)
       ${SRC}/lib/utils.ts         (cn)
       ${SRC}/lib/constants.ts     (RISK_LEVELS, SEVERITY_*, RELATIONSHIP_*, SYMBOL_TYPE_ICONS,
                                    LANGUAGE_LABELS, JOB_STAGES, POLL_INTERVAL_MS)
       ${SRC}/lib/format.ts        (formatNumber, formatCompact, formatBytes, formatDuration,
                                    formatRelativeTime, formatPercent, truncateMiddle, formatSha)
       ${SRC}/lib/risk.ts          (riskLevelFromScore, riskColor, severityWeight, sortFindings)
       ${SRC}/types/index.ts       (**98 exports — EVERY API type and enum union.** Already
                                    written and typecheck-clean. NEVER redeclare an API
                                    type; \`import type { Repository, Finding, ... } from
                                    "@/types"\`. If a field you need is genuinely absent,
                                    say so in your report rather than editing this file.)
       ${SRC}/api/endpoints.ts     (\`ENDPOINTS\` — every path, functions where they take
                                    ids, relative to the API base so they carry no
                                    \`/api/v1\` prefix. No URL string literal may appear
                                    anywhere else in the codebase.)
       ${SRC}/components/ui/       (**all 27 Radix primitives already exist** — accordion,
                                    alert, avatar, badge, button, card, checkbox,
                                    collapsible, command, dialog, dropdown-menu, input,
                                    kbd, label, popover, progress, scroll-area, select,
                                    separator, sheet, skeleton, switch, table, tabs,
                                    textarea, toast, tooltip. Import them as
                                    \`@/components/ui/<name>\`. Read the ones you use for
                                    their real prop signatures — do NOT guess, and do NOT
                                    write your own version of one that exists.)
       ${ROOT}/frontend/package.json, tailwind.config.js, vite.config.ts, tsconfig*.json
     If a helper you need already exists there, import it. If constants.ts is missing a
     constant you need, define it locally rather than editing that shared file.

STACK (already pinned in package.json — do not add dependencies):
  React 18 + TypeScript strict + Vite 6, Tailwind 3.4, Radix primitives, lucide-react icons,
  TanStack Query v5 (object form only: \`useQuery({queryKey, queryFn})\`),
  Zustand 5, react-router-dom 6 (\`createBrowserRouter\`), axios,
  \`@xyflow/react\` v12 (NOT reactflow — \`import { ReactFlow } from "@xyflow/react"\` plus
  \`import "@xyflow/react/dist/style.css"\`), \`@monaco-editor/react\`, recharts, date-fns,
  class-variance-authority, clsx + tailwind-merge, cmdk, sonner.

HARD RULES
- Write ONLY the files assigned to you. Other agents are writing sibling files right now.
- COMPLETE, WORKING components. No TODOs, no \`{/* ... */}\` placeholders, no \`any\` unless
  genuinely unavoidable (and then with a comment). TypeScript strict must pass:
  \`noUnusedLocals\` and \`noUncheckedIndexedAccess\` are ON — index access yields \`T | undefined\`,
  so guard it.
- Every list/tree/table view needs its loading, empty and error states. Skeletons, not spinners.
- Accessibility: real \`<button>\`, keyboard focus rings, aria-labels on icon-only buttons.
- No hardcoded colours. Use the semantic Tailwind tokens (\`bg-card\`, \`text-muted-foreground\`,
  \`border-border\`, \`text-risk-high\`, ...) so both themes work.
- Currency/dates/numbers always through \`lib/format\`.

Return a plain-text list of absolute file paths you created, plus notes for other agents
about any shared type or prop contract you defined.`

phase('API layer')

const apiLayer = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: finish the API/data layer. Every feature agent in the next two waves codes
against your modules, so precision matters more than anything else in this workflow.

**THIS IS A RESUMED TASK.** A previous run of this agent was stopped after writing only two
of its fifteen files. Those two are finished, typecheck-clean and committed:

    ${SRC}/types/index.ts     — 98 exports: every enum as a string-union, every response
                                interface, \`Page<T>\`, \`ApiError\`. Field names are snake_case
                                and mirror the Pydantic models.
    ${SRC}/api/endpoints.ts   — \`ENDPOINTS\`, the single source of truth for every path.

**Do NOT create, rewrite, reformat or "improve" either of those two files.** READ THEM FIRST —
in full — then build the remaining thirteen on top of them. Your types come from \`@/types\`
and your URLs come from \`ENDPOINTS\`; you define neither.

Create ONLY these 13 files:
- ${SRC}/api/client.ts
- ${SRC}/api/auth.ts
- ${SRC}/api/repositories.ts
- ${SRC}/api/analysis.ts
- ${SRC}/api/pullRequests.ts
- ${SRC}/api/graph.ts
- ${SRC}/api/search.ts
- ${SRC}/api/impact.ts
- ${SRC}/api/assistant.ts
- ${SRC}/api/github.ts
- ${SRC}/api/index.ts
- ${SRC}/app/query-client.ts
- ${SRC}/app/query-keys.ts

api/client.ts:
- an axios instance with \`baseURL = import.meta.env.VITE_API_URL ?? "/api/v1"\`, 30s timeout;
- a request interceptor attaching \`Authorization: Bearer <token>\` from the auth store
  (import the token getter lazily to avoid a circular import — read it from localStorage
  directly via the same key the store persists under, \`codelens-auth\`, and document that
  the shape is Zustand-persist's \`{ state: { token, user, isAuthenticated }, version }\`
  so the shell agent writing \`authStore\` can keep it stable);
- a response interceptor that unwraps \`response.data\`, converts an \`ApiError\` body into a
  thrown \`ApiRequestError\` (class with status, code, message, details), and on **401**
  clears the persisted auth and redirects to \`/login\` (but NOT for the login request itself);
- \`export const api\` plus typed helpers \`get<T>\`, \`post<T>\`, \`patch<T>\`, \`del<T>\`;
- \`export function subscribeToJob(jobId, handlers)\` using \`EventSource\` against
  \`\${base}/jobs/\${jobId}/events\`, returning an unsubscribe function — the SSE progress
  stream. nginx disables response buffering for exactly that path and the server sends a
  heartbeat at least every ~60s, so treat a long silence as a dropped connection rather
  than a finished job. Fall back gracefully if EventSource is unavailable.

api/*.ts — one thin, fully typed function per endpoint, taking and returning the types from
\`@/types\` and getting its path from \`ENDPOINTS\`. \`api/index.ts\` re-exports them as
namespaces (\`export * as repositories from "./repositories"\`) plus the client helpers.

app/query-keys.ts — a hierarchical, typed key factory:
  \`repositories.all\`, \`repositories.list(params)\`, \`repositories.detail(id)\`,
  \`repositories.health(id)\`, \`repositories.hotspots(id)\`, \`repositories.graph(id, params)\`,
  \`repositories.symbols(id, params)\`, \`repositories.files(id)\`, \`repositories.file(id, path)\`,
  \`pullRequests.list(repoId, params)\`, \`pullRequests.detail(id)\`, \`pullRequests.findings(id)\`,
  \`pullRequests.risk(id)\`, \`jobs.detail(id)\`, \`search(...)\`, \`impact(...)\`,
  \`conversations(...)\`, \`auth.me\`.
  Every key must start with a stable literal so \`invalidateQueries({queryKey: repositories.all})\`
  works. Use \`as const\`.

app/query-client.ts — a configured QueryClient: staleTime 30s, gcTime 5min, retry 1 (but
never retry a 4xx), refetchOnWindowFocus false, and a global \`onError\` that raises a
\`toast.error\` with the API error message.

SELF-CHECK before you report — you are the foundation for eight agents that cannot see your
work, so verify it rather than assuming:
  cd ${ROOT}/frontend && npx tsc --noEmit -p tsconfig.app.json
It must be clean. Files written by other waves do not exist yet, so every error you see is
yours. Then list the 13 paths you created and note anything the shell/hooks agents must
match — especially the localStorage key and persisted shape, the \`ApiRequestError\` surface,
and the exact \`subscribeToJob\` handler signature.`, { label: 'api-layer', phase: 'API layer' })

phase('Shell + data')

const shell = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the application shell, routing and global state.

Create ONLY:
- ${SRC}/main.tsx
- ${SRC}/App.tsx
- ${SRC}/app/providers.tsx
- ${SRC}/app/router.tsx
- ${SRC}/stores/authStore.ts
- ${SRC}/stores/uiStore.ts
- ${SRC}/components/layout/AppShell.tsx
- ${SRC}/components/layout/Sidebar.tsx
- ${SRC}/components/layout/TopBar.tsx
- ${SRC}/components/layout/RepositoryNav.tsx
- ${SRC}/components/layout/CommandPalette.tsx
- ${SRC}/components/common/ErrorBoundary.tsx
- ${SRC}/hooks/useTheme.ts
- ${SRC}/hooks/useDebounce.ts
- ${SRC}/pages/LoginPage.tsx
- ${SRC}/pages/NotFoundPage.tsx
- ${SRC}/pages/SettingsPage.tsx

- \`authStore\`: Zustand with \`persist\` middleware (localStorage key \`codelens-auth\`)
  holding { token, user, isAuthenticated }, actions login/logout/setUser. The API client
  reads the same localStorage key — keep the shape documented and stable.
- \`uiStore\`: sidebar collapsed, theme ("light"|"dark"|"system"), command palette open,
  last visited repository id. Persisted.
- \`router.tsx\`: \`createBrowserRouter\` with the exact routes from build-contract section 12.
  A \`<RequireAuth>\` wrapper redirects to /login preserving \`from\`. Repository-scoped routes
  nest under an \`AppShell\` layout route that also renders \`RepositoryNav\`. Use
  \`React.lazy\` + \`<Suspense>\` for the three heavy routes (architecture, code explorer,
  assistant) so Monaco and xyflow are not in the initial bundle — that is a real,
  explainable performance decision; add a brief comment saying so.
- \`Sidebar\`: primary nav (Dashboard, Repositories, Settings) plus, when a repository is
  active, its sub-nav (Overview, Pull Requests, Architecture, Code, Impact, Assistant) with
  lucide icons; collapsible to an icon rail; active-route highlighting via \`NavLink\`.
- \`TopBar\`: breadcrumbs from the route, a global search trigger showing \`⌘K\`, a theme
  toggle, and a user menu (avatar, email, sign out).
- \`CommandPalette\`: \`cmdk\` dialog bound to ⌘K/Ctrl-K. Actions: jump to a repository,
  jump to a PR, run a symbol search (debounced, hitting the search endpoint for the active
  repository), toggle theme, navigate to each section. This is the keyboard-first touch
  that makes it feel like a developer tool.
- \`LoginPage\`: email/password form (react-hook-form is NOT available — use controlled
  state with manual validation), plus a prominent "Continue with GitHub" button that
  navigates to the install URL from \`GET /github/install\`, and a "create an account" toggle
  calling /auth/register. Show API errors inline. Centred card layout on a subtle gradient.
- \`SettingsPage\`: profile, organization, GitHub installations list with a Sync button,
  and a risk-weights section (read-only display of the active weights with an explanation
  that they are configurable server-side).
- \`ErrorBoundary\`: class component; renders a recoverable error card with the stack in
  development only.
- \`useTheme\`: applies/removes the \`dark\` class on \`document.documentElement\`, honours
  "system" via \`matchMedia\`, and syncs with uiStore.
- \`main.tsx\`: mounts \`<React.StrictMode><Providers><RouterProvider/></Providers></React.StrictMode>\`,
  imports \`./index.css\` and \`@xyflow/react/dist/style.css\`.
- \`providers.tsx\`: QueryClientProvider (using app/query-client), TooltipProvider,
  Toaster, ErrorBoundary.`, { label: 'shell+routing', phase: 'Shell + data' })

const hooks = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the TanStack Query hook layer and shared domain components. Feature agents
consume these instead of calling the API directly.

Create ONLY:
- ${SRC}/hooks/useRepositories.ts
- ${SRC}/hooks/usePullRequests.ts
- ${SRC}/hooks/useJobPolling.ts
- ${SRC}/hooks/useGraph.ts
- ${SRC}/hooks/useImpact.ts
- ${SRC}/hooks/useSearch.ts
- ${SRC}/hooks/useAssistant.ts
- ${SRC}/hooks/useAuth.ts
- ${SRC}/components/common/RiskBadge.tsx
- ${SRC}/components/common/SeverityBadge.tsx
- ${SRC}/components/common/ScoreRing.tsx
- ${SRC}/components/common/StatCard.tsx
- ${SRC}/components/common/EmptyState.tsx
- ${SRC}/components/common/ErrorState.tsx
- ${SRC}/components/common/LoadingState.tsx
- ${SRC}/components/common/LanguageDot.tsx
- ${SRC}/components/common/CodeSnippet.tsx
- ${SRC}/components/common/Markdown.tsx
- ${SRC}/components/common/CopyButton.tsx
- ${SRC}/components/common/TimeAgo.tsx

Hooks:
- Query hooks for every read endpoint, using the shared \`queryKeys\` factory, correctly
  typed, with \`enabled\` guards so nothing fires with an undefined id.
- Mutation hooks: \`useConnectRepository\`, \`useDeleteRepository\`, \`useUpdateRepository\`,
  \`useAnalyzeRepository\`, \`useAnalyzePullRequest\`, \`useRetryJob\`, \`useSyncInstallation\`,
  \`useAskAssistant\`, \`useLogin\`, \`useRegister\`, \`useLogout\`. Each invalidates the right
  keys on success and raises a toast.
- \`useJobPolling(jobId)\` — THE important one. Subscribes to the SSE endpoint via
  \`subscribeToJob\`; if SSE errors or is unavailable, falls back to \`useQuery\` with
  \`refetchInterval: POLL_INTERVAL_MS\` while the job is non-terminal, and stops polling
  once status is completed/failed/cancelled/dead_letter. Returns
  { job, stage, progress, isTerminal, error }. On completion it invalidates the parent
  repository/PR queries so the UI refreshes itself. Clean up the EventSource on unmount.
- \`useSearch\` — debounced (250ms) with \`keepPreviousData\`-style behaviour via
  \`placeholderData\`, and a \`mode\` of "symbol" | "semantic".

Components:
- \`RiskBadge({level, score, size})\` — colour from \`lib/risk\`, shows "HIGH · 76".
- \`SeverityBadge({severity, confidence?})\` — the 🔴🟡 language the PR comments use, kept
  consistent with the backend's \`markdown.py\`.
- \`ScoreRing({value, max, label, size})\` — an SVG donut with the risk colour ramp; used for
  the health score. Animate the stroke on mount only.
- \`StatCard({label, value, delta?, icon, hint?})\` — the dashboard metric tile.
- \`CodeSnippet({code, language, startLine, highlightLines?, fileName?})\` — a lightweight
  read-only code block with line numbers and highlighted lines. Do NOT use Monaco here;
  this renders inline inside findings and citations, so keep it cheap (a \`<pre>\` with
  per-line rows). Include a copy button and an optional "open in explorer" link.
- \`Markdown({content})\` — no markdown library is available, so implement a small, SAFE
  renderer supporting headings, bold/italic, inline code, fenced code blocks, links,
  bullet and numbered lists, blockquotes and tables. Escape all HTML — never
  \`dangerouslySetInnerHTML\` with unescaped input. This renders LLM output, so treat it as
  untrusted; say so in a comment.
- \`EmptyState\`/\`ErrorState\`/\`LoadingState\` — consistent icon + title + description +
  optional action button.`, { label: 'hooks+common', phase: 'Shell + data' })

phase('Features')

const dashboard = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the dashboard and repository health surfaces.

Create ONLY:
- ${SRC}/pages/DashboardPage.tsx
- ${SRC}/pages/RepositoryPage.tsx
- ${SRC}/features/health/HealthScoreCard.tsx
- ${SRC}/features/health/HealthBreakdown.tsx
- ${SRC}/features/health/RiskTrendChart.tsx
- ${SRC}/features/health/HotspotTable.tsx
- ${SRC}/features/health/HotspotScatter.tsx
- ${SRC}/features/health/LanguageBreakdown.tsx
- ${SRC}/features/repositories/RecentPullRequests.tsx
- ${SRC}/features/repositories/AnalysisProgress.tsx

- \`DashboardPage\`: an overview across repositories — total repositories, open PRs, average
  risk, high-risk modules, findings this week; a list of recently analysed PRs with their
  risk badges; and a "connect a repository" call to action when the list is empty.
- \`RepositoryPage\`: the repository overview from spec section 43 — Health Score, Risk
  Score, Hotspots, Open PRs as StatCards; the health breakdown (complexity / security /
  test / maintainability) as labelled bars; a risk trend line chart; the recent PRs table
  (#142 HIGH 76); and the hotspot table. An "Analyze" button kicks off
  \`useAnalyzeRepository\` and renders \`AnalysisProgress\`.
- \`AnalysisProgress\`: driven by \`useJobPolling\`. Renders the ordered JOB_STAGES from
  \`lib/constants\` as a vertical stepper with the current stage pulsing, a percentage bar,
  elapsed time, and a Retry button on failure. This is the component that makes the async
  pipeline feel alive — make it good.
- \`RiskTrendChart\`, \`HotspotScatter\`: recharts. The scatter plots churn (x) against
  complexity (y) with bubble size = dependents and colour = hotspot score — the classic
  hotspot quadrant chart; label the dangerous quadrant. Both must be responsive
  (\`ResponsiveContainer\`) and theme-aware (read CSS variables, do not hardcode hex).
- \`HotspotTable\`: sortable columns (file, complexity, changes, dependents, score) with the
  human-readable \`reasons\` shown on hover.`, { label: 'dashboard+health', phase: 'Features' })

const repos = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: repository management.

Create ONLY:
- ${SRC}/pages/RepositoriesPage.tsx
- ${SRC}/features/repositories/RepositoryCard.tsx
- ${SRC}/features/repositories/RepositoryList.tsx
- ${SRC}/features/repositories/ConnectRepositoryDialog.tsx
- ${SRC}/features/repositories/InstallationBanner.tsx
- ${SRC}/features/repositories/RepositorySettings.tsx

- \`RepositoriesPage\`: searchable, paginated list with a grid/table toggle, filters
  (language, risk level, indexed/not indexed), and the connect action.
- \`RepositoryCard\`: full name, owner avatar initial, private/public badge, language dot,
  health ring, open PR count, last indexed relative time, and a quick "Analyze" action.
- \`ConnectRepositoryDialog\`: two paths, as tabs —
    (a) pick from the GitHub App installation's repositories
        (\`GET /github/installations\` then the repo list), with a search box and an
        "already connected" state;
    (b) connect by \`owner/name\` or clone URL for the no-GitHub-App case.
  Handle the \`github_not_configured\` 503 gracefully: hide tab (a) and explain that the
  GitHub App is not configured, pointing at the setup docs — this is a real supported mode
  (build-contract section 15), not an error state.
- \`InstallationBanner\`: shown when no installation exists — explains the GitHub App and
  links to the install URL.
- \`RepositorySettings\`: analysis enabled toggle, risk profile selector, danger-zone
  delete with a typed-confirmation dialog.`, { label: 'repositories', phase: 'Features' })

const prs = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the pull-request review surfaces — the product's deepest screen.

Create ONLY:
- ${SRC}/pages/PullRequestsPage.tsx
- ${SRC}/pages/PullRequestPage.tsx
- ${SRC}/features/pull-requests/PullRequestTable.tsx
- ${SRC}/features/pull-requests/PullRequestHeader.tsx
- ${SRC}/features/pull-requests/RiskBreakdownCard.tsx
- ${SRC}/features/pull-requests/BlastRadiusCard.tsx
- ${SRC}/features/pull-requests/FindingsList.tsx
- ${SRC}/features/pull-requests/FindingCard.tsx
- ${SRC}/features/pull-requests/ChangedFilesList.tsx
- ${SRC}/features/pull-requests/ImpactGraphPreview.tsx
- ${SRC}/features/pull-requests/AnalysisSummary.tsx
- ${SRC}/features/pull-requests/SuggestedTests.tsx

- \`PullRequestsPage\`: table of PRs for the repository — number, title, author, status,
  risk badge, findings count, changed files, updated time. Filter by status and risk level.
- \`PullRequestPage\`: the layout from spec section 44. Header (title, #number, author,
  base←head refs, status, link out to GitHub, "Re-analyze" button). Then a two-column
  layout: left = AnalysisSummary (rendered markdown) + FindingsList; right = risk and
  impact cards.
- \`RiskBreakdownCard\`: the six weighted components as horizontal bars with their weight
  and contribution, the total score in a ScoreRing, and each component's server-provided
  \`explanations\` string shown beneath. If \`ml_defect_probability\` is present, show it as a
  separate labelled figure and make clear it is a prediction, not the deterministic score.
- \`BlastRadiusCard\`: files / symbols / APIs / tests affected and the blast-radius number,
  exactly as spec section 25 renders it.
- \`FindingCard\`: severity badge, title, file:line link into the code explorer, the
  explanation, an evidence list, the suggested action, a confidence meter, the source
  (graph / static analysis / LLM) as a small tag, and a "view on GitHub" link when
  \`github_comment_id\` is set. Collapsible; suppressed findings render dimmed in a separate
  "Not posted to GitHub" section with the suppression reason — surfacing the filter's work
  is a deliberate product decision (ADR-0009), not a debug view.
- \`FindingsList\`: grouped by severity, sorted with \`lib/risk.sortFindings\`, with counts.
- \`ChangedFilesList\`: path, change type, +additions/-deletions bars, test-file badge, and
  the changed symbols as chips that link into the code explorer.
- \`ImpactGraphPreview\`: a compact, non-interactive xyflow render of \`impact_graph\`
  (changed nodes highlighted, impacted nodes tinted by depth) with a "open full graph"
  link to the architecture page. Keep it under ~40 nodes; if larger, show the top ones by
  depth and say how many are hidden.`, { label: 'pull-requests', phase: 'Features' })

const architecture = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the interactive dependency-graph explorer (spec section 13/45). This is a
signature screen — it must handle real graphs (hundreds of nodes) without freezing.

Create ONLY:
- ${SRC}/pages/ArchitecturePage.tsx
- ${SRC}/features/architecture/GraphCanvas.tsx
- ${SRC}/features/architecture/SymbolNode.tsx
- ${SRC}/features/architecture/FileNode.tsx
- ${SRC}/features/architecture/GraphControls.tsx
- ${SRC}/features/architecture/GraphLegend.tsx
- ${SRC}/features/architecture/NodeInspector.tsx
- ${SRC}/features/architecture/GraphSearch.tsx
- ${SRC}/features/architecture/CycleWarnings.tsx
- ${SRC}/stores/graphStore.ts
- ${SRC}/lib/graph-layout.ts

- \`lib/graph-layout.ts\`: no dagre/elk dependency is available, so implement layout
  yourself: (a) \`layeredLayout(nodes, edges)\` — a Sugiyama-style longest-path layering
  (assign each node a depth from the roots, order within a layer to reduce crossings with a
  couple of barycentre sweeps, then position on a grid); (b) \`radialLayout\` for
  blast-radius views, placing the root centrally and impacted nodes on rings by depth;
  (c) \`gridLayout\` fallback. Pure functions over {id, width, height} — fully unit-testable,
  no React. Handle disconnected components by packing them side by side. Document the
  algorithm and its O() cost.
- \`GraphCanvas\`: \`@xyflow/react\` with custom node types, \`nodesDraggable\`, MiniMap,
  Controls, Background. Memoise nodes/edges; use \`onlyRenderVisibleElements\` for large
  graphs. Edge colour and dash pattern per relationship type from \`lib/constants\`
  (calls solid, imports dashed, extends thick, tests dotted). Node colour encodes risk;
  node size encodes fan-in. Clicking a node selects it; double-click expands its neighbours
  by fetching a deeper graph.
- \`SymbolNode\`: a compact card with the symbol-type icon, name, file basename, and small
  fan-in/fan-out chips. Must render fast — memoise and avoid inline object props.
- \`GraphControls\`: depth slider (1–6), relationship-type toggles, "focus mode" (hide
  everything not reachable from the selection), layout switcher, fit-view, and an export
  to PNG/JSON. Include a node-count guard: when the response is \`truncated\`, show a clear
  banner saying how many nodes were omitted and how to narrow the view — never silently
  truncate.
- \`NodeInspector\`: a side panel for the selected symbol — signature, metrics
  (complexity, LOC, fan-in/out), dependencies and dependents lists (clickable), the tests
  that cover it, and buttons to "Analyze impact" and "Open in code explorer".
- \`CycleWarnings\`: lists detected cycles with a click-to-highlight action.
- \`graphStore\`: selected node, highlighted set, depth, enabled relationship types, layout
  mode, focus mode. Keep the graph DATA in TanStack Query; only view state lives here — say
  so in a comment, it is a deliberate separation.`, { label: 'architecture-graph', phase: 'Features' })

const explorer = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the three-pane code explorer (spec section 14) and the impact page.

Create ONLY:
- ${SRC}/pages/CodeExplorerPage.tsx
- ${SRC}/pages/ImpactPage.tsx
- ${SRC}/features/code-explorer/FileTree.tsx
- ${SRC}/features/code-explorer/FileTreeNode.tsx
- ${SRC}/features/code-explorer/CodeViewer.tsx
- ${SRC}/features/code-explorer/SymbolPanel.tsx
- ${SRC}/features/code-explorer/SymbolOutline.tsx
- ${SRC}/features/code-explorer/ExplorerSearch.tsx
- ${SRC}/features/impact/ImpactForm.tsx
- ${SRC}/features/impact/ImpactResults.tsx
- ${SRC}/features/impact/BlastRadiusVisual.tsx
- ${SRC}/features/impact/ImpactedList.tsx
- ${SRC}/stores/explorerStore.ts

- \`CodeExplorerPage\`: resizable three-pane layout — FileTree | CodeViewer | SymbolPanel.
  Implement resizing with a simple pointer-drag handle (no resizable-panels dependency);
  persist the widths in \`explorerStore\`. Collapse the side panes below 1024px.
- \`FileTree\`: builds a tree from the flat \`FileTreeNode[]\`, virtualised only if simple to
  do without a dependency — otherwise render lazily by expanding folders on demand. Show
  language dots, test-file badges, and a filter box. Keyboard navigable (arrow keys).
- \`CodeViewer\`: \`@monaco-editor/react\`, read-only, theme synced to the app theme
  (\`vs-dark\`/\`light\`), language from the file's language, line numbers, and:
    * deep-link support — \`?path=...&line=...\` scrolls to and highlights the line;
    * symbol decorations: gutter markers for each symbol in the file, and a
      \`registerDefinitionProvider\`-style click that selects the symbol in SymbolPanel;
    * a loading skeleton while Monaco lazy-loads.
  Configure Monaco to avoid fetching workers from a CDN (the app must work offline):
  set \`loader.config({ paths: ... })\` is NOT possible without the CDN, so instead pass
  \`options={{ ... }}\` and accept the bundled default; add a comment explaining the
  constraint and that \`monaco-editor\` ships from node_modules via Vite's bundling.
- \`SymbolPanel\`: the selected symbol's signature, docstring, metrics, callers, callees,
  imports, tests, and an "Analyze impact" button that routes to the impact page prefilled.
- \`SymbolOutline\`: the file's symbols as a nested outline, click to jump.
- \`ImpactPage\`: the signature feature (spec section 26). A symbol picker (searchable
  combobox over the repository's symbols), a depth control, relationship-type filters, then
  results: the blast-radius summary numbers, a radial graph of impacted nodes by depth,
  and grouped lists of direct dependents, indirect dependents, affected API endpoints and
  affected tests — each row linking into the code explorer. Show the risk level prominently
  and explain what drove it.
- \`BlastRadiusVisual\`: concentric rings by depth using the \`radialLayout\` helper from
  \`lib/graph-layout.ts\` (another agent owns that file — import it, do not create it).`,
  { label: 'code-explorer+impact', phase: 'Features' })

const assistant = () => agent(`${PREAMBLE}

YOUR ASSIGNMENT: the AI assistant surface and the frontend test suite.

Create ONLY:
- ${SRC}/pages/AssistantPage.tsx
- ${SRC}/features/assistant/ChatPanel.tsx
- ${SRC}/features/assistant/MessageBubble.tsx
- ${SRC}/features/assistant/CitationCard.tsx
- ${SRC}/features/assistant/SuggestedQuestions.tsx
- ${SRC}/features/assistant/ConversationList.tsx
- ${SRC}/features/search/SearchPage.tsx
- ${SRC}/features/search/SearchResults.tsx
- ${SRC}/test/utils.tsx
- ${SRC}/test/mocks.ts
- ${SRC}/lib/__tests__/format.test.ts
- ${SRC}/lib/__tests__/risk.test.ts
- ${SRC}/lib/__tests__/graph-layout.test.ts
- ${SRC}/components/common/__tests__/Markdown.test.tsx
- ${SRC}/components/common/__tests__/RiskBadge.test.tsx
- ${SRC}/features/pull-requests/__tests__/FindingCard.test.tsx
- ${SRC}/hooks/__tests__/useJobPolling.test.tsx

- \`AssistantPage\` / \`ChatPanel\`: a repository-scoped chat. Message list with user and
  assistant bubbles, a composer with ⌘Enter to send, and an in-flight "thinking" state.
  Assistant answers render through \`components/common/Markdown\`.
- \`CitationCard\`: THE trust feature (spec section 25). Every answer lists its sources as
  \`file.py · lines 42–87\` cards showing a \`CodeSnippet\` preview and linking into the
  code explorer at that line. If an answer has no citations, show an explicit
  "no sources cited" note rather than hiding it.
- \`SuggestedQuestions\`: the empty state — "Where is authentication implemented?",
  "What are the riskiest modules?", "Which tests cover the payment flow?", etc.
- \`ConversationList\`: previous conversations for the repository.
- \`SearchPage\`/\`SearchResults\`: unified symbol + semantic search with a mode toggle,
  showing score, file path, symbol type and a highlighted snippet.

Tests (vitest + @testing-library/react, jsdom):
- \`test/utils.tsx\`: a \`renderWithProviders\` helper wiring a fresh QueryClient (retry
  false), MemoryRouter, and TooltipProvider.
- \`test/mocks.ts\`: typed fixture builders (\`makeFinding\`, \`makeRepository\`,
  \`makePullRequest\`, \`makePRAnalysis\`, \`makeGraphResponse\`, \`makeJob\`) matching the
  real API types.
- Real assertions: format helpers on edge cases (0, null, huge numbers, sub-second
  durations); \`riskLevelFromScore\` exactly at the 30/31/60/61/80/81 boundaries;
  \`layeredLayout\` on a diamond graph and a disconnected graph (no overlapping positions,
  deterministic output); \`Markdown\` ESCAPES a \`<script>\` tag and renders code fences and
  tables; \`RiskBadge\` renders the right label and class per level; \`FindingCard\` shows
  evidence and confidence and collapses; \`useJobPolling\` stops polling on a terminal
  status (fake timers, mocked EventSource).
Every test must pass offline with no backend running.`, { label: 'assistant+tests', phase: 'Features' })

// Peak concurrency 3, under the requested cap of 5. Thunks, so each barrier is real.
const w1 = await parallel([apiLayer])
log('API layer done — 13 remaining files written')
const w2 = await parallel([shell, hooks])
log('Shell + hooks done')
const w3a = await parallel([dashboard, repos, prs])
log('Dashboard / repositories / pull requests done')
const w3b = await parallel([architecture, explorer, assistant])

log('Frontend complete')
return {
  apiLayer: w1.filter(Boolean).length,
  shell: w2.filter(Boolean).length,
  features: w3a.filter(Boolean).length + w3b.filter(Boolean).length,
}
