import { expect, test } from 'claude-code/testing'

import { type JobState, readyGroups, type StopEntry, type StopRow, stopOf } from './register'

const NOW = 1_000_000
const RECENT = NOW - 1_000
const OLD = NOW - 600_000

const endTurn = (text: string): string =>
  JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text }], stop_reason: 'end_turn' } })
const pendingTool = JSON.stringify({
  type: 'assistant',
  message: { content: [{ type: 'text', text: 'ok' }], stop_reason: 'tool_use' },
})
const idleJob: JobState = { state: 'done', tempo: 'idle', queued: 0, kinds: ['local_bash'], tasks: 0 }

const entry = (kind: string, overrides: Partial<StopEntry> = {}): StopEntry => ({
  kind,
  since: 1,
  resume_at: null,
  attempts: 0,
  last_resume: null,
  gave_up: false,
  reason: '',
  ...overrides,
})

test('stopOf: busy row with an unsettled turn gets no stop and keeps reading as running', () => {
  const out = stopOf({
    id: 'abcd1234',
    tail: pendingTool,
    agent: { id: 'abcd1234', status: 'busy', state: 'working', pid: 1 },
    mtimeMs: RECENT,
    now: NOW,
  })
  expect(out).toBeUndefined()
})

test('stopOf: idle row with a recent unsettled turn is unknown, not cut', () => {
  const out = stopOf({ id: 'abcd1234', tail: pendingTool, agent: undefined, mtimeMs: RECENT, now: NOW })
  expect(out?.kind).toBe('unknown')
  expect(out?.gaveUp).toBe(false)
})

test('stopOf: the same idle row becomes cut after the 60 s quiet window', () => {
  const out = stopOf({ id: 'abcd1234', tail: pendingTool, agent: undefined, mtimeMs: OLD, now: NOW })
  expect(out?.kind).toBe('cut')
})

test('stopOf: busy settled row with only local shells left is finished', () => {
  const out = stopOf({
    id: 'abcd1234',
    tail: endTurn('pronto'),
    agent: { id: 'abcd1234', status: 'busy', state: 'working', pid: 1 },
    job: idleJob,
    mtimeMs: RECENT,
    now: NOW,
  })
  expect(out?.kind).toBe('finished')
})

test('stopOf: stops entry adds resumeAt and reason only when its kind matches', () => {
  const tail = JSON.stringify({
    type: 'assistant',
    message: { content: [{ type: 'text', text: 'x' }], stop_reason: 'end_turn' },
    isApiErrorMessage: true,
    error: 'rate_limit',
  })
  const same = stopOf({
    id: 'abcd1234',
    tail,
    stop: entry('limit', { resume_at: 99, gave_up: false, reason: 'espera' }),
    mtimeMs: RECENT,
    now: NOW,
  })
  expect(same?.kind).toBe('limit')
  expect(same?.resumeAt).toBe(99)
  expect(same?.reason).toBe('espera')
  const other = stopOf({ id: 'abcd1234', tail, stop: entry('error', { resume_at: 99 }), mtimeMs: RECENT, now: NOW })
  expect(other?.kind).toBe('limit')
  expect(other?.resumeAt).toBeUndefined()
})

test('unknown children of an old or delivered group do not reappear or get delivered again', () => {
  const kid = (id: string, group: string, stop?: StopRow['stop']): StopRow =>
    ({
      id,
      group,
      name: id,
      isRunning: false,
      isWaiting: false,
      failed: false,
      blocked: true,
      awaitsAnswer: false,
      marked: false,
      batch: 1,
      index: 1,
      after: [],
      chain: 1,
      stop,
    }) as unknown as StopRow
  const settled = kid('a', 'g1', { kind: 'finished', gaveUp: false })
  const unknown = kid('b', 'g1', { kind: 'unknown', gaveUp: false })
  // A group with an unknown child is never ready, so it is not delivered yet.
  expect(readyGroups([settled, unknown], [])).toEqual([])
  // A group already delivered stays out even when every child is settled.
  const done = kid('c', 'g2', { kind: 'finished', gaveUp: false })
  expect(readyGroups([done], ['g2'])).toEqual([])
  // Once no child is unknown and the group is not delivered, it is ready once.
  expect(readyGroups([settled], [])).toEqual(['g1'])
})
