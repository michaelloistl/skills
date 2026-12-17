import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { AgentView, Model, Run, RunRow, SliceView, Usage } from '../types'

const PANE = 'drive-spec-view'
const TITLE = 'drive-spec'
const STATUS_MS = 2_000
const PLAN_MS = 60_000
const PLAN_RETRY_MS = 10 * 60_000 // after a failed plan read, such as GitHub's rate limit
const STALE_AGENT_S = 5 * 60
const STALE_RUN_S = 10 * 60
const LOG_TAIL = 200_000

export const STEPS = ['resolve', 'guard', 'worktree', 'preview', 'explore', 'build', 'review', 'confirm', 'cleanup',
  'review-pr', 'qa-pr']
const ACTIVE = ['running', 'waiting']
const UNSTARTED = 'not started' // the spec this session is named for, before its run writes a status file
const PLAN_REFUSED = 2 // `plan`'s exit code for a spec it refuses; the plan it prints says why
const SESSION_SCAN_MS = 10_000

const EMPTY: Model = { repoUrl: '', runs: [] }
// Change a tag when its value's fields change: it declines what an earlier version stored.
const model = atom({ plugin: 'drive-spec-view', key: 'model' } as const, EMPTY, { shape: 'model-2' })
// A spec the person picked for this session; 0 to follow the session's own run.
const pinned = atom({ plugin: 'drive-spec-view', key: 'pinned' } as const, 0, { shape: 'pinned-1' })
// The spec whose run this session drives that the pane already opened for on its own; 0 for none. Kept in the
// session's state so a reload does not open it again once the person has closed it.
const autoOpened = atom({ plugin: 'drive-spec-view', key: 'autoOpened' } as const, 0, { shape: 'auto-opened-1' })

// ── pure: the status file and plan as the view shows them ──────────────────

type Json = Record<string, unknown>
type Status = Json & { agents?: Record<string, Json> }
type PlanSlice = { number: number; title?: string; state?: string; blockers?: number[]; labels?: string[]; pr?: number | null }
type Plan = { title?: string; refuse?: string | null; slices?: PlanSlice[] }

const str = (v: unknown) => (typeof v === 'string' ? v : '')

export function parseTime(s: unknown): number | undefined {
  const t = Date.parse(str(s))
  return Number.isNaN(t) ? undefined : t / 1000
}

export function ago(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m`
  const h = Math.floor(m / 60)
  return h < 24 ? `${h}h${String(m % 60).padStart(2, '0')}m` : `${Math.floor(h / 24)}d`
}

/** https://github.com/<owner>/<name> from a status file's `repo`: a slug, or an ssh or https remote. */
export function githubUrl(repo: string): string {
  const m = /github\.com[:/]([^/]+)\/([^/\s]+?)(?:\.git)?\/?$/.exec(repo)
  if (m) return `https://github.com/${m[1]}/${m[2]}`
  return /^[\w.-]+\/[\w.-]+$/.test(repo) ? `https://github.com/${repo}` : ''
}

export function toolSummary(name: string, input: unknown): string {
  const inp = (input && typeof input === 'object' ? input : {}) as Json
  let arg: unknown
  if (name === 'Bash') arg = inp.description || inp.command
  else if (['Read', 'Edit', 'Write', 'MultiEdit', 'NotebookEdit'].includes(name)) {
    arg = str(inp.file_path || inp.notebook_path).replace(/^.*?\/\.claude\/worktrees\/[^/]+\//, '')
  } else if (name === 'Grep' || name === 'Glob') arg = inp.pattern
  else if (name === 'Task' || name === 'Agent') arg = inp.description
  else arg = Object.values(inp).find(v => typeof v === 'string')
  return `${name} ${str(arg).split(/\s+/).join(' ')}`.trim()
}

/** What an agent's stream-json log says it did last: a tool call, its words, or that it finished. */
export function lastAction(lines: string[]): string | undefined {
  for (const line of [...lines].reverse()) {
    let e: Json
    try {
      e = JSON.parse(line)
    } catch {
      continue
    }
    if (!e || typeof e !== 'object') continue
    if (e.type === 'result') return e.is_error ? 'finished with an error' : 'finished'
    if (e.type !== 'assistant') continue
    const content = ((e.message as Json | undefined)?.content ?? []) as Json[]
    for (const b of [...(Array.isArray(content) ? content : [])].reverse()) {
      if (b?.type === 'tool_use') return toolSummary(str(b.name) || '?', b.input)
      if (b?.type === 'text' && str(b.text).trim()) return `“${str(b.text).split(/\s+/).join(' ').trim()}”`
    }
  }
  return undefined
}

export function landedOf(text: string): Map<number, number> {
  const out = new Map<number, number>()
  for (const line of text.split('\n')) {
    try {
      const e = JSON.parse(line)
      const at = parseTime(e.at)
      if (Number.isInteger(Number(e.slice)) && at !== undefined) out.set(Number(e.slice), at)
    } catch {
      continue
    }
  }
  return out
}

export function sliceState(s: PlanSlice | undefined, agent: AgentView | undefined): string {
  if (agent) return agent.isQueued ? 'queued' : agent.role === 'merger' ? 'merging' : 'building'
  if (!s) return 'todo'
  if (s.state === 'closed') return 'landed'
  if (s.labels?.includes('agent:blocked')) return 'halted'
  if (s.state === 'held' || s.state === 'open-pr' || s.state === 'in-flight') return s.state
  return 'todo'
}

/** The slices in build order with their board state and agent; agents the plan has not caught up with last. */
export function boardSlices(plan: Plan | undefined, agents: Map<number, AgentView>, landed: Map<number, number>,
  now: number): SliceView[] {
  const left = new Map(agents)
  const slices = plan?.slices ?? []
  const closed = new Set(slices.filter(s => s.state === 'closed').map(s => s.number))
  const out: SliceView[] = slices.map(s => {
    const agent = left.get(s.number)
    left.delete(s.number)
    const at = landed.get(s.number)
    const state = at !== undefined && !agent ? 'landed' : sliceState(s, agent)
    return {
      number: s.number, title: s.title ?? '', state,
      waitingOn: state === 'todo' ? (s.blockers ?? []).filter(b => !closed.has(b)) : [],
      ...(s.pr ? { pr: s.pr } : {}),
      ...(at !== undefined ? { landedAgo: shown(now - at) } : {}),
      ...(agent ? { agent } : {}),
    }
  })
  for (const [n, agent] of [...left].sort((a, b) => a[0] - b[0])) {
    out.push({ number: n, title: '', state: sliceState(undefined, agent), waitingOn: [], agent })
  }
  return out
}

/** The spec a session name gives: `spec-<n>` or `drive-spec-<n>`. */
export function namedSpec(name: unknown): number | undefined {
  const m = /^(?:drive-)?spec-(\d+)$/.exec(str(name).trim())
  return m ? Number(m[1]) : undefined
}

/** The run to show, and why: the one picked, the one this session drives, the spec it is named for, or the repo's
 * only active run. A session named for a spec it has not driven yet is about to: that outranks its finished run. */
export function pickRun(runs: Map<number, Status>, pin: number, sessionId: string, named?: number): { spec?: number; why: string } {
  if (pin && runs.has(pin)) return { spec: pin, why: 'pinned' }
  const own = [...runs].filter(([, r]) => sessionId && r.session_id === sessionId)
  if (own[0] && (named === undefined || own.some(([n, r]) => n === named || ACTIVE.includes(str(r.state))))) {
    return { spec: own[0][0], why: 'this session' }
  }
  if (named !== undefined) return { spec: named, why: 'session name' }
  const active = [...runs].filter(([, r]) => ACTIVE.includes(str(r.state)))
  if (active.length === 1) return { spec: active[0]![0], why: 'only active run' }
  return { why: '' }
}

export function runRows(runs: Map<number, Status>): RunRow[] {
  const rank: Record<string, number> = { waiting: 0, halted: 1, running: 2, paused: 3, done: 4 }
  return [...runs]
    .map(([spec, r]) => ({ spec, state: str(r.state) || '?', step: str(r.step), summary: str(r.summary) }))
    .sort((a, b) => (rank[a.state] ?? 5) - (rank[b.state] ?? 5) || b.spec - a.spec)
}

// ── io ────────────────────────────────────────────────────────────────────

// null once the session folder turns out not to be a git repository: not asked again.
let commonDir: string | null | undefined
let script: string | undefined
const plans = new Map<number, { plan?: Plan; at: number; failed: boolean }>()

async function readText($: EngineInterface, path: string): Promise<string | undefined> {
  try {
    return await $.fs.read(path)
  } catch {
    return undefined
  }
}

async function findCommonDir($: EngineInterface): Promise<string | undefined> {
  if (commonDir === undefined) {
    const r = await $.process.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'],
      { cwd: await $.session.cwd(), timeoutMs: 10_000 })
    commonDir = r.exitCode === 0 ? r.stdout.trim() : null
  }
  return commonDir ?? undefined
}

async function findScript($: EngineInterface): Promise<string | undefined> {
  if (script) return script
  const home = (await $.env.get('HOME')) ?? ''
  for (const dir of ['.claude-on', '.claude']) {
    const path = `${home}/${dir}/skills/drive-spec/drive-spec`
    if (await $.fs.exists(path)) return (script = path)
  }
  return undefined
}

let sessionFile: string | undefined
let sessionScanAt: number | undefined

/** The spec this session is named for, from its record in `<config>/sessions/`, which the API does not give. The
 * record is looked for at most every 10 seconds, then read alone. */
async function ownNamedSpec($: EngineInterface, id: string, nowMs: number): Promise<number | undefined> {
  const record = async (path: string): Promise<Json | undefined> => {
    try {
      const j = JSON.parse((await readText($, path)) ?? '') as Json | null
      return id && j?.sessionId === id ? j : undefined
    } catch {
      return undefined
    }
  }
  const known = sessionFile ? await record(sessionFile) : undefined
  if (known) return namedSpec(known.name)
  if (sessionScanAt !== undefined && nowMs - sessionScanAt < SESSION_SCAN_MS) return undefined
  sessionScanAt = nowMs
  sessionFile = undefined
  const dir = `${await configDir($)}/sessions`
  try {
    for (const { name } of await $.fs.list(dir)) {
      if (!/^\d+\.json$/.test(name)) continue
      const found = await record(`${dir}/${name}`)
      if (!found) continue
      sessionFile = `${dir}/${name}`
      return namedSpec(found.name)
    }
  } catch {
    // No sessions folder: the session has no name to read.
  }
  return undefined
}

async function configDir($: EngineInterface): Promise<string> {
  return (await $.env.get('CLAUDE_CONFIG_DIR')) || `${(await $.env.get('HOME')) ?? ''}/.claude`
}

async function statusFiles($: EngineInterface, common: string): Promise<Map<number, Status>> {
  const out = new Map<number, Status>()
  const dir = `${common}/drive-spec/status`
  if (!(await $.fs.exists(dir))) return out
  for (const { name } of await $.fs.list(dir)) {
    const m = /^spec-(\d+)\.json$/.exec(name)
    if (!m) continue
    const text = await readText($, `${dir}/${name}`)
    try {
      if (text) out.set(Number(m[1]), JSON.parse(text))
    } catch {
      continue
    }
  }
  return out
}

async function tailLines($: EngineInterface, path: string): Promise<{ lines: string[]; mtime: number }> {
  const { size, mtimeMs } = await $.fs.stat(path)
  const offset = Math.max(0, size - LOG_TAIL)
  const text = await $.fs.read(path, { offset, length: size - offset })
  const lines = text.split('\n')
  return { lines: offset > 0 ? lines.slice(1) : lines, mtime: mtimeMs / 1000 }
}

async function agentViews($: EngineInterface, status: Status, now: number): Promise<Map<number, AgentView>> {
  const out = new Map<number, AgentView>()
  for (const [k, raw] of Object.entries(status.agents ?? {})) {
    if (!/^\d+$/.test(k) || !raw || typeof raw !== 'object') continue
    const role = str(raw.role) || 'implementer'
    const started = parseTime(raw.started_at)
    const view: AgentView = {
      role,
      isQueued: Boolean(raw.report) || role === 'integrate' || Boolean(raw.merged),
      restarts: Number(raw.restarts) || 0,
      ...(started !== undefined ? { elapsed: shown(now - started) } : {}),
    }
    if (str(raw.log)) {
      try {
        const { lines, mtime } = await tailLines($, str(raw.log))
        const action = lastAction(lines)
        view.quiet = shown(now - mtime)
        if (action) view.action = action
      } catch {
        // The log is gone once the run cleans up.
      }
    }
    out.set(Number(k), view)
  }
  return out
}

/** The plan the run's notes keep in `plan.json`, written by `drive-spec plan` and by `build` at each frontier. */
async function keptPlan($: EngineInterface, common: string, spec: number): Promise<{ plan: Plan; at: number } | undefined> {
  try {
    const kept = JSON.parse((await readText($, `${common}/drive-spec/spec-${spec}/plan.json`)) ?? '')
    return kept?.plan && typeof kept.at === 'number' ? { plan: kept.plan as Plan, at: kept.at * 1000 } : undefined
  } catch {
    return undefined
  }
}

/** The plan: from `plan.json` alone while the pane is closed, so a closed pane costs no GitHub call. With the pane
 * open, `drive-spec plan --max-age` every minute, which other sessions' reads and a running build share; once all
 * its slices close it cannot change, so it is read once more only on refresh, which reads the tracker afresh. */
async function planOf($: EngineInterface, spec: number, common: string, nowMs: number, isShown: boolean,
  force: boolean): Promise<Plan | undefined> {
  const kept = await keptPlan($, common, spec)
  const last = plans.get(spec)
  const best = kept && (!last?.plan || kept.at >= last.at) ? kept.plan : last?.plan
  if (!isShown && !force) return best
  const isSettled = best?.slices?.length && best.slices.every(s => s.state === 'closed') && !last?.failed
  const due = !last || force || (!isSettled && nowMs - last.at > (last.failed ? PLAN_RETRY_MS : PLAN_MS))
  if (!due) return best
  const path = await findScript($)
  if (!path) return best
  plans.set(spec, { ...last, at: nowMs, failed: false })
  const args = force ? [] : ['--max-age', String(PLAN_MS / 1000)]
  const r = await $.process.run([path, 'plan', String(spec), '--json', ...args],
    { cwd: common.replace(/\/\.git$/, ''), timeoutMs: 5 * 60_000 })
  try {
    if (r.exitCode !== 0 && r.exitCode !== PLAN_REFUSED) throw new Error()
    const plan = JSON.parse(r.stdout) as Plan
    plans.set(spec, { plan, at: nowMs, failed: false })
    return plan
  } catch {
    plans.set(spec, { ...last, at: nowMs, failed: true })
    return best
  }
}

let inflight: Promise<void> | undefined

/** Seconds as `ago` shows them: exact under a minute, whole minutes after, so a tick that changes no figure on screen
 * leaves the model as it was. */
const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
const STALE_USAGE_S = 15 * 60

/** The plan's limits from `<config>/rate-limits.json`, as chief-of-staff-view's `save-rate-limits.sh` writes it from
 * the status line: the 5-hour session and the week, each the share used and when it resets in local time. */
export function usageOf(raw: unknown, now: number): Usage | undefined {
  const j = (raw && typeof raw === 'object' ? raw : {}) as Json
  const limits = (j.rate_limits && typeof j.rate_limits === 'object' ? j.rate_limits : {}) as Record<string, Json>
  const out: Usage['limits'] = []
  for (const [name, key, withDay] of [['session', 'five_hour', false], ['week', 'seven_day', true]] as const) {
    const lim = limits[key]
    if (!lim || typeof lim !== 'object') continue
    const resets = typeof lim.resets_at === 'number' ? lim.resets_at : 0
    const pct = resets && resets < now ? 0 : Math.round(Number(lim.used_percentage) || 0)
    const d = new Date(resets * 1000)
    const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
    out.push({ name, pct, resets: resets ? (withDay ? `${DAYS[d.getDay()]} ${hm}` : hm) : '' })
  }
  if (!out.length) return undefined
  const at = typeof j.at === 'number' ? j.at : now
  return now - at > STALE_USAGE_S ? { limits: out, staleAgo: shown(now - at) } : { limits: out }
}

const USAGE_LOGS = 4 // the most recently written agent logs whose limits count
const USAGE_LOG_S = 5 * 3600 // older logs than this hold no reading of the current session
type Reading = { rate_limits: Record<string, { used_percentage: number; resets_at: number }>; at?: number }

/** The latest plan limits an agent's stream-json log carries, from its `rate_limit_event`s, in rate-limits.json's
 * shape. Headless agents draw no status line, so only their logs see their use. */
export function loggedUsage(lines: string[]): Reading | undefined {
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i] ?? ''
    if (!line.includes('"rate_limit_event"')) continue
    let e: Json
    try {
      e = JSON.parse(line)
    } catch {
      continue
    }
    const info = (e?.rate_limit_info ?? {}) as Json
    const windows = (info.unifiedWindows && typeof info.unifiedWindows === 'object' ? info.unifiedWindows : {}) as Record<string, Json>
    const limits: Reading['rate_limits'] = {}
    for (const key of ['five_hour', 'seven_day']) {
      const w = windows[key]
      if (w && typeof w.utilization === 'number') {
        limits[key] = { used_percentage: w.utilization * 100, resets_at: Number(w.resetsAt) || 0 }
      }
    }
    if (Object.keys(limits).length) {
      const at = parseTime(e.written_at)
      return at !== undefined ? { rate_limits: limits, at } : { rate_limits: limits }
    }
  }
  return undefined
}

/** One reading from several: per window, the one of the latest window (the later reset), and within a window the
 * highest share, as use only grows until the window resets, so a lower share is an older reading. */
export function mergeUsage(...readings: unknown[]): Reading | undefined {
  const out: Reading['rate_limits'] = {}
  let at: number | undefined
  const rank = (x: { used_percentage?: unknown; resets_at?: unknown }) =>
    [Number(x.resets_at) || 0, Number(x.used_percentage) || 0] as const
  for (const r of readings) {
    if (!r || typeof r !== 'object') continue
    const j = r as Json
    for (const [key, lim] of Object.entries((j.rate_limits && typeof j.rate_limits === 'object' ? j.rate_limits : {}) as Record<string, Json>)) {
      if (!lim || typeof lim !== 'object') continue
      const cur = out[key]
      const [a, b] = rank(lim)
      if (!cur || a > rank(cur)[0] || (a === rank(cur)[0] && b > rank(cur)[1])) {
        out[key] = { used_percentage: b, resets_at: a }
      }
    }
    if (typeof j.at === 'number' && (at === undefined || j.at > at)) at = j.at
  }
  if (!Object.keys(out).length) return undefined
  return at !== undefined ? { rate_limits: out, at } : { rate_limits: out }
}

const logUsage = new Map<string, { key: string; reading?: Reading }>()

/** The limits in the repo's most recently written agent logs, each read again only once it changes. */
async function logUsages($: EngineInterface, common: string, now: number): Promise<(Reading | undefined)[]> {
  const logs: { path: string; mtimeMs: number; size: number }[] = []
  try {
    for (const d of await $.fs.list(`${common}/drive-spec`)) {
      if (!/^spec-\d+$/.test(d.name) || d.kind !== 'dir') continue
      try {
        for (const f of await $.fs.list(`${common}/drive-spec/${d.name}/logs`)) {
          if (f.name.endsWith('.log') && now - f.mtimeMs / 1000 < USAGE_LOG_S) {
            logs.push({ path: `${common}/drive-spec/${d.name}/logs/${f.name}`, mtimeMs: f.mtimeMs, size: f.size })
          }
        }
      } catch {
        // A run with no agent yet has no logs folder.
      }
    }
  } catch {
    return []
  }
  const out: (Reading | undefined)[] = []
  for (const log of logs.sort((a, b) => b.mtimeMs - a.mtimeMs).slice(0, USAGE_LOGS)) {
    const key = `${log.mtimeMs}:${log.size}`
    if (logUsage.get(log.path)?.key !== key) {
      try {
        logUsage.set(log.path, { key, reading: loggedUsage((await tailLines($, log.path)).lines) })
      } catch {
        continue
      }
    }
    out.push(logUsage.get(log.path)?.reading)
  }
  return out
}

/** This session's account's limits: its config folder's `rate-limits.json` (`$CLAUDE_CONFIG_DIR`, else `~/.claude`),
 * merged with the latest readings in the repo's agent logs. */
async function readUsage($: EngineInterface, common: string, now: number): Promise<Usage | undefined> {
  const text = await readText($, `${await configDir($)}/rate-limits.json`)
  let file: unknown
  try {
    file = text ? JSON.parse(text) : undefined
  } catch {
    file = undefined
  }
  const merged = mergeUsage(file, ...(await logUsages($, common, now)))
  return merged ? usageOf(merged, now) : undefined
}

export function shown(seconds: number): number {
  return seconds < 60 ? Math.floor(seconds) : Math.floor(seconds / 60) * 60
}

/** The model, written only when it differs: each write is an event in the session's stream, every tick. */
async function setModel($: EngineInterface, next: Model): Promise<void> {
  if (JSON.stringify(await read($, model)) !== JSON.stringify(next)) await update($, model, () => next)
}

/** One read at a time: a timer tick joins the read under way; a forced one waits it out and reads again. */
async function refresh($: EngineInterface, forcePlan = false): Promise<void> {
  if (inflight && !forcePlan) return inflight
  if (inflight) await inflight.catch(() => undefined)
  inflight = load($, forcePlan)
  try {
    await inflight
  } finally {
    inflight = undefined
  }
}

async function load($: EngineInterface, forcePlan: boolean): Promise<void> {
  try {
    const common = await findCommonDir($)
    if (!common) {
      await setModel($, { ...EMPTY, error: 'The session folder is not a git repository.' })
      return
    }
    const nowMs = await $.clock.now()
    const now = nowMs / 1000
    const [runs, usage] = await Promise.all([statusFiles($, common), readUsage($, common, now)])
    const limits = usage ? { usage } : {}
    const id = await $.session.id()
    const { spec, why } = pickRun(runs, await read($, pinned), id, await ownNamedSpec($, id, nowMs))
    const isUnstarted = spec !== undefined && why === 'session name' && !runs.has(spec)
    const status: Status | undefined = isUnstarted ? { state: UNSTARTED } : spec !== undefined ? runs.get(spec) : undefined
    const repoUrl = githubUrl(str([...runs.values()][0]?.repo)) || (isUnstarted ? githubUrl(await remoteOf($)) : '')
    if (spec === undefined || !status) {
      await setModel($, { repoUrl, runs: runRows(runs), ...limits })
      return
    }
    const [plan, agents, landedText] = await Promise.all([
      planOf($, spec, common, nowMs, forcePlan || (await isOpen($)), forcePlan),
      agentViews($, status, now),
      readText($, `${common}/drive-spec/spec-${spec}/landed.jsonl`),
    ])
    const updated = parseTime(status.updated_at)
    const run: Run = {
      spec, why,
      state: str(status.state) || '?', step: isUnstarted ? '' : str(status.step) || '?',
      summary: !isUnstarted ? str(status.summary)
        : plan?.refuse ? `drive-spec refuses it: ${plan.refuse}` : `No run yet: /drive-spec ${spec} starts one.`,
      next: str(status.next), question: str(status.question),
      isBlocking: status.question_blocking !== false && status.state === 'waiting',
      memoryWait: status.state === 'running' ? str(status.memory_wait) : '',
      base: str(status.base), branch: str(status.branch), prUrl: str(status.pr_url),
      ...(updated !== undefined ? { age: shown(now - updated) } : {}),
      title: plan?.title ?? '',
      slices: boardSlices(plan, agents, landedOf(landedText ?? ''), now),
    }
    await setModel($, { repoUrl: githubUrl(str(status.repo)) || repoUrl, run, runs: runRows(runs), ...limits })
    // The web app queues a typed command behind the turn: open the pane unasked once this session's run shows up.
    // Not in Rex, which shows the run in its own pane (alt+cmd+r).
    if (why === 'this session' && (await read($, autoOpened)) !== spec && !(await $.env.get('REX_BLOCK'))) {
      await update($, autoOpened, () => spec)
      if (!(await isOpen($))) void $.ui.open({ id: PANE, title: TITLE })
    }
  } catch (err) {
    await update($, model, m => ({ ...m, error: err instanceof Error ? err.message : String(err) }))
  }
}

async function remoteOf($: EngineInterface): Promise<string> {
  try {
    return (await $.session.repo())?.remote ?? ''
  } catch {
    return ''
  }
}

const isOpen = async ($: EngineInterface) => (await $.ui.panes()).some(p => p.id === PANE)

// ── look ──────────────────────────────────────────────────────────────────

const STATE_COLOR: Record<string, string> = {
  running: 'success', waiting: 'warning', halted: 'error', paused: 'inactive', done: 'success',
}
const SLICE_LOOK: Record<string, [string, string]> = {
  landed: ['✓', 'success'], building: ['●', 'suggestion'], merging: ['⇄', 'merged'], queued: ['◷', 'warning'],
  halted: ['✗', 'error'], held: ['⏸', 'inactive'], 'open-pr': ['◆', 'suggestion'], 'in-flight': ['◇', 'suggestion'],
  todo: ['○', 'subtle'],
}

export function bar(done: number, total: number, width: number): string {
  const n = total ? Math.round((done / total) * width) : 0
  return '█'.repeat(n) + '░'.repeat(Math.max(0, width - n))
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'drive-spec-view',
      description: 'Toggle the drive-spec run pane; /drive-spec-view <spec> shows that spec, /drive-spec-view follow this session\'s run',
      immediate: true,
    })
    void refresh($)
    // Ticks with the pane closed too, to open it once this session's run shows up: it reads local files only.
    $.clock.every(STATUS_MS, () => void refresh($))
    return next(e)
  })

  on('command.run', { command: 'drive-spec-view' }, async ($, e) => {
    const arg = e.args.trim().replace(/^#/, '')
    if (arg === 'follow') {
      await update($, pinned, () => 0)
    } else if (/^\d+$/.test(arg)) {
      await update($, pinned, () => Number(arg))
    } else if (arg === '' && (await isOpen($))) {
      await $.ui.close({ id: PANE })
      return { text: 'drive-spec pane closed.' }
    } else if (arg !== '') {
      return { text: 'Usage: /drive-spec-view [<spec> | follow]' }
    }
    await $.ui.open({ id: PANE, title: TITLE })
    // In the background, as the plan read can take seconds: the pane fills in when it lands.
    void refresh($, true)
    return { text: arg === 'follow' ? 'Following this session\'s run.' : arg ? `Showing spec #${arg}.` : 'drive-spec pane opened.' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button, Link } = $.ui.resolve(e)
    const m = await read($, model)
    const wide = (e.viewport?.columns ?? 80) >= 56
    const issue = (n: number) => (m.repoUrl ? `${m.repoUrl}/issues/${n}` : '')
    const ref = (n: number, href: string, key: string) =>
      href ? <Link key={key} href={href} label={`#${n}`} /> : <Text>{`#${n}`}</Text>
    const chip = (text: string, color: string) => (
      <Box flexShrink={0}><Text backgroundColor={color} color="inverseText" bold>{` ${text} `}</Text></Box>
    )
    const refreshButton = (
      <Button key="refresh" plain dimColor onPress={() => void refresh($, true)}>↻ refresh</Button>
    )
    const usageLine = m.usage && (
      <Box key="usage" flexDirection="row" flexWrap="wrap" columnGap={3}>
        {m.usage.limits.map(l => {
          const c = l.pct < 50 ? 'success' : l.pct < 80 ? 'warning' : 'error'
          return (
            <Box key={`limit-${l.name}`} flexDirection="row" gap={1} flexShrink={0}>
              <Text color="subtle" bold>{l.name}</Text>
              <Text color={c}>{bar(l.pct, 100, 10)}</Text>
              <Text color={c} bold>{`${l.pct}%`}</Text>
              {l.resets && <Text color="subtle">{`resets ${l.resets}`}</Text>}
            </Box>
          )
        })}
        {m.usage.staleAgo !== undefined && <Text dimColor>{`as of ${ago(m.usage.staleAgo)} ago`}</Text>}
      </Box>
    )

    const run = m.run
    if (!run) {
      return (
        <Box flexDirection="column">
          <Box flexDirection="row" justifyContent="space-between">
            <Text bold color="claude">⚙ drive-spec runs</Text>
            {refreshButton}
          </Box>
          {usageLine}
          {m.error && <Text color="error" wrap="wrap">{m.error}</Text>}
          {m.runs.length === 0 && !m.error && <Text dimColor>No drive-spec run in this repo.</Text>}
          {m.runs.map(r => (
            <Box key={`run-${r.spec}`} flexDirection="row" gap={1} marginTop={1}>
              {chip(r.state, STATE_COLOR[r.state] ?? 'inactive')}
              <Box flexShrink={0}>
                <Button key={`pick-${r.spec}`} plain onPress={() => void update($, pinned, () => r.spec).then(() => refresh($, true))}>
                  {`spec #${r.spec}`}
                </Button>
              </Box>
              <Box flexShrink={0}><Text dimColor>{r.step}</Text></Box>
              <Text dimColor wrap="truncate-end">{r.summary}</Text>
            </Box>
          ))}
        </Box>
      )
    }

    const i = STEPS.indexOf(run.step)
    const stalled = run.age !== undefined && run.age > STALE_RUN_S && run.state === 'running'
    const memoryWait = stalled ? '' : run.memoryWait
    const color = memoryWait ? 'warning' : STATE_COLOR[run.state] ?? 'inactive'
    const landed = run.slices.filter(s => s.state === 'landed').length
    const pr = /\/pull\/(\d+)/.exec(run.prUrl)?.[1]

    const step = (j: number) => {
      const name = `${String(j + 1).padStart(2)} ${STEPS[j]}`
      if (j === i && run.state !== 'done') return <Text key={`s${j}`} color={color} bold>{`▶ ${name}`}</Text>
      if (run.state === 'done' || j < i) return <Text key={`s${j}`} dimColor>{`✓ ${name}`}</Text>
      return <Text key={`s${j}`} color="subtle">{`○ ${name}`}</Text>
    }
    const half = Math.ceil(STEPS.length / 2)

    const slice = (s: SliceView) => {
      const [glyph, c] = SLICE_LOOK[s.state] ?? ['?', 'inactive']
      const a = s.agent
      const right = s.state === 'landed' && s.landedAgo !== undefined ? `landed ${ago(s.landedAgo)} ago`
        : s.waitingOn.length ? `after ${s.waitingOn.map(b => `#${b}`).join(', ')}` : s.state
      return (
        <Box key={`slice-${s.number}`} flexDirection="column" borderStyle="round" borderColor={s.state === 'todo' ? 'subtle' : c} paddingX={1}>
          <Box flexDirection="row" gap={1}>
            <Box flexShrink={0}><Text color={c} bold>{glyph}</Text></Box>
            <Box flexGrow={1}>{ref(s.number, s.pr && m.repoUrl ? `${m.repoUrl}/pull/${s.pr}` : issue(s.number), `ref-${s.number}`)}</Box>
            <Box flexShrink={0}><Text color={s.state === 'todo' ? 'subtle' : c}>{right}</Text></Box>
          </Box>
          <Text dimColor={s.state === 'landed'} wrap="wrap">{s.title || '(title not read yet)'}</Text>
          {a && (
            <Box flexDirection="row" gap={1}>
              <Text color="subtle">⤷</Text>
              <Box flexShrink={0}><Text color={c} bold>{a.role}</Text></Box>
              {a.elapsed !== undefined && <Box flexShrink={0}><Text dimColor>{ago(a.elapsed)}</Text></Box>}
              {a.restarts > 0 && <Box flexShrink={0}><Text color="warning">restarted</Text></Box>}
              {a.quiet !== undefined && a.quiet > STALE_AGENT_S && !a.isQueued && (
                <Box flexShrink={0}><Text color="warning" bold>{`⚠ quiet ${ago(a.quiet)}`}</Text></Box>
              )}
            </Box>
          )}
          {a && (a.isQueued || a.action) && (
            <Box paddingLeft={2}>
              <Text dimColor wrap="wrap">{a.isQueued ? 'waiting to integrate' : a.action}</Text>
            </Box>
          )}
        </Box>
      )
    }

    return (
      <Box flexDirection="column">
        <Box flexDirection="row" justifyContent="space-between">
          <Box flexDirection="row" gap={1}>
            <Text bold color="claude">⚙</Text>
            {m.repoUrl ? <Link key="spec" href={issue(run.spec)} label={`spec #${run.spec}`} /> : <Text bold>{`spec #${run.spec}`}</Text>}
            <Text dimColor>{`◎ ${run.why}`}</Text>
          </Box>
          {refreshButton}
        </Box>
        {usageLine}
        {run.title && <Text bold wrap="wrap">{run.title}</Text>}
        {m.error && <Text color="error" wrap="wrap">{m.error}</Text>}

        {run.question && (
          <Box flexDirection="column" marginTop={1} borderStyle="round" borderColor={run.isBlocking ? 'warning' : 'subtle'} paddingX={1}>
            <Text bold color={run.isBlocking ? 'warning' : 'subtle'}>{run.isBlocking ? '▲ waiting on you' : 'note for you'}</Text>
            <Text wrap="wrap">{run.question}</Text>
          </Box>
        )}

        {memoryWait && (
          <Box flexDirection="column" marginTop={1} borderStyle="round" borderColor="warning" paddingX={1}>
            <Text bold color="warning">▲ waiting for memory</Text>
            <Text wrap="wrap">{memoryWait}</Text>
          </Box>
        )}

        <Box flexDirection="column" marginTop={1} borderStyle="round" borderColor={color} paddingX={1}>
          <Box flexDirection="row" gap={1}>
            {chip(run.state.toUpperCase(), color)}
            <Text bold wrap="truncate-end">{i >= 0 ? `step ${i + 1} of ${STEPS.length} · ${run.step}` : run.step && `step ${run.step}`}</Text>
            {run.age !== undefined && (
              <Box flexShrink={0}><Text color={stalled ? 'error' : 'subtle'} bold={stalled}>{`updated ${ago(run.age)} ago`}</Text></Box>
            )}
          </Box>
          {run.summary && <Text wrap="wrap">{run.summary}</Text>}
          {run.next && run.next !== 'none' && (
            <Box flexDirection="row" gap={1}>
              <Box flexShrink={0}><Text color="subtle">next</Text></Box>
              <Text dimColor wrap="wrap">{run.next}</Text>
            </Box>
          )}
        </Box>

        <Box flexDirection={wide ? 'row' : 'column'} marginTop={1} borderStyle="round" borderColor="subtle" paddingX={1} gap={wide ? 3 : 0}>
          <Box flexDirection="column">{STEPS.slice(0, wide ? half : STEPS.length).map((_, j) => step(j))}</Box>
          {wide && <Box flexDirection="column">{STEPS.slice(half).map((_, j) => step(j + half))}</Box>}
        </Box>

        <Box flexDirection="column" marginTop={1} borderStyle="round" borderColor="subtle" paddingX={1}>
          {run.slices.length > 0 && (
            <Box flexDirection="row" gap={1}>
              <Text color={color}>{bar(landed, run.slices.length, 20)}</Text>
              <Text bold>{`${landed}/${run.slices.length} landed`}</Text>
            </Box>
          )}
          {pr && (
            <Box flexDirection="row" gap={1}>
              <Text color="subtle">PR    </Text>
              <Link key="pr" href={run.prUrl} label={`#${pr}`} />
            </Box>
          )}
          {run.base && <Text><Text color="subtle">base   </Text>{run.base}</Text>}
          {run.branch && <Text dimColor wrap="truncate-end"><Text color="subtle">branch </Text>{run.branch}</Text>}
        </Box>

        <Box marginTop={1}><Text color="subtle" bold>{`SLICES  ${run.slices.length}`}</Text></Box>
        {run.slices.length === 0 && <Text dimColor>No slices read yet.</Text>}
        <Box flexDirection="column">{run.slices.map(slice)}</Box>
      </Box>
    )
  })
}
