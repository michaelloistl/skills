import { describe, expect, test } from 'claude-code/testing'

import { issueRef, titleLine } from './register'

// The test runner has timers; the mod's own types leave them out.
declare function setTimeout(fn: () => void, ms: number): unknown

async function until(isDone: () => boolean): Promise<void> {
  for (let i = 0; i < 200 && !isDone(); i++) await new Promise<void>(r => setTimeout(r, 5))
}

const link = (url: string, text: string) => `\x1b]8;;${url}\x1b\\${text}\x1b]8;;\x1b\\`
const GH_URL = 'https://github.com/o/r/issues/904'
const LINEAR_URL = 'https://linear.app/x/issue/FOL-2505/duplicate-a-project'

describe('issueRef', () => {
  test('reads a GitHub number from a name the person gave', () => {
    for (const name of ['904', '#904', 'spec-904', 'drive-spec-904', '904-export', 'fix 904', 'GH-904']) {
      expect(issueRef(name, true)).toEqual({ kind: 'github', id: '904' })
    }
  })

  test('reads a Linear key', () => {
    for (const name of ['FOL-2505', 'spec-FOL-2505', 'FOL-2505-duplicate', 'Fix FOL-2505 today']) {
      expect(issueRef(name, false)).toEqual({ kind: 'linear', id: 'FOL-2505' })
    }
  })

  test('takes no version, word or generated number for an issue', () => {
    for (const name of ['0.15.0', 'v0.13.0', 'release-1.11.0', 'qa', 'p56']) expect(issueRef(name, true)).toBe(undefined)
    expect(issueRef('Portuguese practice p56 7', false)).toBe(undefined)
    expect(issueRef('Fix #904', false)).toEqual({ kind: 'github', id: '904' })
  })
})

test('puts the title on one line', () => {
  expect(titleLine({ kind: 'github', id: '9' }, { title: ' Export\n history ' })).toBe('#9 Export history')
  expect(titleLine({ kind: 'linear', id: 'FOL-9' }, { title: '\x1b[31mExport' })).toBe('FOL-9 [31mExport')
})

test('links the line to the issue', () => {
  expect(titleLine({ kind: 'github', id: '9' }, { title: 'Export', url: 'https://github.com/o/r/issues/9' }))
    .toBe(link('https://github.com/o/r/issues/9', '#9 Export'))
})

test('shows the named issue, follows a rename and clears', async ($, on) => {
  let name = 'spec-904'
  let now = 0
  let tick = () => {}
  const servers: string[] = []
  let ghCalls = 0
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: 'sess-1' }))
  on('session.cwd', () => ({ value: '/repo' }))
  on('env.get', (_, e) => ({ value: e.name === 'HOME' ? '/home' : undefined }))
  on('clock.now', () => ({ value: now }))
  on('fs.list', () => ({
    value: [{ name: '12.json', kind: 'file' as const, size: 1, mtimeMs: 0, isLink: false }],
  }))
  on('fs.read', () => ({ value: JSON.stringify({ sessionId: 'sess-1', name, nameSource: 'user' }) }))
  on('process.run', (_, e) => {
    ghCalls++
    expect(e.argv).toEqual(['gh', 'issue', 'view', '904', '--json', 'title,url'])
    return { value: { exitCode: 0, stdout: JSON.stringify({ title: 'Door Schedule', url: GH_URL }), stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('mcp.call', (_, e) => {
    servers.push(e.server)
    if (e.server !== 'linear') throw new Error('no such server')
    return { value: { isError: false, content: [{ type: 'text', text: JSON.stringify({ title: 'Duplicate a Project', url: LINEAR_URL }) }] } }
  })
  let redraws = 0
  on('ui.invalidate', () => {
    redraws++
    return { value: undefined }
  })
  // What the mod hands the engine to draw.
  const drawn: (string | null)[] = []
  on('ui.render', { component: 'StatusLine' }, (engine, e) => {
    drawn.push(e.props.text)
    const { Text } = engine.ui.resolve(e)
    return <Text>drawn</Text>
  })
  const line = async (text: string | null) => {
    const ui = await $.ui.mount({
      plugin: 'issue-title', surface: 'terminal', component: 'StatusLine',
      props: { text, isManaged: false, isWorking: false, maxRows: 5, columns: 100 },
    })
    await ui.unmount()
    return drawn.at(-1)
  }
  // Each period is asked only once the test lets it through.
  on('clock.every', () => new Promise<{ value: undefined }>(r => { tick = () => r({ value: undefined }) }))

  await $.session.start({ cwd: '/repo', surface: 'terminal', isInteractive: true })
  await until(() => redraws === 1)
  expect(await line('Opus')).toBe(`${link(GH_URL, '#904 Door Schedule')}\nOpus`)
  expect(await line(null)).toBe(link(GH_URL, '#904 Door Schedule'))

  name = 'FOL-2505'
  tick()
  await until(() => redraws === 3)
  expect(await line('Opus')).toBe(`${link(LINEAR_URL, 'FOL-2505 Duplicate a Project')}\nOpus`)
  expect(servers).toEqual(['plugin:linear:linear', 'linear'])

  name = 'qa'
  tick()
  await until(() => redraws === 4)
  expect(await line('Opus')).toBe('Opus')
  expect(ghCalls).toBe(1)
})
