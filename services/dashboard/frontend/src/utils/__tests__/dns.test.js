import test from 'node:test'
import assert from 'node:assert/strict'
import { fullName, importText, recordBody, recordForm, withText } from '../dns.js'

test('a record goes to the form and back', () => {
  const r = { name: 'www', type: 'MX', records: ['10 a.', '20 b.'], ttl: 600, description: 'mail' }
  assert.deepEqual(recordBody(recordForm(r)), { records: r.records, ttl: 600, description: 'mail' })
  assert.deepEqual(recordBody({ ...recordForm(), values: ' 1.1.1.1 \n\n' }), { records: ['1.1.1.1'], ttl: null, description: null })
})

test('names, search and the result of an import', () => {
  assert.equal(fullName({ name: '@', zone_name: 'x.org' }), 'x.org')
  assert.equal(fullName({ name: 'a.b', zone_name: 'x.org' }), 'a.b.x.org')
  const zones = [{ name: 'shop.org', description: null }, { name: 'x.net', description: 'Shop' }, { name: 'y.net' }]
  assert.equal(withText(zones, ' SHOP', ['name', 'description']).length, 2)
  assert.equal(withText(zones, '', ['name']).length, 3)
  assert.equal(importText({ created: 2, updated: 0, deleted: 1, unchanged: 3 }), '2 added, 1 deleted, 3 the same')
  assert.equal(importText({ created: 0 }), 'The file has no records')
})
