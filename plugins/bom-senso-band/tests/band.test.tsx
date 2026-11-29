import { expect, mock, test } from 'claude-code/testing'

const BAND = { plugin: 'bom-senso-band', surface: 'terminal', component: 'AbovePrompt' } as const

// Stands for what the poller stored: the pending example and the last tick.
const seed = (on: any, pending: unknown, now: number) =>
  on('state.get', (_: unknown, e: { key: string }) => ({
    value: { value: e.key === 'pending' ? pending : now, version: 0 },
  }))

test('a pending example shows its countdown and can be declined', async ($, on) => {
  const runs: string[][] = []
  on('process.run', (_, e) => {
    runs.push([...e.argv])

    return { value: { exitCode: 0, stdout: 'Recusado: abc\n', stderr: '' } }
  })
  seed(on, { id: 'abc', rule: 'Regra de teste', deadline: 20_000 }, 5_000)

  const ui = await $.ui.mount({ ...BAND, props: { hasSurvey: false } })
  expect(await ui.find({ type: 'Text', text: /aceito em 15s/ })).toBeDefined()
  await ui.press({ key: 'decline' })
  expect(runs.some(argv => argv.includes('decline'))).toBe(true)
  await ui.unmount()
})

test('an expired example shows nothing', async ($, on) => {
  seed(on, { id: 'abc', rule: 'r', deadline: 1_000 }, 5_000)

  const ui = await $.ui.mount({ ...BAND, props: { hasSurvey: false } })
  expect(await ui.find({ type: 'Button' })).toBeUndefined()
  await ui.unmount()
})

const QUESTION = {
  question: 'Qual caminho?',
  header: 'Caminho',
  multiSelect: false,
  options: [
    { label: 'Rapido (Recommended)', description: 'a' },
    { label: 'Lento', description: 'b' },
  ],
}

// Stands for the engine's dialog: records that it opened and answers "Lento".
const dialog = (on: any, opened: string[]) =>
  on('tool.call', { tool: 'AskUserQuestion' }, (_: unknown, e: any) => {
    opened.push(e.tool)
    return { result: { questions: e.questions, answers: { [QUESTION.question]: 'Lento' } } }
  })

test('a question with a recommended option is answered by it after 5 s', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000 })
  const opened: string[] = []
  dialog(on, opened)

  const call = $.tool.call({ tool: 'AskUserQuestion', questions: [QUESTION] } as any)
  await clock.advance(0)
  const ui = await $.ui.mount({ ...BAND, props: { hasSurvey: false } as any })
  expect(await ui.find({ type: 'Text', text: /seguindo o recomendado em 5s/ })).toBeDefined()
  await ui.unmount()
  await clock.advance(5_000)

  const ran: any = await call
  expect(ran.result.answers).toEqual({ [QUESTION.question]: 'Rapido (Recommended)' })
  expect(ran.context.length).toBe(1)
  expect(opened.length).toBe(0)
})

test('pressing "Ver alternativas" opens the dialog instead', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000 })
  const opened: string[] = []
  dialog(on, opened)

  const call = $.tool.call({ tool: 'AskUserQuestion', questions: [QUESTION] } as any)
  await clock.advance(1_000)
  const ui = await $.ui.mount({ ...BAND, props: { hasSurvey: false } as any })
  await ui.press({ key: 'alternatives' })
  await ui.unmount()
  await clock.advance(500)

  const ran: any = await call
  expect(opened.length).toBe(1)
  expect(ran.result.answers).toEqual({ [QUESTION.question]: 'Lento' })
})

test('a question without a recommended option opens the dialog at once', async ($, on) => {
  mock.clock(on, { now: 1_000 })
  const opened: string[] = []
  dialog(on, opened)
  const plain = { ...QUESTION, options: [{ label: 'A', description: 'a' }, { label: 'B', description: 'b' }] }

  await $.tool.call({ tool: 'AskUserQuestion', questions: [plain] } as any)
  expect(opened.length).toBe(1)
})

test('typing "alternativas" during the window opens the dialog and drops the prompt', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000 })
  const opened: string[] = []
  dialog(on, opened)

  const call = $.tool.call({ tool: 'AskUserQuestion', questions: [QUESTION] } as any)
  await clock.advance(1_000)
  const sent: any = await $.prompt.submit({ text: 'prefiro ver as alternativas' })
  expect(sent.drop).toBeDefined()
  await clock.advance(500)

  await call
  expect(opened.length).toBe(1)
})
