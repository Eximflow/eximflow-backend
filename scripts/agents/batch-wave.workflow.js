export const meta = {
  name: 'batch2-wave',
  description: 'EximFlow batch 2 wave: build each ticket fresh, rerun checks, blind Opus review, one fix round',
  phases: [
    { title: 'Build', detail: 'fresh agent per ticket in its prepared worktree' },
    { title: 'Verify', detail: 'independent rerun of the standard checks' },
    { title: 'Review', detail: 'blind Opus review (M, risk:high, non-mechanical Sonnet)' },
    { title: 'Fix', detail: 'one fix round on blocker/should-fix defects' },
  ],
}

const BUILD_SCHEMA = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['done', 'stopped', 'skipped'] },
    sha: { type: 'string' },
    summary: { type: 'string', description: '<= 6 lines: what changed, tests added, decisions made' },
    stop_comment: { type: 'string', description: 'if stopped: the ticket comment text explaining why' },
  },
  required: ['status', 'sha', 'summary'],
}
const VERIFY_SCHEMA = {
  type: 'object',
  properties: {
    pass: { type: 'boolean' },
    failures: { type: 'array', items: { type: 'string' }, description: 'each failing command + the key error lines (short)' },
    scope_violations: { type: 'array', items: { type: 'string' }, description: 'files changed outside Owns/append-only, or existing tests modified' },
    summary: { type: 'string' },
  },
  required: ['pass', 'failures', 'scope_violations', 'summary'],
}
const REVIEW_SCHEMA = {
  type: 'object',
  properties: {
    scores: { type: 'object', properties: { correctness: { type: 'number' }, tests: { type: 'number' }, scope: { type: 'number' }, conventions: { type: 'number' } } },
    defects: { type: 'array', items: { type: 'object', properties: {
      severity: { type: 'string', enum: ['blocker', 'should-fix', 'nit'] },
      where: { type: 'string' }, what: { type: 'string' } }, required: ['severity', 'where', 'what'] } },
    verdict: { type: 'string', enum: ['merge', 'fix-then-merge', 'reject'] },
  },
  required: ['scores', 'defects', 'verdict'],
}
const FIX_SCHEMA = {
  type: 'object',
  properties: {
    sha: { type: 'string' },
    fixed: { type: 'array', items: { type: 'string' } },
    not_fixed: { type: 'array', items: { type: 'string' }, description: 'defect + why not (disagreement or stop condition)' },
  },
  required: ['sha', 'fixed', 'not_fixed'],
}

// Epics are never built (TICKET_STANDARD §2): drop any ticket the orchestrator marked as one.
// The build agent also checks the live labels and returns 'skipped' for a type:epic issue.
// Tickets live in Toka (toka.magicagents.online), not GitHub issues. Agents use the `toka` command
// (scripts/agents/toka.py, installed as `toka`). A ticket is addressed by t.ref ("EF-123") or, for tickets
// imported from GitHub, the old "BE#123" / "FE#54" (t.n + t.repo still name the worktree and branch).
const R = t => t.ref || ((t.repo === 'eximflow-frontend' ? 'FE#' : 'BE#') + t.n)
const MAX_WAVE = 6 // ADR 0250 §10: small waves; more tickets per wave burns the weekly limit
// Every agent() call names its model explicitly. An omitted model falls back to the session model
// (usually Opus), which silently ran most "Sonnet" tickets on Opus. Resolve from the ticket's labels:
// risk:high or model:opus -> opus; model:sonnet -> sonnet; model:haiku -> haiku. No label -> skip.
function resolveModel(t) {
  const labels = t.labels || []
  if (labels.includes('risk:high') || labels.includes('model:opus')) return 'opus'
  for (const m of ['opus', 'sonnet', 'haiku']) if (t.model === m || labels.includes('model:' + m)) return m
  return null
}
const candidates = args.tickets.filter(t => !t.epic && !(t.labels || []).includes('type:epic'))
const unlabelled = candidates.filter(t => !resolveModel(t))
if (unlabelled.length) log(`Skipped (no model: label and no t.model): ${unlabelled.map(t => '#' + t.n).join(', ')}`)
const labelled = candidates.filter(t => resolveModel(t)).map(t => ({ ...t, model: resolveModel(t) }))
if (labelled.length > MAX_WAVE) log(`Wave capped at ${MAX_WAVE}; dropped for next wave: ${labelled.slice(MAX_WAVE).map(t => '#' + t.n).join(', ')}`)
const T = labelled.slice(0, MAX_WAVE)
const EFFORT = { opus: 'high', sonnet: 'medium', haiku: 'low' }
// Per-ticket options besides n/repo/wt/branch/model/review/risks/extra:
//   prebuilt: "<sha>"  skip the build (code already committed) and run check -> review -> fix
//   base: "<ref>"      the branch starts from an unmerged train tail; checker and reviewer diff against it
//   approved: "<text>" orchestrator-approved changes (premise fixes, coverage rows) the checker must not fail on

function cmds(t) {
  if (t.repo === 'eximflow-frontend') {
    return 'pnpm install --frozen-lockfile --prefer-offline; pnpm typecheck && pnpm lint && pnpm check:wording && pnpm vitest run (the WHOLE unit suite: it is fast and CI runs it; locale parity tests catch new English keys missing in other locales). Do NOT run Playwright (machine allows one run at a time; the orchestrator runs e2e).'
  }
  return 'uv sync; make lint; uv run mypy; uv run lint-imports; uv run pytest -q -p no:cacheprovider tests/scripts <the ticket\'s hermetic test paths>; Docker/integration tests ONLY via `scripts/agents/docker-gate.sh env EXIMFLOW_REQUIRE_DOCKER=1 DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib timeout 1800 uv run pytest -q -p no:cacheprovider <the ticket\'s integration paths> tests/integration/test_rls_all_tables.py tests/integration/test_migrations.py` (the gate allows 3 Docker runs machine-wide; waiting for a slot is normal). If routes/schemas changed: `make openapi api-coverage verify-report && make api-coverage-check verify-report-check`. Never run the full suite.'
}

function buildPrompt(t) {
  const role = t.repo === 'eximflow-frontend' ? 'frontend' : 'backend'
  return `You are a senior ${role} engineer on EximFlow. Implement ticket ${R(t)} exactly as written. Tickets live in Toka: use the \`toka\` command for every ticket read and write; never \`gh issue\`.
0. Check the labels first: \`toka view ${R(t)}\` prints a \`labels:\` line. If it includes \`type:epic\`, change nothing and return status "skipped", sha "" and summary "epic: never built".
1. Read the ticket and its comments: \`toka view ${R(t)} --comments\`.
2. Read docs/AGENT_BRIEF.md and the docs/lessons/ files matching the ticket (index docs/lessons/README.md) in your worktree. The ticket wins where they differ.
3. Worktree: ${t.wt}, already on branch ${t.branch} from ${t.base || 'origin/dev'}. Work ONLY there (cd into it for every command). Never touch the main checkouts or other worktrees.
4. Migrations: keep the reserved revision id; down_revision = current head on your branch (\`uv run alembic heads\`). One head on your branch.
5. Verification: ${cmds(t)}
6. Commit on your branch in small commits (message ends with "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"). Do not push, merge or rebase.
7. Write the full PR description (.github/pull_request_template.md: Ticket: ${R(t)}, what changed, AC→test table, tail of every verification command, files outside Owns, migration/reserved ids, decisions I made, TODO(verify) items, noticed-but-not-done) to ${t.wt}/.scratch/PR.md (gitignored). Put branch + final sha at the top.
Keep going until every AC is proven by a passing test you ran. If you hit a stop condition, set status "stopped" and put the ticket comment text in stop_comment.
${t.extra || ''}
Return: status, final sha, a <=6 line summary.`
}

function verifyPrompt(t, round) {
  return `You are the EximFlow orchestrator's checker. Independently re-run the checks for ticket ${R(t)} (${round}); do not trust the builder's pasted output.
Worktree: ${t.wt} (branch ${t.branch}). Read-only: do NOT edit, commit, push or fix anything.
1. \`toka view ${R(t)}\` — note the Owns / append-only lists and the test files named in Verification.
2. Scope: \`git -C ${t.wt} diff --stat ${t.base || 'origin/dev'}...HEAD\` and \`git -C ${t.wt} diff ${t.base || 'origin/dev'}...HEAD --name-status -- tests\`. Flag files outside Owns/append-only/generated files, and any EXISTING test file modified or deleted. Confirm the worktree is clean (\`git status --porcelain\` ignoring .scratch).
3. Run: ${cmds(t)}
${t.approved ? 'Orchestrator-approved changes (NOT scope violations, do not fail on them): ' + t.approved + '\n' : ''}Return pass=true only if every command passed and there is no scope violation beyond the approved changes. Keep failures short (command + key error lines).`
}

function reviewPrompt(t) {
  return `You are a senior reviewer. Review one implementation of ticket ${R(t)}. Read the ticket and comments (\`toka view ${R(t)} --comments\`). Standard: docs/agents/TICKET_STANDARD.md §8, docs/AGENT_BRIEF.md and the matching docs/lessons/ files.
Code: worktree ${t.wt}; diff \`git -C ${t.wt} diff ${t.base || 'origin/dev'}...HEAD\`. Static checks and tests already pass. Read-only (never edit/commit); hermetic tests allowed; Docker tests only via scripts/agents/docker-gate.sh.
Look for real defects: AC not actually met or not actually tested (tests that assert nothing or copy the implementation), tenant isolation/RLS gaps, missing permission checks, status-before-version order, archived-row guards, money/decimal/currency-minor-unit errors, append-only violations in shared files, migration not reversible or wrong RLS, contract drift from the ticket (route/field/error-code names), user-facing copy containing "agent", invented library APIs. ${t.risks || ''}
Severity: blocker = wrong behaviour, data/safety/tenant risk or an unproven AC; should-fix = convention/test-quality gap a reviewer would bounce; nit = optional. Be concrete (file:line). Keep the defect list under ~450 words total.`
}

function fixPrompt(t, review, verify) {
  const items = []
  ;(verify && !verify.pass ? verify.failures.concat(verify.scope_violations) : []).forEach(f => items.push('[check] ' + f))
  review.defects.filter(d => d.severity !== 'nit').forEach(d => items.push(`[${d.severity}] ${d.where}: ${d.what}`))
  const nits = review.defects.filter(d => d.severity === 'nit').map(d => `${d.where}: ${d.what}`)
  return `You are a senior engineer on EximFlow doing the fix round for ticket ${R(t)}. Another engineer built it; a blind reviewer and a checker found the defects below.
Worktree: ${t.wt} (branch ${t.branch}); work only there. Read the ticket (\`toka view ${R(t)} --comments\`), docs/AGENT_BRIEF.md and the matching docs/lessons/ files, then the diff (\`git diff ${t.base || 'origin/dev'}...HEAD\`).
Defects to fix (numbered):
${items.map((x, i) => `${i + 1}. ${x}`).join('\n')}
${nits.length ? 'Nits (fix only if trivial and inside Owns):\n' + nits.map(x => '- ' + x).join('\n') : ''}
If you disagree with a defect after checking the code, don't fix it; explain in not_fixed. Stay inside the ticket's Owns; never weaken or edit existing tests.
Then rerun: ${cmds(t)}
Commit (message ends with "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"); do not push/merge/rebase. Update ${t.wt}/.scratch/PR.md: new sha, a "Review round" section (what was fixed), refreshed command tails.`
}

phase('Build')
const results = await pipeline(
  T,
  t => t.prebuilt ? Promise.resolve({ status: 'done', sha: t.prebuilt, summary: 'prebuilt (resumed at review)' }) : agent(buildPrompt(t), { label: `build:#${t.n}`, phase: 'Build', model: t.model, effort: EFFORT[t.model], schema: BUILD_SCHEMA }),
  async (build, t) => {
    if (build && build.status === 'skipped') return { t, build, outcome: 'skipped' }
    if (!build || build.status !== 'done') return { t, build, outcome: 'stopped' }
    const verify = await agent(verifyPrompt(t, 'after build'), { label: `verify:#${t.n}`, phase: 'Verify', model: 'sonnet', effort: 'low', schema: VERIFY_SCHEMA })
    return { t, build, verify }
  },
  async (r, t) => {
    if (r.outcome === 'stopped' || r.outcome === 'skipped') return r
    const review = t.review
      ? await agent(reviewPrompt(t), { label: `review:#${t.n}`, phase: 'Review', model: 'opus', effort: 'medium', schema: REVIEW_SCHEMA })
      : { scores: {}, defects: [], verdict: 'merge' }
    return { ...r, review }
  },
  async (r, t) => {
    if (r.outcome === 'stopped' || r.outcome === 'skipped') return r
    const review = r.review || { defects: [], verdict: 'merge' }
    const needFix = (r.verify && !r.verify.pass) || review.defects.some(d => d.severity !== 'nit')
    if (!needFix) return { ...r, outcome: 'ready' }
    const fix = await agent(fixPrompt(t, review, r.verify), { label: `fix:#${t.n}`, phase: 'Fix', model: t.model, effort: EFFORT[t.model], schema: FIX_SCHEMA })
    const verify2 = await agent(verifyPrompt(t, 'after fix round'), { label: `reverify:#${t.n}`, phase: 'Fix', model: 'sonnet', effort: 'low', schema: VERIFY_SCHEMA })
    return { ...r, fix, verify2, outcome: verify2 && verify2.pass ? 'ready' : 'needs-attention' }
  },
)

return results.map((r, i) => r ? ({
  n: T[i].n, repo: T[i].repo, outcome: r.outcome,
  sha: (r.fix && r.fix.sha) || (r.build && r.build.sha),
  build: r.build && r.build.summary, stop: r.build && r.build.stop_comment,
  verify: r.verify && { pass: r.verify.pass, failures: r.verify.failures, scope: r.verify.scope_violations },
  review: r.review && { scores: r.review.scores, verdict: r.review.verdict, defects: r.review.defects.map(d => `${d.severity}: ${d.where}: ${d.what}`.slice(0, 220)) },
  fix: r.fix && { fixed: r.fix.fixed.length, not_fixed: r.fix.not_fixed },
  verify2: r.verify2 && { pass: r.verify2.pass, failures: r.verify2.failures, scope: r.verify2.scope_violations },
}) : { n: T[i].n, repo: T[i].repo, outcome: 'agent-died' })
