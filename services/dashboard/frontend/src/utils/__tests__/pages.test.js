import test from 'node:test'
import assert from 'node:assert/strict'

globalThis.localStorage = { getItem: () => null, removeItem() {} }
globalThis.window = { location: { pathname: '/' }, dispatchEvent() {} }
const asked = []
let total = 0
globalThis.fetch = async (url) => {
  asked.push(url)
  const q = new URL(url, 'http://x').searchParams
  const from = q.get('marker') ? Number(q.get('marker')) + 1 : 0
  const items = Array.from({ length: Math.max(0, Math.min(Number(q.get('limit')), total - from)) }, (_, i) => ({ id: from + i }))
  return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({ items }), text: async () => JSON.stringify({ items }) }
}
const { api } = await import('../../api.js')

for (const [n, requests] of [[0, 1], [3, 1], [200, 2], [450, 3]]) {
  test(`${n} servers are read with ${requests} requests`, async () => {
    total = n
    asked.length = 0
    const { items } = await api.getServers()
    assert.deepEqual(items.map(s => s.id), Array.from({ length: n }, (_, i) => i))
    assert.equal(asked.length, requests)
  })
}
