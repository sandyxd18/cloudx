import test from 'node:test'
import assert from 'node:assert/strict'
import { STATUS, addressOf, algorithms, createAll, isPending, keep, monitors, protocols } from '../loadBalancers.js'

const values = options => options.map(o => o.value)

test('an NLB is offered only what OVN does', () => {
  assert.deepEqual(values(protocols('NLB')), ['TCP', 'UDP'])
  assert.deepEqual(values(algorithms('NLB')), ['ROUND_ROBIN', 'SOURCE_IP'])
  assert.deepEqual(values(monitors('NLB', 'TCP')), ['TCP'])
  assert.deepEqual(values(monitors('NLB', 'UDP')), ['UDP'])
})

test('an ALB is checked with TCP unless one chooses HTTP', () => {
  assert.deepEqual(values(monitors('ALB', 'HTTP')), ['TCP', 'HTTP', 'HTTPS'])
  assert.deepEqual(algorithms('ALB')[1], { value: 'LEAST_CONNECTIONS', label: 'Least Connections' })
})

test('a choice stays when it is still possible', () => {
  assert.equal(keep(protocols('ALB'), { value: 'TCP' }).value, 'TCP')
  assert.equal(keep(protocols('ALB'), { value: 'UDP' }).value, 'HTTP')
  assert.equal(keep(protocols('NLB'), undefined).value, 'TCP')
})

test('what is still going on', () => {
  for (const s of ['PENDING_CREATE', 'PENDING_UPDATE', 'PENDING_DELETE']) {
    assert.equal(isPending({ provisioning_status: s }), true)
    assert.equal(STATUS[s], 'in-progress')
  }
  for (const lb of [null, { provisioning_status: 'ACTIVE' }, { provisioning_status: 'ERROR' }]) assert.equal(isPending(lb), false)
})

test('the address of a server', () => {
  assert.equal(addressOf({ ip_address: '10.0.0.1' }), '10.0.0.1')
  assert.equal(addressOf({ addresses: { n: [{ addr: '10.0.0.2' }] } }), '10.0.0.2')
  assert.equal(addressOf({ addresses: {} }), null)
})

const fake = (refuses = {}) => {
  const calls = []
  const answer = (name, value) => async (...args) => {
    calls.push([name, ...args])
    if (refuses[name]) throw new Error(refuses[name])
    return value
  }
  return {
    calls, createLoadBalancer: answer('lb', { id: 'lb1' }), createListener: answer('listener', { id: 'ls1' }), createPool: answer('pool', { id: 'p1' }),
    createHealthMonitor: answer('monitor', {}), deleteLoadBalancer: answer('delete', null),
  }
}

test('createAll makes every part', async () => {
  const api = fake()
  assert.deepEqual(await createAll(api, { lb: 1, listener: 2, pool: 3, monitor: 4 }), { id: 'lb1' })
  assert.deepEqual(api.calls, [['lb', 1], ['listener', 'lb1', 2], ['pool', 'ls1', 3], ['monitor', 'p1', 4]])
})

test('createAll leaves nothing when a part is refused, and says why', async () => {
  const api = fake({ monitor: 'no', delete: 'other' })
  await assert.rejects(createAll(api, { monitor: {} }), /^Error: no$/)
  assert.deepEqual(api.calls.at(-1), ['delete', 'lb1'])
})
