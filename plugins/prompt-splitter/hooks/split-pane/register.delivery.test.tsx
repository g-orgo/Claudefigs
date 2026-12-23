import { expect, test } from 'claude-code/testing'

import {
  deliveryText,
  dropPartialLine,
  hasTurnRecord,
  jobStatePath,
  needsRead,
  isComplete,
  readyGroups,
  recordKey,
  rowRunning,
  type StopInput,
  type StopRow,
  STOP_HORIZON_MS,
  stateText,
  stopOf,
  tailOffset,
  unfinishedReason,
} from './register'

// Builds a child row; only the fields the delivery rules read are set.
function row(fields: Record<string, unknown>): StopRow {
  return {
    id: `id${String(fields.index ?? 0)}`,
    name: 'item',
    group: 'G',
    batch: 1,
    index: 0,
    after: [],
    isRunning: false,
    isWaiting: false,
    failed: false,
    awaitsAnswer: false,
    blocked: false,
    ...fields,
  } as unknown as StopRow
}

test('tailOffset starts the read at size minus limit, never below zero', () => {
  expect(tailOffset(1000, 256)).toBe(744)
  expect(tailOffset(100, 256)).toBe(0)
})

test('dropPartialLine drops the partial first line of a tail and keeps a whole read', () => {
  expect(dropPartialLine('cut\n{"type":"user"}', 5)).toBe('{"type":"user"}')
  expect(dropPartialLine('no newline here', 5)).toBe('')
  expect(dropPartialLine('whole\nfile', 0)).toBe('whole\nfile')
})

test('hasTurnRecord looks for a user or assistant record only', () => {
  expect(hasTurnRecord('{"type":"assistant","x":1}')).toBe(true)
  expect(hasTurnRecord('{"type": "user"}')).toBe(true)
  expect(hasTurnRecord('{"type":"system"}')).toBe(false)
})

test('needsRead reads again only when size or mtime changed', () => {
  expect(needsRead(undefined, 10, 5)).toBe(true)
  expect(needsRead({ size: 10, mtimeMs: 5 }, 10, 5)).toBe(false)
  expect(needsRead({ size: 10, mtimeMs: 5 }, 11, 5)).toBe(true)
  expect(needsRead({ size: 10, mtimeMs: 5 }, 10, 6)).toBe(true)
})

test('jobStatePath uses the record id', () => {
  expect(jobStatePath('/h', 'rec1')).toBe('/h/.claude/jobs/rec1/state.json')
})

test('a fully finished group keeps today text and the plain key', () => {
  const kids = [row({ index: 0, name: 'A' }), row({ index: 1, name: 'B' })]
  const text = deliveryText('G', [
    { name: 'A', reply: 'resposta a' },
    { name: 'B', reply: 'resposta b' },
  ])
  expect(text.startsWith('Resultados do split (grupo G):\n\n### A\nresposta a\n\n### B\nresposta b')).toBe(true)
  expect(text.includes('NAO TERMINADO')).toBe(false)
  expect(recordKey('G', kids)).toBe('G')
})

test('an unfinished item shows its reason where the reply starts and the header counts it', () => {
  const text = deliveryText('G', [
    { name: 'A', reply: 'final', reason: 'parou sem terminar: boom' },
    { name: 'B', reply: 'ok' },
  ])
  expect(text.startsWith('Resultados do split (grupo G), 1 de 2 nao terminaram:')).toBe(true)
  expect(text.includes('### A\nNAO TERMINADO: parou sem terminar: boom\nfinal')).toBe(true)
})

test('an unfinished item without reply has only the reason line', () => {
  const text = deliveryText('G', [{ name: 'A', reason: 'parada por voce, nao terminou' }])
  expect(text.includes('### A\nNAO TERMINADO: parada por voce, nao terminou\n')).toBe(true)
  expect(text.includes('(sem resposta final)')).toBe(false)
})

test('reasons follow the pane wording for user stops, displaced and gave up items', () => {
  const stopped = row({ index: 0, stop: { kind: 'user_stopped', gaveUp: false } })
  const displaced = row({ index: 1, stop: { kind: 'displaced', gaveUp: false } })
  const gaveUp = row({ index: 2, stop: { kind: 'error', gaveUp: true, reason: 'boom' } })
  expect(unfinishedReason(stopped, [stopped])).toBe('parada por voce, nao terminou')
  expect(unfinishedReason(displaced, [displaced])).toBe('nao terminou, a sessao foi trocada')
  expect(unfinishedReason(gaveUp, [gaveUp])).toBe('parou sem terminar: boom')
})

test('a finished item and a failed item are not unfinished', () => {
  const done = row({ index: 0 })
  const failed = row({ index: 1, failed: true })
  expect(unfinishedReason(done, [done])).toBeUndefined()
  expect(unfinishedReason(failed, [failed])).toBeUndefined()
})

test('recordKey adds the sorted unfinished indices only when some item is unfinished', () => {
  const a = row({ index: 0 })
  const b = row({ index: 1, stop: { kind: 'user_stopped', gaveUp: false } })
  const c = row({ index: 2, stop: { kind: 'displaced', gaveUp: false } })
  expect(recordKey('G', [a, b, c])).toBe('G!1,2')
  expect(recordKey('G', [a, row({ index: 1 })])).toBe('G')
})

test('a group recorded under its plain key is never ready again', () => {
  const kids = [row({ index: 0, stop: { kind: 'user_stopped', gaveUp: false } })]
  expect(readyGroups(kids, ['G'])).toEqual([])
  expect(readyGroups(kids, ['G!0'])).toEqual([])
})

test('an unfinished group is ready once under its key, then again after the item finishes', () => {
  const stopped = [row({ index: 0, stop: { kind: 'user_stopped', gaveUp: false } })]
  expect(readyGroups(stopped, [])).toEqual(['G'])
  expect(readyGroups(stopped, ['G!0'])).toEqual([])
  const finished = [row({ index: 0 })]
  expect(readyGroups(finished, ['G!0'])).toEqual(['G'])
  expect(readyGroups(finished, ['G!0', 'G'])).toEqual([])
})

// Stopped-by-us fixtures: the supervisor resumed a limited child at RESUME_ISO.
const RESUME_ISO = '2027-01-15T10:00:00Z'
const RESUME_S = Date.parse(RESUME_ISO) / 1000
const NOW_MS = Date.parse('2027-01-15T10:05:00Z')

function limitTail(stamp: string): string {
  return JSON.stringify({
    type: 'assistant',
    timestamp: stamp,
    isApiErrorMessage: true,
    error: 'rate_limit',
    message: { content: [{ type: 'text', text: 'limit' }] },
  })
}

function userTail(stamp: string): string {
  return JSON.stringify({
    type: 'user',
    timestamp: stamp,
    message: { content: '[Request interrupted by user]' },
  })
}

function stoppedInput(tail: string, stop?: StopInput['stop']): StopInput {
  return {
    id: 'id0',
    tail,
    agent: { state: 'stopped', status: 'idle', sessionId: 'id0-session' } as unknown as StopInput['agent'],
    stop,
    mtimeMs: NOW_MS,
    now: NOW_MS,
  }
}

const OUR_STOP = { kind: 'limit', since: RESUME_S - 60, resume_at: null, attempts: 1, last_resume: RESUME_S, gave_up: false, reason: '' }

test('a stop we caused before our resume keeps its kind and is not delivered yet', () => {
  const tail = limitTail('2027-01-15T09:00:00Z')
  const info = stopOf(stoppedInput(tail, OUR_STOP))
  expect(info?.kind).toBe('limit')
  const kid = row({ index: 0, stop: info })
  expect(readyGroups([kid], [])).toEqual([])
})

test('a user stop after a resume that wrote records is user_stopped', () => {
  const tail = userTail('2027-01-15T11:00:00Z')
  expect(stopOf(stoppedInput(tail, OUR_STOP))?.kind).toBe('user_stopped')
})

test('a stopped agent without a stops entry is user_stopped as before', () => {
  const tail = limitTail('2027-01-15T09:00:00Z')
  expect(stopOf(stoppedInput(tail))?.kind).toBe('user_stopped')
})

const OTHER_BUSY = { state: 'working', status: 'busy', sessionId: 'other-session' } as unknown as StopInput['agent']
const OWN_END = JSON.stringify({
  type: 'assistant',
  timestamp: '2027-01-15T09:00:00Z',
  message: { content: [{ type: 'text', text: 'done' }], stop_reason: 'end_turn' },
})
const OWN_OPEN = JSON.stringify({
  type: 'user',
  timestamp: '2027-01-15T09:00:00Z',
  message: { content: 'still working' },
})

test('a displaced busy job with its own end_turn is finished and complete', () => {
  const info = stopOf({ id: 'id0', tail: OWN_END, agent: OTHER_BUSY, mtimeMs: NOW_MS, now: NOW_MS })
  expect(info?.kind).toBe('finished')
  expect(isComplete(row({ index: 0, stop: info, isRunning: false }))).toBe(true)
})

test('a displaced busy job with an unfinished own turn is displaced, not complete, not running', () => {
  const info = stopOf({ id: 'id0', tail: OWN_OPEN, agent: OTHER_BUSY, mtimeMs: NOW_MS, now: NOW_MS })
  expect(info?.kind).toBe('displaced')
  expect(isComplete(row({ index: 0, stop: info, isRunning: false }))).toBe(false)
  expect(rowRunning('id0', OTHER_BUSY, 0, NOW_MS)).toBe(false)
})

test('a busy agent on its own session is still running', () => {
  const own = { state: 'working', status: 'busy', sessionId: 'id0-session' } as unknown as StopInput['agent']
  expect(stopOf({ id: 'id0', tail: OWN_OPEN, agent: own, mtimeMs: NOW_MS, now: NOW_MS })).toBeUndefined()
  expect(rowRunning('id0', own, 0, NOW_MS)).toBe(true)
})

test('a resumable stop older than the stale horizon is stale, a recent one is not', () => {
  const tail = limitTail('2027-01-15T09:00:00Z')
  const at = (ms: number): StopInput => ({ id: 'id0', tail, agent: { state: 'idle', status: 'idle', sessionId: 'id0-s' } as unknown as StopInput['agent'], stop: OUR_STOP, mtimeMs: 0, now: RESUME_S * 1000 + ms })
  expect(stopOf(at(STOP_HORIZON_MS - 60_000))?.stale).toBeUndefined()
  expect(stopOf(at(STOP_HORIZON_MS + 60_000))?.stale).toBe(true)
})

test('a stale resumable stop shows the not-finished label, a recent one keeps the resume label', () => {
  const kid = (stale: boolean | undefined) => row({ index: 0, stop: { kind: 'cut', gaveUp: false, stale } })
  expect(stateText(kid(true), [kid(true)])).toContain('interrompida, nao terminou')
  expect(stateText(kid(undefined), [kid(undefined)])).toContain('interrompida, retoma sozinho')
})
