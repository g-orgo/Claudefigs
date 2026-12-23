import { expect, test } from 'claude-code/testing'

import {
  classifyStop,
  isSettledTurn,
  leftoverShellDone,
  parseJobState,
  parseStops,
  type StopContext,
} from './register'

const NOW = 1_000_000
const RECENT = NOW - 1_000
const OLD = NOW - 120_000

const line = (value: unknown): string => JSON.stringify(value)
const assistant = (content: unknown[], extra: Record<string, unknown> = {}): string =>
  line({ type: 'assistant', message: { content, stop_reason: 'end_turn' }, ...extra })
const user = (text: string): string => line({ type: 'user', message: { content: text } })
const apiError = (text: string, error?: string): string =>
  line({ type: 'assistant', isApiErrorMessage: true, error, message: { content: [{ type: 'text', text }] } })
const text = (value: string) => ({ type: 'text', text: value })
const toolUse = (name: string) => ({ type: 'tool_use', id: 'tu1', name, input: {} })

function ctx(overrides: Partial<StopContext> = {}): StopContext {
  return {
    busy: false,
    leftoverDone: false,
    alive: false,
    displaced: false,
    now: NOW,
    mtimeMs: RECENT,
    ...overrides,
  }
}

test('a child whose last turn is a settled assistant message is finished', () => {
  expect(classifyStop(assistant([text('pronto')]), ctx())).toBe('finished')
})

test('an unanswered AskUserQuestion or ExitPlanMode is asking, even with no live process', () => {
  expect(classifyStop(assistant([toolUse('AskUserQuestion')]), ctx())).toBe('asking')
  expect(classifyStop(assistant([toolUse('ExitPlanMode')]), ctx())).toBe('asking')
})

test('any pending tool_use while the process is alive is asking', () => {
  expect(classifyStop(assistant([toolUse('Bash')]), ctx({ alive: true, state: 'blocked' }))).toBe('asking')
  expect(classifyStop(assistant([toolUse('Bash')]), ctx({ alive: true, state: 'done' }))).toBe('unknown')
  expect(classifyStop(assistant([toolUse('Bash')]), ctx({ alive: true, state: 'done', mtimeMs: OLD }))).toBe('cut')
  expect(classifyStop(assistant([toolUse('Bash')]), ctx({ state: 'blocked', mtimeMs: OLD }))).toBe('cut')
  const noEndTurn = line({ type: 'assistant', message: { content: [text('ok')], stop_reason: 'tool_use' } })
  expect(classifyStop(noEndTurn, ctx())).toBe('unknown')
  expect(classifyStop(noEndTurn, ctx({ mtimeMs: OLD }))).toBe('cut')
  expect(classifyStop(assistant([text('ok')]), ctx({ busy: true, state: 'working', mtimeMs: OLD }))).toBe('unknown')
})

test('a pending tool_use with no live process is cut only after 60 s without writes', () => {
  expect(classifyStop(assistant([toolUse('Bash')]), ctx())).toBe('unknown')
  expect(classifyStop(assistant([toolUse('Bash')]), ctx({ mtimeMs: OLD }))).toBe('cut')
})

test('an API error with rate_limit is limit', () => {
  expect(classifyStop(apiError('limite', 'rate_limit'), ctx())).toBe('limit')
})

test('an API error whose text says autocompact is thrashing is thrashing', () => {
  expect(classifyStop(apiError('Autocompact is thrashing'), ctx())).toBe('thrashing')
})

test('any other API error is error', () => {
  expect(classifyStop(apiError('boom', 'server'), ctx())).toBe('error')
})

test('a user record as last conversational record is cut after 60 s, unknown before', () => {
  expect(classifyStop(user('um prompt'), ctx())).toBe('unknown')
  expect(classifyStop(user('um prompt'), ctx({ mtimeMs: OLD }))).toBe('cut')
})

test('a user record starting with the interrupt marker is user_stopped', () => {
  expect(classifyStop(user('[Request interrupted by user]'), ctx())).toBe('user_stopped')
})

test('agent state stopped is user_stopped when the turn is not settled', () => {
  expect(classifyStop(assistant([toolUse('Bash')]), ctx({ state: 'stopped' }))).toBe('user_stopped')
})

test('a displaced child is displaced unless its own transcript is finished', () => {
  expect(classifyStop(apiError('x', 'rate_limit'), ctx({ displaced: true }))).toBe('displaced')
  expect(classifyStop(assistant([text('ok')]), ctx({ displaced: true }))).toBe('finished')
})

test('sidechain, meta and malformed lines are not conversational', () => {
  const tail = [
    apiError('x', 'rate_limit'),
    line({ type: 'user', isSidechain: true, message: { content: 'side' } }),
    line({ type: 'user', isMeta: true, message: { content: 'meta' } }),
    line({ type: 'system', message: {} }),
    '{not json',
  ].join('\n')
  expect(classifyStop(tail, ctx())).toBe('limit')
})

test('an empty tail is unknown', () => {
  expect(classifyStop('', ctx())).toBe('unknown')
})

test('a busy child is unknown unless the leftover shell rule settles it', () => {
  expect(classifyStop(assistant([text('ok')]), ctx({ busy: true }))).toBe('unknown')
  expect(classifyStop(assistant([text('ok')]), ctx({ busy: true, leftoverDone: true }))).toBe('finished')
})

test('isSettledTurn needs an end_turn assistant message with no tool_use', () => {
  expect(isSettledTurn(assistant([text('ok')]))).toBe(true)
  expect(isSettledTurn(assistant([toolUse('Bash')]))).toBe(false)
  expect(isSettledTurn(user('oi'))).toBe(false)
  expect(isSettledTurn(apiError('x', 'rate_limit'))).toBe(false)
})

const job = (state: string, tempo: string, inFlight: Record<string, unknown>): string =>
  JSON.stringify({ state, tempo, inFlight: { queued: 0, kinds: ['local_bash'], tasks: 1, ...inFlight } })

test('leftover shell: (done, idle) and (blocked, blocked) with local_bash only are finished', () => {
  expect(leftoverShellDone(parseJobState(job('done', 'idle', {})), true)).toBe(true)
  expect(leftoverShellDone(parseJobState(job('blocked', 'blocked', {})), true)).toBe(true)
  expect(leftoverShellDone(parseJobState(job('done', 'idle', { kinds: [], tasks: 0 })), true)).toBe(true)
})

test('leftover shell: other kinds, queued work, working state, missing file or unsettled turn keep it running', () => {
  expect(leftoverShellDone(parseJobState(job('done', 'idle', { kinds: ['local_agent'] })), true)).toBe(false)
  expect(leftoverShellDone(parseJobState(job('done', 'idle', { kinds: ['monitor'] })), true)).toBe(false)
  expect(leftoverShellDone(parseJobState(job('done', 'idle', { queued: 2 })), true)).toBe(false)
  expect(leftoverShellDone(parseJobState(job('working', 'idle', {})), true)).toBe(false)
  expect(leftoverShellDone(parseJobState(job('done', 'busy', {})), true)).toBe(false)
  expect(leftoverShellDone(parseJobState(null), true)).toBe(false)
  expect(leftoverShellDone(parseJobState(job('done', 'idle', {})), false)).toBe(false)
})

test('parseJobState gives undefined for malformed, empty or incomplete text', () => {
  expect(parseJobState('{oops')).toBe(undefined)
  expect(parseJobState('')).toBe(undefined)
  expect(parseJobState(undefined)).toBe(undefined)
  expect(parseJobState('{"state":"done"}')).toBe(undefined)
})

test('parseStops reads valid entries and skips invalid ones', () => {
  const text = JSON.stringify({
    v: 1,
    children: {
      abc12345: { kind: 'limit', since: 5, resume_at: 9, attempts: 2, last_resume: null, gave_up: false, reason: 'r' },
      bad: { kind: 'cut' },
    },
  })
  const stops = parseStops(text)
  expect(Object.keys(stops)).toEqual(['abc12345'])
  expect(stops.abc12345.resume_at).toBe(9)
  expect(stops.abc12345.last_resume).toBe(null)
})

test('parseStops gives an empty map for missing, malformed or other-version text', () => {
  expect(parseStops(undefined)).toEqual({})
  expect(parseStops(null)).toEqual({})
  expect(parseStops('{oops')).toEqual({})
  expect(parseStops('{"v":2,"children":{}}')).toEqual({})
  expect(parseStops('{"v":1,"children":[]}')).toEqual({})
})
