import test from 'node:test'
import assert from 'node:assert/strict'
import { bodyOf, bodyText, duration, originText, queueBody, queueForm } from '../messages.js'

test('a body is JSON when it parses, else text', () => {
  assert.deepEqual(bodyOf('{"a": 1}'), { a: 1 })
  assert.equal(bodyOf('17'), 17)
  assert.equal(bodyOf('hello {'), 'hello {')
})

test('a body is shown on one line and cut', () => {
  assert.equal(bodyText('two\nlines'), '"two\\nlines"')
  assert.equal(bodyText({ a: 1 }), '{"a":1}')
  assert.equal(bodyText('x'.repeat(200), 10), '"xxxxxxxxx…')
  assert.equal(bodyText(null), 'null')
})

test('durations', () => {
  assert.equal(duration(45), '45 s')
  assert.equal(duration(3600), '1 h')
  assert.equal(duration(5400), '1 h 30 min')
  assert.equal(duration(1209600), '14 d')
  assert.equal(duration(90000), '1 d 1 h')
  assert.equal(duration(0), '0 s')
  assert.equal(duration(null), '-')
})

test('where a message came from', () => {
  assert.equal(originText(null), '-')
  assert.equal(originText({ topic: 'news' }), 'topic news')
  assert.equal(originText({ topic: 'news', queue: 'jobs', deliveries: 3 }), 'queue jobs, claimed 3 times')
  assert.equal(originText({ topic: 'news', url: 'https://example.org/', error: 'HTTP 500' }), 'topic news, webhook https://example.org/: HTTP 500')
})

test('the form of a queue and back', () => {
  const queue = { description: 'd', default_ttl: 600, default_delay: 5, max_message_bytes: 100, dead_letter_queue: 'dead', max_claims: 3 }
  assert.deepEqual(queueBody(queueForm(queue)), queue)
  assert.deepEqual(queueBody(queueForm({})), { description: '', default_ttl: 3600, default_delay: 0, max_message_bytes: 65536, dead_letter_queue: null, max_claims: null })
})
