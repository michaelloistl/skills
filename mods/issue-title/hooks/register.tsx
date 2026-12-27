import type { EngineInterface, Register } from 'claude-code'

const TICK_MS = 3_000
const FRESH_MS = 10 * 60_000 // a title read is kept this long, so a retitled issue shows
const RETRY_MS = 2_000 // doubles per failure, up to FRESH_MS: at startup Linear is not connected yet
// The Linear plugin's server, one added by hand, and the claude.ai connector.
const LINEAR_SERVERS = ['plugin:linear:linear', 'linear', 'claude.ai Linear']

export type Ref = { kind: 'github' | 'linear'; id: string }
export type Issue = { title: string; url?: string }
type SessionRecord = { sessionId?: unknown; name?: unknown; nameSource?: unknown }

/** The issue a session name gives: a Linear key in capitals (`FOL-2505`), `#904`, or a number standing between
 * dashes, underscores or spaces (`904`, `spec-904`, `904-export`), so a version such as `0.15.0` is none. A bare number
 * counts only in a name the person gave: a generated one can hold any number. */
export function issueRef(name: string, isGiven: boolean): Ref | undefined {
  const key = /(?<![A-Za-z0-9])(?!GH-)[A-Z][A-Z0-9]{1,9}-\d+(?![A-Za-z0-9.])/.exec(name)
  if (key) return { kind: 'linear', id: key[0] }
  const number = /#(\d+)\b/.exec(name) ?? (isGiven ? /(?:^|[-_\s])(\d+)(?=$|[-_\s])/.exec(name) : null)
  return number ? { kind: 'github', id: number[1]! } : undefined
}

/** The line to draw: an OSC 8 link to the issue, which the terminal opens on cmd+click. */
export function titleLine(ref: Ref, { title, url }: Issue): string {
  const text = `${ref.kind === 'github' ? '#' : ''}${ref.id} ${title.replace(/[\s\x00-\x1f\x7f]+/g, ' ').trim()}`
  return url ? `\x1b]8;;${url}\x1b\\${text}\x1b]8;;\x1b\\` : text
}

function issueIn(json: string): Issue | undefined {
  try {
    const { title, url } = (JSON.parse(json) ?? {}) as { title?: unknown; url?: unknown }
    if (typeof title !== 'string' || !title.trim()) return undefined
    return typeof url === 'string' && /^https:\/\/[\x21-\x7e]+$/.test(url) ? { title, url } : { title }
  } catch {
    return undefined
  }
}

async function fetchIssue($: EngineInterface, ref: Ref, cwd: string): Promise<Issue | undefined> {
  if (ref.kind === 'github') {
    try {
      const r = await $.process.run(['gh', 'issue', 'view', ref.id, '--json', 'title,url'], { cwd, timeoutMs: 20_000 })
      return r.exitCode === 0 ? issueIn(r.stdout) : undefined
    } catch {
      return undefined
    }
  }
  for (const server of LINEAR_SERVERS) {
    try {
      const r = await $.mcp.call(server, 'get_issue', { id: ref.id, fields: ['title', 'url'] })
      if (r.isError) continue
      for (const block of r.content) {
        const issue = block.type === 'text' && typeof block.text === 'string' ? issueIn(block.text) : undefined
        if (issue) return issue
      }
    } catch {
      // Not a server of this session, or not connected: try the next.
    }
  }
  return undefined
}

let sessionFile: string | undefined

/** This session's record in `<config>/sessions/`, which holds its name: the API does not give it. */
async function sessionRecord($: EngineInterface, id: string): Promise<SessionRecord | undefined> {
  const own = async (path: string): Promise<SessionRecord | undefined> => {
    try {
      const record = JSON.parse(await $.fs.read(path)) as SessionRecord | null
      return record?.sessionId === id ? record : undefined
    } catch {
      return undefined
    }
  }
  const known = sessionFile ? await own(sessionFile) : undefined
  if (known) return known
  sessionFile = undefined
  const config = (await $.env.get('CLAUDE_CONFIG_DIR')) || `${(await $.env.get('HOME')) ?? ''}/.claude`
  try {
    for (const { name } of await $.fs.list(`${config}/sessions`)) {
      if (!/^\d+\.json$/.test(name)) continue
      const path = `${config}/sessions/${name}`
      const record = await own(path)
      if (!record) continue
      sessionFile = path
      return record
    }
  } catch {
    // No sessions folder: no name to read.
  }
  return undefined
}

type Entry = { issue?: Issue; failures: number; dueAt: number }
const entries = new Map<string, Entry>()
let shown: string | undefined
let isBusy = false

function show($: EngineInterface, text: string | undefined): void {
  if (text === shown) return
  shown = text
  $.ui.invalidate('ui.render')
}

async function refresh($: EngineInterface): Promise<void> {
  if (isBusy) return
  isBusy = true
  try {
    const id = await $.session.id()
    const record = await sessionRecord($, id)
    const ref = typeof record?.name === 'string' ? issueRef(record.name, record.nameSource === 'user') : undefined
    if (!ref) return show($, undefined)
    const cwd = await $.session.cwd()
    const key = ref.kind === 'github' ? `${cwd} ${ref.id}` : ref.id
    const entry = entries.get(key) ?? { failures: 0, dueAt: 0 }
    entries.set(key, entry)
    show($, entry.issue && titleLine(ref, entry.issue))
    if ((await $.clock.now()) < entry.dueAt) return
    const issue = await fetchIssue($, ref, cwd)
    entry.failures = issue ? 0 : entry.failures + 1
    entry.issue = issue ?? entry.issue
    const wait = issue ? FRESH_MS : Math.min(FRESH_MS, RETRY_MS * 2 ** (entry.failures - 1))
    entry.dueAt = (await $.clock.now()) + wait
    show($, entry.issue && titleLine(ref, entry.issue))
  } finally {
    isBusy = false
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    if (e.isInteractive) {
      void refresh($)
      $.clock.every(TICK_MS, () => void refresh($))
    }
    return next(e)
  })

  // A line of its own above the settings' status line. `$.ui.status` would mark it as a warning, with the mod's name.
  on('ui.render', { component: 'StatusLine' }, ($, e, next) => {
    if (!shown) return next(e)
    return next({ ...e, props: { ...e.props, text: e.props.text ? `${shown}\n${e.props.text}` : shown } })
  })
}
