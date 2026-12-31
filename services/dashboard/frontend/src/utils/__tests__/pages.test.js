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
  const rows = (first) => Array.from({ length: Math.max(0, Math.min(Number(q.get('limit') || 100), total - first)) }, (_, i) => ({ id: first + i }))
  const body = url.includes('/key-manager/') ? rows(Number(q.get('offset') || 0)) : { items: rows(from) }
  return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => body, text: async () => JSON.stringify(body) }
}
const { api } = await import('../../api.js')

const lists = { servers: api.getServers, users: api.getUsers, projects: api.getProjects, secrets: api.getSecrets, 'secret containers': api.getSecretContainers }
for (const [what, get] of Object.entries(lists)) {
  for (const [n, requests] of [[0, 1], [3, 1], [200, 2], [450, 3]]) {
    test(`${n} ${what} are read with ${requests} requests`, async () => {
      total = n
      asked.length = 0
      const { items } = await get()
      assert.deepEqual(items.map(s => s.id), Array.from({ length: n }, (_, i) => i))
      assert.equal(asked.length, requests)
    })
  }
}
