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

test('a zone that is copied has servers and maybe a key, and no TTL of its own', async () => {
  const { zoneBody, zoneForm, zoneReady } = await import('../dns.js')
  const f = { ...zoneForm(), name: ' partner.org ', copy: true, masters: '192.0.2.1,\n192.0.2.2 ' }
  assert.deepEqual(zoneBody(f), { name: 'partner.org', scope: 'public', type: 'secondary', description: null, masters: ['192.0.2.1', '192.0.2.2'] })
  const k = { ...f, key: 'new', keyName: 'k1', secret: 'c2VjcmV0' }
  assert.deepEqual(zoneBody(k).tsig, { name: 'k1', algorithm: 'hmac-sha256', secret: 'c2VjcmV0' })
  assert.equal(zoneReady(f), true)
  assert.equal(zoneReady({ ...k, secret: '' }), false)
  assert.equal(zoneReady({ ...f, masters: ' ' }), false)
  const zone = { type: 'secondary', masters: ['192.0.2.1'], tsig: { name: 'k1' } }
  assert.equal('tsig' in zoneBody(zoneForm(zone), zone), false)   // stays
  assert.equal(zoneBody({ ...zoneForm(zone), key: 'none' }, zone).tsig, null)   // goes
  assert.deepEqual(zoneBody({ ...zoneForm(), name: 'a.org', masters: 'x', key: 'new' }), { name: 'a.org', scope: 'public', description: null, ttl: 300 })
})
