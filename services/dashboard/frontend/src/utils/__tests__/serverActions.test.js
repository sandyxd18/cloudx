import test from 'node:test'
import assert from 'node:assert/strict'
import { canRun } from '../serverActions.js'

test('a suspended server can be unsuspended, not resumed', () => {
  assert.equal(canRun('unsuspend', 'SUSPENDED'), true)
  assert.equal(canRun('resume', 'SUSPENDED'), false)
})

test('unsuspend is offered only for a suspended server', () => {
  for (const status of ['ACTIVE', 'PAUSED', 'SHUTOFF', 'SHELVED_OFFLOADED', undefined]) {
    assert.equal(canRun('unsuspend', status), false, status)
  }
})

test('a paused server is resumed', () => {
  assert.equal(canRun('resume', 'PAUSED'), true)
})

test('the actions keep the states they had', () => {
  assert.equal(canRun('suspend', 'ACTIVE'), true)
  assert.equal(canRun('start', 'SHUTOFF'), true)
  assert.equal(canRun('start', 'ERROR'), true)   // one that stopped too often is started by hand
  assert.equal(canRun('shelve', 'SHUTOFF'), true)
  assert.equal(canRun('unshelve', 'SHELVED_OFFLOADED'), true)
  assert.equal(canRun('confirmResize', 'VERIFY_RESIZE'), true)
  assert.equal(canRun('liveMigrate', 'SHUTOFF'), false)
})

test('an action with no status rule is always offered', () => {
  assert.equal(canRun('lock', 'ERROR'), true)
})

test('a crash dump is offered only while the guest runs', () => {
  for (const status of ['ACTIVE', 'PAUSED', 'RESCUE']) assert.equal(canRun('trigger-crash-dump', status), true, status)
  for (const status of ['SHUTOFF', 'SUSPENDED', 'BUILD', 'ERROR', 'MIGRATING']) {
    assert.equal(canRun('trigger-crash-dump', status), false, status)
  }
})
