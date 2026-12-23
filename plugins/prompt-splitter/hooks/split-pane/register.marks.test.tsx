import { expect, test } from 'claude-code/testing'

import { applyMarks, isRunning, type LiveAgent, ownTranscriptFile, parseMarks } from './register'

test('parseMarks: missing file text gives no marks', () => {
  expect(parseMarks(null)).toEqual({})
  expect(parseMarks(undefined)).toEqual({})
})

test('parseMarks: corrupt file gives no marks', () => {
  expect(parseMarks('{oops')).toEqual({})
  expect(parseMarks('[1,2]')).toEqual({})
})

test('parseMarks: reads name and at per id', () => {
  const marks = parseMarks('{"abcd1234":{"name":"x","at":5}}')
  expect(marks.abcd1234?.name).toBe('x')
  expect(marks.abcd1234?.at).toBe(5)
})

test('applyMarks: mark over a busy entry keeps pid and cwd, becomes done and not running', () => {
  const busy: LiveAgent = { id: 'abcd1234', status: 'busy', state: 'working', cwd: '/w', pid: 42 }
  const out = applyMarks([busy], { abcd1234: { name: 'x', at: 1 } })
  expect(out.length).toBe(1)
  expect(out[0]?.pid).toBe(42)
  expect(out[0]?.cwd).toBe('/w')
  expect(out[0]?.status).toBe('idle')
  expect(out[0]?.state).toBe('done')
  expect(out[0]?.marked).toBe(true)
  expect(isRunning(out[0], 0, 1)).toBe(false)
})

test('applyMarks: mark for an id absent from agents is created as done and marked', () => {
  const out = applyMarks([], { zzzz0000: { name: 'y', at: 1 } })
  expect(out).toEqual([{ id: 'zzzz0000', status: 'idle', state: 'done', marked: true }])
})

test('ownTranscriptFile: sessionId matching the record id is used directly', () => {
  expect(ownTranscriptFile('abc', 'abc999', [])).toBe('abc999.jsonl')
})

test('ownTranscriptFile: job hosts another session, one listed match is taken', () => {
  expect(ownTranscriptFile('abc', 'zzz111', ['abc777.jsonl', 'zzz111.jsonl'])).toBe('abc777.jsonl')
})

test('ownTranscriptFile: no match gives undefined', () => {
  expect(ownTranscriptFile('abc', 'zzz111', ['qqq.jsonl'])).toBeUndefined()
  expect(ownTranscriptFile('abc', undefined, [])).toBeUndefined()
})

test('ownTranscriptFile: more than one match gives undefined', () => {
  expect(ownTranscriptFile('abc', 'zzz111', ['abc1.jsonl', 'abc2.jsonl'])).toBeUndefined()
})

test('ownTranscriptFile: displaced sessionId is never returned as own', () => {
  expect(ownTranscriptFile('abc', 'zzz111', [])).toBeUndefined()
})
