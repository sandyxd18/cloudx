import test from 'node:test'
import assert from 'node:assert/strict'
import { launchCount } from '../launch.js'

test('one instance is the plain request', () => {
  assert.deepEqual(launchCount('1'), { count: 1, fields: {} })
  assert.deepEqual(launchCount(''), { count: 1, fields: {} })
})

test('several instances are one request for all or none', () => {
  assert.deepEqual(launchCount('3'), { count: 3, fields: { min_count: 3, max_count: 3 } })
})

test('a count the API refuses is an error in the form', () => {
  for (const text of ['0', '-1', '21', '2.5', 'x']) assert.match(launchCount(text).error, /between 1 and 20/, text)
})
