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

// Stands for the engine's dialog: records that it opened and answers "Lento" when told to.
const dialog = (on: any) => {
  const state = { opened: 0, answer: () => {} }
  on('tool.call', { tool: 'AskUserQuestion' }, (_: unknown, e: any) => {
    state.opened++
    return new Promise(resolve => {
      state.answer = () => resolve({ result: { questions: e.questions, answers: { [QUESTION.question]: 'Lento' } } })
    })
  })
  return state
}

// Stands for the terminal: `touched` changes the access time the mod reads.
const terminal = (on: any, name = 'pts/9') => {
  const state = { touched: false }
  on('process.run', (_: unknown, e: any) => {
    const stdout = e.argv[0] === 'sh' ? name : e.argv[0] === 'stat' ? (state.touched ? '200' : '100') : ''
    return { value: { exitCode: 0, stdout: `${stdout}\n`, stderr: '' } }
  })
  return state
}

const ask = ($: any, question: unknown = QUESTION) => $.tool.call({ tool: 'AskUserQuestion', questions: [question] })

const advance = async (clock: any, ms: number) => {
  for (let t = 0; t < ms; t += 250) await clock.advance(250)
}

test('the dialog opens at once and the recommended option is followed after 10 s untouched', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000 })
  const shown = dialog(on)
  terminal(on)
  let done = false
  const call = ask($).then((r: any) => ((done = true), r))

  await advance(clock, 9_500)
  expect(shown.opened).toBe(1)
  expect(done).toBe(false)
  await advance(clock, 1_000)

  const ran: any = await call
  expect(ran.result.answers).toEqual({ [QUESTION.question]: 'Rapido (Recommended)' })
  expect(ran.context.length).toBe(1)
})

test('any interaction cancels the countdown and the dialog waits for the answer', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000 })
  const shown = dialog(on)
  const tty = terminal(on)
  let done = false
  const call = ask($).then((r: any) => ((done = true), r))

  await advance(clock, 9_000)
  tty.touched = true
  await advance(clock, 60_000)
  expect(done).toBe(false)
  shown.answer()

  const ran: any = await call
  expect(ran.result.answers).toEqual({ [QUESTION.question]: 'Lento' })
})

test('an answer within the window is kept', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000 })
  const shown = dialog(on)
  terminal(on)
  const call = ask($)
  await advance(clock, 2_000)
  shown.answer()
  await advance(clock, 500)

  const ran: any = await call
  expect(ran.result.answers).toEqual({ [QUESTION.question]: 'Lento' })
})

test('a question without a recommended option waits with no countdown', async ($, on) => {
  const clock = mock.clock(on, { now: 1_000 })
  const shown = dialog(on)
  terminal(on)
  let done = false
  const plain = { ...QUESTION, options: [{ label: 'A', description: 'a' }, { label: 'B', description: 'b' }] }
  const call = ask($, plain).then((r: any) => ((done = true), r))
  await advance(clock, 30_000)
  expect(shown.opened).toBe(1)
  expect(done).toBe(false)
  shown.answer()
  await call
})
