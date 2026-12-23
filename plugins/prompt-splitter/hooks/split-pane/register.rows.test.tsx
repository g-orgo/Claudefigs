import { expect, test } from 'claude-code/testing'

import {
  classifyStop,
  isComplete,
  readyGroups,
  stateText,
  type StopContext,
  type StopInfo,
  type StopRow,
} from './register'

const NOW = 1_000_000
const endTurn = (text: string): string =>
  JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text }], stop_reason: 'end_turn' } })

const ctx = (overrides: Partial<StopContext> = {}): StopContext => ({
  busy: false,
  leftoverDone: false,
  alive: false,
  displaced: false,
  now: NOW,
  mtimeMs: NOW - 1_000,
  ...overrides,
})

// A child row of group 'g'; `index` is its item number, `after` the items it waits for.
const row = (overrides: Partial<StopRow> = {}): StopRow => ({
  id: 'a1b2c3d4',
  sessionId: 'a1b2c3d4-0000-0000-0000-000000000000',
  name: 'n',
  label: 'L',
  group: 'g',
  cwd: '/',
  startedMs: 0,
  isRunning: false,
  index: 1,
  total: 2,
  parent: 'p',
  isWaiting: false,
  after: [],
  chain: 0,
  itemLabel: 'item',
  mode: 'async',
  awaitsAnswer: false,
  failed: false,
  blocked: true,
  ...overrides,
})

const stop = (overrides: Partial<StopInfo> = {}): StopInfo => ({ kind: 'limit', gaveUp: false, ...overrides })

test('a settled end_turn is finished even when the agent state is stopped', () => {
  expect(classifyStop(endTurn('pronto'), ctx({ state: 'stopped' }))).toBe('finished')
})

test('a limit child is not complete and its delivery waits', () => {
  const child = row({ stop: stop({ kind: 'limit' }), blocked: false })
  expect(isComplete(child)).toBe(false)
  expect(readyGroups([child], [])).toEqual([])
  expect(stateText(child, [child])).toBe('parou no limite de uso, retoma sozinho')
})

test('a limit child with a known reset time shows the time', () => {
  const resumeAt = new Date(2026, 11, 22, 14, 5).getTime() / 1000
  const child = row({ stop: stop({ kind: 'limit', resumeAt }) })
  expect(stateText(child, [child])).toBe('parou no limite de uso, retoma as 14:05')
})

test('every unfinished kind has its label and is not complete', () => {
  const cases: [StopInfo['kind'], string][] = [
    ['error', 'parou por erro, retoma sozinho'],
    ['cut', 'interrompida, retoma sozinho'],
    ['thrashing', 'contexto cheio, retoma sozinho'],
    ['user_stopped', 'parada por voce, nao terminou'],
    ['displaced', 'nao terminou, a sessao foi trocada'],
    ['unknown', 'estado desconhecido'],
  ]
  for (const [kind, label] of cases) {
    const child = row({ stop: stop({ kind }), blocked: false })
    expect(isComplete(child)).toBe(false)
    expect(stateText(child, [child])).toBe(label)
  }
})

test('a gave up child is settled for delivery but not complete', () => {
  const child = row({ stop: stop({ kind: 'error', gaveUp: true, reason: 'boom' }), blocked: false })
  expect(isComplete(child)).toBe(false)
  expect(readyGroups([child], [])).toEqual(['g'])
  expect(stateText(child, [child])).toBe('parou sem terminar: boom')
})

test('a user stopped child is settled for delivery but not complete', () => {
  const child = row({ stop: stop({ kind: 'user_stopped' }), blocked: false })
  expect(readyGroups([child], [])).toEqual(['g'])
  expect(isComplete(child)).toBe(false)
})

test('a finished stop kind keeps the row as before', () => {
  const child = row({ stop: stop({ kind: 'finished' }) })
  expect(isComplete(child)).toBe(true)
  expect(readyGroups([child], [])).toEqual(['g'])
})

test('a marked child is complete and wins over busy', () => {
  const child = row({ marked: true, isRunning: true, blocked: false, stop: stop({ kind: 'unknown' }) })
  expect(isComplete(child)).toBe(true)
  expect(stateText(child, [child])).toBe('concluida (marcada)')
  expect(readyGroups([child], [])).toEqual(['g'])
})

test('a dependent of a cut child stays waiting', () => {
  const cut = row({ index: 1, stop: stop({ kind: 'cut' }), blocked: false })
  const dependent = row({ id: 'e5f6a7b8', index: 2, isWaiting: true, after: [1], blocked: false })
  expect(readyGroups([cut, dependent], [])).toEqual([])
  expect(stateText(dependent, [cut, dependent])).toBe('aguardando L')
})

test('a dependent of a user stopped child is blocked and the group is delivered', () => {
  const stopped = row({ index: 1, stop: stop({ kind: 'user_stopped' }), blocked: false })
  const dependent = row({ id: 'e5f6a7b8', index: 2, isWaiting: true, after: [1], blocked: false })
  expect(readyGroups([stopped, dependent], [])).toEqual(['g'])
  expect(stateText(dependent, [stopped, dependent])).toBe('bloqueada: item 1 nao terminou')
})

test('a row without stop or mark behaves as before', () => {
  const running = row({ isRunning: true, blocked: false })
  expect(isComplete(running)).toBe(false)
  expect(stateText(running, [running])).toBe('rodando')
  const idle = row({ blocked: true })
  expect(stateText(idle, [idle])).toBe('concluida, aguarda voce')
})

test('a chain of waiting items is blocked by the unfinished root and the group is delivered', () => {
  const root = row({ index: 1, stop: stop({ kind: 'user_stopped' }), blocked: false })
  const middle = row({ id: 'e5f6a7b8', index: 2, isWaiting: true, after: [1], blocked: false })
  const last = row({ id: 'c9d0e1f2', index: 3, isWaiting: true, after: [2], blocked: false })
  expect(readyGroups([root, middle, last], [])).toEqual(['g'])
  expect(stateText(last, [root, middle, last])).toBe('bloqueada: item 1 nao terminou')
})

test('a dependency cycle among waiting items ends and is not treated as blocked', () => {
  const first = row({ id: 'e5f6a7b8', index: 1, isWaiting: true, after: [2], blocked: false })
  const second = row({ id: 'c9d0e1f2', index: 2, isWaiting: true, after: [1], blocked: false })
  expect(readyGroups([first, second], [])).toEqual([])
  expect(stateText(first, [first, second])).toBe('aguardando L')
})

test('a gave-up root blocks a waiting chain through every waiting item, and a cycle beside it does not loop', () => {
  const root = row({ index: 1, stop: stop({ kind: 'error', gaveUp: true, reason: 'boom' }), blocked: false })
  const middle = row({ id: 'e5f6a7b8', index: 2, isWaiting: true, after: [1], blocked: false })
  const last = row({ id: 'c9d0e1f2', index: 3, isWaiting: true, after: [2], blocked: false })
  const loopA = row({ id: 'f1f2f3f4', index: 4, isWaiting: true, after: [5], blocked: false })
  const loopB = row({ id: 'a5a6a7a8', index: 5, isWaiting: true, after: [4], blocked: false })
  const all = [root, middle, last, loopA, loopB]
  expect(stateText(last, all)).toBe('bloqueada: item 1 nao terminou')
  expect(stateText(loopA, all)).toBe('aguardando L')
})
