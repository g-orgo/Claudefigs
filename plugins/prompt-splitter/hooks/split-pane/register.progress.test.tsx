import { expect, mock, test } from 'claude-code/testing'

import { DONE_MARK, mergeSteps, PENDING_MARK, progressHistory, progressOf, progressSummary, trackSteps, weavePrompt } from './register'

// The "Progresso atual" text at the bottom of the list: what every running item is doing now.

let n = 0
const line = (type: string, content: unknown) =>
  JSON.stringify({ type, uuid: `u${++n}`, timestamp: new Date(n * 1000).toISOString(), message: { content } })
const says = (text: string) => line('assistant', [{ type: 'text', text }])
const calls = (name: string, input = {}) => line('assistant', [{ type: 'tool_use', name, input }])
const asks = (text: string) => line('user', text)
const result = () => line('user', [{ type: 'tool_result', content: 'ok' }])

const of = (...lines: string[]) => progressOf(trackSteps(lines.join('\n')))
const item = (id: string, title: string, text: string, done: { at: number; text: string }[] = []) => ({ id, itemLabel: id, title, text, done })

test('progressOf takes the last reply as current, past tool calls, results and a cut first line', () => {
  const got = of('"cut":1}', asks('faca'), says('Antes.'), says('Corrijo  **o**\n`mock`.'), calls('Bash'), result())
  expect(got.text).toBe('Corrijo o mock.')
  expect(got.done.map(d => d.text).join('|')).toBe('Antes.')
})

test('progressOf: replies above a newer prompt are history, and the activity is the current step', () => {
  const got = of(says('Pronto.'), asks('agora outro'), calls('Read'), result())
  expect(got.text).toBe('Lendo arquivos.')
  expect(got.done.map(d => d.text).join('|')).toBe('Pronto.')
  expect(of(asks('agora')).text).toBe('Comecando agora.')
  expect(of('').text).toBe('Comecando agora.')
})

test('progressOf keeps the last five replies and completes a quiet session with its concrete steps', () => {
  const many = of(calls('Write', { file_path: '/w/x.ts' }), ...[1, 2, 3, 4, 5, 6, 7].map(i => says(`M${i}.`)))
  expect(many.done.map(d => d.text).join('|')).toBe('M2.|M3.|M4.|M5.|M6.')
  const quiet = of(says('Um.'), calls('Edit', { file_path: '/w/a.ts' }), calls('Bash'), calls('Edit', { file_path: '/w/a.ts' }), calls('Agent', { description: 'Footer' }), says('Dois.'))
  expect(quiet.text).toBe('Dois.')
  expect(quiet.done.map(d => d.text).join('|')).toBe('Um.|Editou a.ts|Delegou a um subagent: Footer')
})

test('mergeSteps drops the overlap of two reads and keeps replies buried under many calls', () => {
  const first = [says('Um.'), calls('Bash')]
  const steps = mergeSteps(trackSteps(first.join('\n')), trackSteps([first[1], ...Array.from({ length: 200 }, () => calls('Bash'))].join('\n')))
  expect(steps.filter(s => s.kind === 'reply').length).toBe(1)
  expect(new Set(steps.map(s => s.key)).size).toBe(steps.length)
  expect(steps.length < 60).toBe(true)
})

test('progressHistory interleaves the items by time with their labels and drops the oldest lines that do not fit', () => {
  const a = item('1', 'Login', 'x', [{ at: 1, text: 'A1.' }, { at: 4, text: 'A2.' }])
  const b = item('2', 'Footer', 'y', [{ at: 2, text: 'B1.' }])
  expect(progressHistory([a, b], 20, 50).join('|')).toBe(`${DONE_MARK} 1 A1.|${DONE_MARK} 2 B1.|${DONE_MARK} 1 A2.`)
  expect(progressHistory([a], 20, 50).join('|')).toBe(`${DONE_MARK} A1.|${DONE_MARK} A2.`)
  expect(progressHistory([a, b], 1, 50).join('|')).toBe(`${DONE_MARK} 1 A2.`)
  expect(progressHistory([a, b], 0, 50).length).toBe(0)
  const long = item('1', 'Login', 'x', [{ at: 1, text: `Uma frase inteira que cabe. ${'resto '.repeat(40)}` }])
  expect(progressHistory([long], 20, 50).join('|')).toBe(`${DONE_MARK} Uma frase inteira que cabe.`)
})

test('progressSummary: nothing, one item verbatim, several joined', () => {
  const a = item('1', 'Login', 'Corrijo o login.')
  const b = item('2', 'Footer', 'Monto o footer.')
  expect(progressSummary({ items: [] })).toBe('')
  expect(progressSummary({ items: [a], woven: { ids: '1,2', text: 'junto' } })).toBe('Corrijo o login.')
  expect(progressSummary({ items: [a, b] })).toBe('Em "Login": Corrijo o login. Enquanto isso, em "Footer": Monto o footer.')
  expect(progressSummary({ items: [a, b], woven: { ids: '1,2', text: 'junto' } })).toBe('junto')
  expect(progressSummary({ items: [a, b], woven: { ids: '1,3', text: 'velho' } })).toBe('Em "Login": Corrijo o login. Enquanto isso, em "Footer": Monto o footer.')
  expect(weavePrompt([a, b]).includes('Corrijo o login.') && weavePrompt([a, b]).includes('Monto o footer.')).toBe(true)
})

const record = (id: string, index: number, title: string) =>
  JSON.stringify({ id, name: `split-${id}`, title, cwd: '/w', started: 1000, parent: 'me-0000', group: 'g1', index, total: 2 })

// A parent session with the given running children; returns the clock, the model calls and the drawn pane.
async function session($: any, on: any, ids: string[], answer: () => any) {
  const asked: any[] = []
  const titles: Record<string, string> = { aaaaaaaa: 'Login', bbbbbbbb: 'Footer' }
  on('session.start', (_: any, e: any) => ({ cwd: e.cwd }))
  on('command.register', () => ({ value: { command: 'x' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.status', () => ({ value: undefined }))
  on('env.get', (_: any, e: any) => ({ value: e.name === 'HOME' ? '/h' : undefined }))
  on('session.id', () => ({ value: 'me-0000' }))
  on('session.cwd', () => ({ value: '/w' }))
  on('fs.list', () => ({ value: [] }))
  on('fs.stat', () => ({ value: { size: 10, mtimeMs: 1, kind: 'file' } }))
  on('fs.read', (_: any, e: any) => {
    if (e.path.endsWith('prompt-splitter.jsonl')) return { value: ids.map((id, i) => record(id, i + 1, titles[id] ?? id)).join('\n') }
    const id = ids.find(i => e.path.includes(i))
    return { value: id ? [says(`Li ${titles[id]}.`), says(`Mexendo em ${titles[id]}.`)].join('\n') : '' }
  })
  const agents = ids.map(id => ({ id, sessionId: `${id}-full`, status: 'busy', state: 'working', cwd: '/w' }))
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify(agents), stderr: '' } }))
  on('model.complete', (_: any, e: any) => {
    asked.push(e)
    return { value: answer() }
  })
  const clock = mock.clock(on, { now: 2000 })
  await $.session.start({ cwd: '/w', source: 'startup' })
  const ui = await $.ui.mount({ plugin: 'prompt-splitter', component: 'Pane', requestId: 'split-sessions', surface: 'terminal',
    props: { title: 'Splits', isFocused: false, bodyColumns: 50, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } })
  return { asked, clock, ui }
}

const usage = { input_tokens: 1, output_tokens: 1, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 }

test('one running item shows its own words and never calls the model', async ($, on) => {
  const { asked, clock, ui } = await session($, on, ['aaaaaaaa'], () => ({}))
  await clock.advance(3000)
  await clock.advance(3000)
  expect((await ui.find({ type: 'Text', text: /Progresso atual/ }))?.text).toBe('Progresso atual (1)')
  expect((await ui.find({ type: 'Text', text: /Mexendo/ }))?.text).toBe(`${PENDING_MARK} Mexendo em Login.`)
  expect((await ui.find({ type: 'Text', text: /Li Login/ }))?.text).toBe(`${DONE_MARK} Li Login.`)
  expect(asked.length).toBe(0)
  await ui.unmount()
})

test('several running items show the joint text, asked once while nothing changes', async ($, on) => {
  const { asked, clock, ui } = await session($, on, ['aaaaaaaa', 'bbbbbbbb'], () => ({ isAnswered: true, text: 'Enquanto mexo no login, monto o footer.', usage, model: 'haiku' }))
  for (let i = 0; i < 12; i++) await clock.advance(3000)
  expect((await ui.find({ type: 'Text', text: /Enquanto mexo/ }))?.text).toBe(`${PENDING_MARK} Enquanto mexo no login, monto o footer.`)
  expect((await ui.find({ type: 'Text', text: /Li Footer/ }))?.text).toBe(`${DONE_MARK} 2 Li Footer.`)
  expect(asked.length).toBe(1)
  await ui.unmount()
})

test('a failed model call keeps the plain joined text and is retried at the throttled pace', async ($, on) => {
  const { asked, clock, ui } = await session($, on, ['aaaaaaaa', 'bbbbbbbb'], () => ({ isAnswered: false, reason: 'aborted', usage }))
  for (let i = 0; i < 12; i++) await clock.advance(3000)
  expect((await ui.find({ type: 'Text', text: /Em "Login"/ }))?.text).toBe(`${PENDING_MARK} Em "Login": Mexendo em Login. Enquanto isso, em "Footer": Mexendo em Footer.`)
  expect(asked.length > 0 && asked.length <= 2).toBe(true)
  await ui.unmount()
})
