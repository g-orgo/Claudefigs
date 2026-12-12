import { expect, mock, test } from 'claude-code/testing'

import { progressSummary, progressText, weavePrompt } from './register'

// The "Progresso atual" text at the bottom of the list: what every running item is doing now.

const says = (text: string) => JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text }] } })
const calls = (name: string) => JSON.stringify({ type: 'assistant', message: { content: [{ type: 'tool_use', name }] } })
const asks = (text: string) => JSON.stringify({ type: 'user', message: { content: text } })
const result = JSON.stringify({ type: 'user', message: { content: [{ type: 'tool_result', content: 'ok' }] } })

const item = (id: string, title: string, text: string) => ({ id, itemLabel: id, title, text })

test('progressText takes the last reply, past tool calls, results and a cut first line', () => {
  expect(progressText(['"cut":1}', asks('faca'), says('Antes.'), says('Corrijo  o\nmock.'), calls('Bash'), result].join('\n'))).toBe('Corrijo o mock.')
})

test('progressText ignores replies above a newer prompt and falls back to the activity', () => {
  expect(progressText([says('Pronto.'), asks('agora outro'), calls('Read'), result].join('\n'))).toBe('Lendo arquivos.')
  expect(progressText([says('Pronto.'), asks('agora outro')].join('\n'))).toBe('Comecando agora.')
  expect(progressText('')).toBe('Comecando agora.')
})

test('progressText cuts a long reply at a whole word', () => {
  const text = progressText(says('palavra '.repeat(200)))
  expect(text.length <= 603 && text.endsWith('palavra...')).toBe(true)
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
    return { value: id ? says(`Mexendo em ${titles[id]}.`) : '' }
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
  expect((await ui.find({ type: 'Text', text: /^Mexendo/ }))?.text).toBe('Mexendo em Login.')
  expect(asked.length).toBe(0)
  await ui.unmount()
})

test('several running items show the joint text, asked once while nothing changes', async ($, on) => {
  const { asked, clock, ui } = await session($, on, ['aaaaaaaa', 'bbbbbbbb'], () => ({ isAnswered: true, text: 'Enquanto mexo no login, monto o footer.', usage, model: 'haiku' }))
  for (let i = 0; i < 12; i++) await clock.advance(3000)
  expect((await ui.find({ type: 'Text', text: /^Enquanto/ }))?.text).toBe('Enquanto mexo no login, monto o footer.')
  expect(asked.length).toBe(1)
  await ui.unmount()
})

test('a failed model call keeps the plain joined text and is retried at the throttled pace', async ($, on) => {
  const { asked, clock, ui } = await session($, on, ['aaaaaaaa', 'bbbbbbbb'], () => ({ isAnswered: false, reason: 'aborted', usage }))
  for (let i = 0; i < 12; i++) await clock.advance(3000)
  expect((await ui.find({ type: 'Text', text: /^Em "Login"/ }))?.text).toBe('Em "Login": Mexendo em Login. Enquanto isso, em "Footer": Mexendo em Footer.')
  expect(asked.length > 0 && asked.length <= 2).toBe(true)
  await ui.unmount()
})
