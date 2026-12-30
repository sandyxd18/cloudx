import test from 'node:test'
import assert from 'node:assert/strict'
import { endpointsOf, lossText, replicationOf, canManage, canPitr, daysProblem, healthOf, objectNameProblem, resizeBody, resizeProblem, settingProblem, settingsChange, settingsForm, timeField, timeProblem, usedPercent } from '../databases.js'

const vm = { agent: true, status: 'active', storage: 'block', size_gb: 5, flavor: 'small', health: 'up' }

test('the state of the database itself', () => {
  assert.deepEqual(healthOf(vm), ['success', 'Answers'])
  assert.equal(healthOf({ ...vm, health: 'down' })[0], 'error')
  assert.equal(healthOf({ health: null }), null)
  assert.equal(canManage(vm), true)
  assert.equal(canManage({ ...vm, agent: false }), false)
  assert.equal(canManage({ ...vm, status: 'updating' }), false)
  assert.equal(usedPercent({ size: 200, used: 50 }), 25)
  assert.equal(usedPercent(null), null)
})

test('names of users and databases', () => {
  assert.equal(objectNameProblem('toko_1'), '')
  for (const bad of ['', 'Toko', '1a', 'a-b', 'a'.repeat(33), "a';"]) assert.notEqual(objectNameProblem(bad), '')
})

test('another size sends only what differs', () => {
  assert.deepEqual(resizeBody(vm, { flavor: 'medium', size: '5' }), { flavor: 'medium' })
  assert.deepEqual(resizeBody(vm, { flavor: 'small', size: '8' }), { size_gb: 8 })
  assert.deepEqual(resizeBody({ ...vm, storage: 'local', size_gb: null }, { flavor: 'medium', size: '8' }), { flavor: 'medium' })
  assert.equal(resizeProblem(vm, { flavor: 'medium', size: '' }), '')
  assert.match(resizeProblem(vm, { flavor: 'small', size: '5' }), /Choose/)
  assert.match(resizeProblem(vm, { flavor: 'medium', size: '4' }), /only grow/)
})

test('settings: an empty field is the default', () => {
  const s = { settings: { work_mem: 8, max_connections: 50 }, available: [{ name: 'work_mem' }, { name: 'max_connections' }, { name: 'shared_buffers' }] }
  const form = settingsForm(s)
  assert.deepEqual(form, { work_mem: '8', max_connections: '50', shared_buffers: '' })
  assert.deepEqual(settingsChange(s, form), {})
  assert.deepEqual(settingsChange(s, { ...form, work_mem: '', shared_buffers: '256' }), { work_mem: null, shared_buffers: 256 })
  const field = { min: -1, max: 100, unit: 'ms' }
  assert.equal(settingProblem(field, ''), '')
  assert.equal(settingProblem(field, '-1'), '')
  assert.match(settingProblem(field, '101'), /-1 to 100 ms/)
  assert.notEqual(settingProblem(field, '5MB'), '')
})

test('a point in time: who can have it, and which times', () => {
  assert.equal(canPitr({ ...vm, backend: 'vm' }), true)
  for (const no of [{ agent: false }, { storage: 'local' }, { backend: 'container' }]) assert.equal(canPitr({ ...vm, backend: 'vm', ...no }), false)
  assert.equal(daysProblem('7'), '')
  for (const bad of ['', '0', '36', '1.5']) assert.notEqual(daysProblem(bad), '')

  const ranges = [{ from: '2026-12-01T00:00:00Z', until: '2026-12-02T00:00:00Z' }, { from: '2026-12-03T00:00:00Z', until: '2026-12-04T00:00:30Z' }]
  assert.equal(timeProblem(ranges, timeField('2026-12-04T00:00:30Z')), '')   // the field keeps the seconds
  assert.match(timeProblem(ranges, timeField('2026-12-04T00:00:31Z')), /cannot be restored/)
  assert.match(timeProblem(ranges, timeField('2026-12-02T12:00:00Z')), /cannot be restored/)
  assert.match(timeProblem(ranges, ''), /Choose/)
})

test('replicas: how they are, where to connect, and what a promotion costs', () => {
  assert.deepEqual(replicationOf({ replication: 'ok', lag: 0 }), ['success', 'Follows, up to date'])
  assert.deepEqual(replicationOf({ replication: 'ok', lag: 4.2 }), ['success', 'Follows, 4.2 s behind'])
  assert.equal(replicationOf({ replication: 'rebuild' })[0], 'error')
  assert.equal(replicationOf({ replication: null }), null)
  assert.deepEqual(endpointsOf({ host: '10.0.0.5', port: 5432, read_port: null }), [['Endpoint', '10.0.0.5:5432']])
  assert.deepEqual(endpointsOf({ host: '10.0.0.9', port: 5432, read_port: 5433 })[1], ['Endpoint for reading', '10.0.0.9:5433'])
  assert.deepEqual(endpointsOf({ host: null }), [])
  assert.equal(lossText(0), '')
  assert.match(lossText(12), /up to 12 seconds/)
  assert.match(lossText(null), /unknown time/)
})
