import test from 'node:test'
import assert from 'node:assert/strict'
import { leaseChanges, leaseOptions, leasePlaces, leaseState, toLocalField } from '../leases.js'

const lease = (o = {}) => ({ id: 'L1', name: 'weekend', flavor: 'small', status: 'active', amount: 3, held: 3, used: 1, ...o })

test('only leases that run and are for the flavor can be chosen', () => {
  const all = [lease(), lease({ id: 'L2', status: 'pending' }), lease({ id: 'L3', flavor: 'big' }), lease({ id: 'L4', status: 'partial', held: 1 }), lease({ id: 'L5', status: 'expired' })]
  assert.deepEqual(leaseOptions(all, 'small').map(o => [o.value, o.description]), [['L1', '2 of 3 places free'], ['L4', '0 of 3 places free']])
  assert.deepEqual(leaseOptions(all, undefined), [])
})

test('places of a lease', () => {
  assert.equal(leasePlaces(lease()), '1 of 3 used')
  assert.equal(leasePlaces(lease({ status: 'partial', held: 2 })), '1 of 2 used, 1 missing')
  assert.equal(leasePlaces(lease({ status: 'pending' })), '—')
})

test('a partial lease is a warning', () => {
  assert.equal(leaseState('partial'), 'warning')
  assert.equal(leaseState('pending'), 'pending')
})

test('only what differs is sent', () => {
  const l = lease({ end_at: '2030-01-01T08:00:42.123456', on_end: 'keep' })
  const form = { name: 'weekend', amount: '3', end: toLocalField(l.end_at), onEnd: 'keep' }
  assert.deepEqual(leaseChanges(l, form), {})
  assert.deepEqual(leaseChanges(l, { ...form, name: 'x', amount: '4', onEnd: 'delete' }), { name: 'x', amount: 4, on_end: 'delete' })
  assert.equal(leaseChanges(l, { ...form, end: toLocalField('2030-01-01T09:30:00') }).end_at, '2030-01-01T09:30:00.000Z')
})
