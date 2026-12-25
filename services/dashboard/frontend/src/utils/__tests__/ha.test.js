import test from 'node:test'
import assert from 'node:assert/strict'
import { METHODS, hostStatus, segmentBody, segmentForm } from '../ha.js'

const host = { host: 'n1', state: 'up', maintenance: false, held: false }

test('what a host looks like to the monitor', () => {
  assert.deepEqual(hostStatus(host), { type: 'success', text: 'Up' })
  assert.deepEqual(hostStatus({ ...host, faults: 'libvirtd does not run' }), { type: 'warning', text: 'No new servers: libvirtd does not run' })
  assert.deepEqual(hostStatus({ ...host, state: 'suspect' }), { type: 'pending', text: 'Silent' })
  assert.deepEqual(hostStatus({ ...host, state: 'suspect', held: true }), { type: 'warning', text: 'Silent, held: too much of its segment is silent' })
  assert.deepEqual(hostStatus({ ...host, state: 'recovering' }), { type: 'in-progress', text: 'Its servers are moved' })
  assert.deepEqual(hostStatus({ ...host, state: 'fenced' }), { type: 'error', text: 'Down, cut off from its disks' })
  assert.deepEqual(hostStatus({ ...host, state: 'down' }), { type: 'error', text: 'Down' })
  assert.deepEqual(hostStatus({ ...host, maintenance: true }), { type: 'stopped', text: 'In maintenance' })
  assert.deepEqual(hostStatus({ ...host, state: 'fenced', maintenance: true }), { type: 'error', text: 'Down, cut off from its disks' })
})

test('the form of a segment, and what of it is sent', () => {
  assert.deepEqual(segmentForm(), { name: '', description: '', recovery_method: 'auto', max_down_percent: '50', protect_all: false })
  assert.deepEqual(segmentBody({ name: ' rack1 ', description: ' ', recovery_method: 'auto', max_down_percent: '40', protect_all: true }),
    { name: 'rack1', description: null, recovery_method: 'auto', max_down_percent: 40, protect_all: true })
  const s = { id: '1', name: 'rack1', description: null, recovery_method: 'rh_priority', max_down_percent: 30, protect_all: true, hosts: ['n1'] }
  assert.deepEqual(segmentForm(s), { name: 'rack1', description: '', recovery_method: 'rh_priority', max_down_percent: '30', protect_all: true })
  assert.equal(METHODS.length, 4)
})
