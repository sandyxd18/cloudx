import test from 'node:test'
import assert from 'node:assert/strict'
import { PART_SIZE, aclBody, aclRows, parseLimit, partRanges, sendObject, sizeText } from '../objects.js'

test('sizes are shown with the unit that fits', () => {
  assert.deepEqual([0, 5, 1536, 3 * 1024 ** 2, 2.5 * 1024 ** 3, 4 * 1024 ** 4].map(sizeText), ['0 B', '5 B', '1.5 KiB', '3 MiB', '2.5 GiB', '4 TiB'])
  assert.equal(sizeText(null), '-')
})

test('a limit is a number with a unit, or empty for none', () => {
  assert.equal(parseLimit(''), null)
  assert.equal(parseLimit(' 10 G '), 10 * 1024 ** 3)
  assert.equal(parseLimit('10GiB'), 10 * 1024 ** 3)
  assert.equal(parseLimit('0'), 0)
  assert.throws(() => parseLimit('ten'), /number/)
  assert.throws(() => parseLimit('-1'), /number/)
})

test('the parts cover the file, and there are never more than 1000', () => {
  assert.deepEqual(partRanges(10, 4), [[0, 4], [4, 8], [8, 10]])
  const big = partRanges(200 * 1024 ** 3)
  assert.ok(big.length <= 1000)
  assert.equal(big.at(-1)[1], 200 * 1024 ** 3)
})

test('one row per project or user, and back', () => {
  const acl = { read: { projects: ['p1', 'p2'], users: ['u1'] }, write: { projects: ['p2'], users: [] } }
  const rows = aclRows(acl)
  assert.deepEqual(rows, [
    { kind: 'project', id: 'p1', read: true, write: false },
    { kind: 'project', id: 'p2', read: true, write: true },
    { kind: 'user', id: 'u1', read: true, write: false },
  ])
  assert.deepEqual(aclBody(rows), acl)
})

const file = (size) => ({ size, name: 'f.bin', type: 'image/png', slice: (a, b) => ({ from: a, to: b }) })

function fakeApi(failures = {}) {
  const calls = []
  return {
    calls,
    uploadObject: async (...a) => { calls.push(['put', ...a.slice(0, 2)]) },
    startUpload: async (b, body) => { calls.push(['start', b, body]); return { id: 'up' } },
    uploadPart: async (b, up, n, blob) => {
      calls.push(['part', n, blob.from, blob.to])
      if (failures[n]?.length) throw Object.assign(new Error('failed'), { status: failures[n].shift() })
      return { etag: `e${n}` }
    },
    completeUpload: async (b, up, body) => { calls.push(['complete', body]) },
    abortUpload: async (b, up) => { calls.push(['abort', up]) },
  }
}

test('a small file is sent at once', async () => {
  const api = fakeApi()
  await sendObject(api, 'b', 'k', file(PART_SIZE))
  assert.deepEqual(api.calls, [['put', 'b', 'k']])
})

test('a large file goes in parts, with its type, and the progress is told', async () => {
  const api = fakeApi()
  const seen = []
  await sendObject(api, 'b', 'k', file(PART_SIZE * 2 + 1), { onProgress: p => seen.push(p) })
  assert.deepEqual(api.calls[0], ['start', 'b', { key: 'k', content_type: 'image/png' }])
  assert.deepEqual(api.calls.filter(c => c[0] === 'part').map(c => c[1]), [1, 2, 3])
  assert.deepEqual(api.calls.at(-1), ['complete', { parts: [{ number: 1, etag: 'e1' }, { number: 2, etag: 'e2' }, { number: 3, etag: 'e3' }] }])
  assert.equal(seen.at(-1), 100)
})

test('a part is tried again when the server fails, and not when it refuses', async () => {
  const api = fakeApi({ 1: [502, 502] })
  await sendObject(api, 'b', 'k', file(PART_SIZE + 1), { wait: async () => {} })
  assert.equal(api.calls.filter(c => c[0] === 'part').length, 4)

  const refused = fakeApi({ 1: [413] })
  await assert.rejects(sendObject(refused, 'b', 'k', file(PART_SIZE + 1), { wait: async () => {} }))
  assert.deepEqual(refused.calls.map(c => c[0]), ['start', 'part', 'abort'])
})

test('a cancelled upload leaves no parts', async () => {
  const api = fakeApi()
  const stop = new AbortController()
  const sending = sendObject(api, 'b', 'k', file(PART_SIZE * 3), { signal: stop.signal, onProgress: () => stop.abort() })
  await assert.rejects(sending, /cancelled/)
  assert.deepEqual(api.calls.map(c => c[0]), ['start', 'part', 'abort'])
})
