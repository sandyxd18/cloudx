import test from 'node:test'
import assert from 'node:assert/strict'

// api.js reads localStorage and window on every request
globalThis.localStorage = { getItem: () => null, removeItem() {} }
globalThis.window = { location: { pathname: '/' }, dispatchEvent() {} }

const calls = []
let serve = () => ({ items: [] })
globalThis.fetch = async (url) => {
  calls.push(url)
  const body = serve(new URL(url, 'http://x').searchParams)
  return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => body, text: async () => JSON.stringify(body) }
}
const { api } = await import('../../api.js')

const names = ['a', 'b', 'c', 'd', 'e']
// the image API: `limit` images after `marker`, next_marker only while more follow
function paged(params) {
  const limit = Number(params.get('limit') || 50)
  const start = params.get('marker') ? names.indexOf(params.get('marker')) + 1 : 0
  const items = names.slice(start, start + limit).map(n => ({ id: n, name: n }))
  const more = start + limit < names.length
  return more ? { items, next_marker: items[items.length - 1].id } : { items }
}

test('getImages reads every page and returns them as one list', async () => {
  calls.length = 0
  serve = (params) => { const p = new URLSearchParams(params); p.set('limit', '2'); return paged(p) } // a server that caps the page at 2

  const r = await api.getImages()

  assert.deepEqual(r.items.map(i => i.id), names)
  assert.equal(calls.length, 3)
  assert.ok(calls[0].startsWith('/api/image/images?'))
  assert.ok(!calls[0].includes('marker='))
  assert.ok(calls[1].includes('marker=b') && calls[2].includes('marker=d'))
})

test('getImages makes one request when the API sends no next_marker', async () => {
  calls.length = 0
  serve = () => ({ items: [{ id: 'x', name: 'x' }] })

  const r = await api.getImages()

  assert.deepEqual(r.items.map(i => i.id), ['x'])
  assert.equal(calls.length, 1)
})

test('getImages stops after a bounded number of pages when the marker never ends', async () => {
  calls.length = 0
  serve = () => ({ items: [{ id: 'same', name: 'same' }], next_marker: 'same' })

  await api.getImages()

  assert.ok(calls.length <= 50, `${calls.length} requests`)
})
