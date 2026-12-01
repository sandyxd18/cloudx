import test from 'node:test'
import assert from 'node:assert/strict'
import { planDrain, moveOutcome } from '../drain.js'

const server = (over) => ({ id: 's1', name: 'vm-a', host: 'comp01', status: 'ACTIVE', root_volume_id: 'v-root', ...over })

test('servers on other nodes are left out', () => {
  assert.deepEqual(planDrain('comp01', [server({ host: 'comp02' })], []), [])
})

test('an ACTIVE server with Ceph volumes is live-migrated', () => {
  const volumes = [{ id: 'v-root', host: 'comp01', backend: 'ceph' }, { id: 'v2', attached_to_server_id: 's1', backend: 'ceph' }]
  const [entry] = planDrain('comp01', [server()], volumes)
  assert.equal(entry.action, 'live-migrate')
  assert.equal(entry.server, 'vm-a')
})

test('a SHUTOFF server is cold-migrated', () => {
  assert.equal(planDrain('comp01', [server({ status: 'SHUTOFF' })], [])[0].action, 'cold-migrate')
})

test('a server in another state is skipped, naming the state', () => {
  const [entry] = planDrain('comp01', [server({ status: 'PAUSED' })], [])
  assert.equal(entry.action, 'skip')
  assert.match(entry.reason, /PAUSED/)
})

test('an ACTIVE server with a local volume on the node is skipped, naming the volume', () => {
  const volumes = [{ id: 'v-root', name: 'vm-a-root', host: 'comp01', backend: 'lvm' }]
  const [entry] = planDrain('comp01', [server()], volumes)
  assert.equal(entry.action, 'skip')
  assert.match(entry.reason, /vm-a-root/)
})

test('an attached local volume on the node also holds the server back', () => {
  const volumes = [{ id: 'v9', name: 'data', attached_to_server_id: 's1', host: 'comp01', backend: 'lvm' }]
  assert.equal(planDrain('comp01', [server({ root_volume_id: null })], volumes)[0].action, 'skip')
})

test('a local volume on another node does not hold the server back', () => {
  const volumes = [{ id: 'v-root', host: 'comp02', backend: 'lvm' }]
  assert.equal(planDrain('comp01', [server()], volumes)[0].action, 'live-migrate')
})

test('a stopped server with a local volume is still cold-migrated, as the CLI does', () => {
  const volumes = [{ id: 'v-root', host: 'comp01', backend: 'lvm' }]
  assert.equal(planDrain('comp01', [server({ status: 'SHUTOFF' })], volumes)[0].action, 'cold-migrate')
})

test('moveOutcome: moved when the server is back in its status on another host', () => {
  assert.deepEqual(moveOutcome('comp01', 'live-migrate', { status: 'ACTIVE', host: 'comp02' }), { done: true, result: 'migrated', reason: 'moved to comp02' })
  assert.equal(moveOutcome('comp01', 'cold-migrate', { status: 'SHUTOFF', host: 'comp02' }).result, 'migrated')
})

test('moveOutcome: back on the same host means the move was rolled back', () => {
  const out = moveOutcome('comp01', 'live-migrate', { status: 'ACTIVE', host: 'comp01' })
  assert.equal(out.result, 'failed')
  assert.match(out.reason, /rolled back/)
})

test('moveOutcome: ERROR fails, MIGRATING keeps waiting', () => {
  assert.equal(moveOutcome('comp01', 'live-migrate', { status: 'ERROR', host: 'comp01' }).result, 'failed')
  assert.equal(moveOutcome('comp01', 'live-migrate', { status: 'MIGRATING', host: 'comp01' }).done, false)
})
