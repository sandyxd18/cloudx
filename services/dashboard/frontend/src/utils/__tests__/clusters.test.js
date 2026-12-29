import test from 'node:test'
import assert from 'node:assert/strict'
import { clusterBody, clusterProblem, scaleProblem, scaleSteps, servicePorts, upgradeChoices } from '../clusters.js'

const form = { name: ' web ', template: { value: 'tpl-1' }, network: { value: 'n1' }, worker_count: '0' }

test('a new cluster names its network, and can have no workers', () => {
  assert.equal(clusterProblem(form), '')
  assert.deepEqual(clusterBody(form), { name: 'web', template_id: 'tpl-1', network_id: 'n1', worker_count: 0, master_count: 1 })
})

test('three masters, and an address for everybody', () => {
  const body = clusterBody({ ...form, master_count: { value: '3' }, floating_network: { value: 'ext' } })
  assert.equal(body.master_count, 3)
  assert.equal(body.floating_network, 'ext')
  assert.ok(!('floating_network' in clusterBody({ ...form, floating_network: { value: '' } })))
})

test('a new cluster whose workers follow the pods', () => {
  const auto = { ...form, worker_count: '1', auto: true, min_workers: '0', max_workers: '4' }
  assert.equal(clusterProblem(auto), '')
  assert.deepEqual([clusterBody(auto).min_workers, clusterBody(auto).max_workers], [0, 4])
  assert.ok(!('max_workers' in clusterBody({ ...auto, auto: false })))
  assert.match(clusterProblem({ ...auto, min_workers: '2' }), /between/)
  assert.match(clusterProblem({ ...auto, max_workers: '' }), /1 to 100/)
  assert.match(clusterProblem({ ...auto, min_workers: '5' }), /minimum/)
})

test('what the scale dialog asks of the service', () => {
  const by = { worker_count: 2 }, auto = { ...by, min_workers: 1, max_workers: 4 }
  assert.deepEqual(scaleSteps(by, { auto: false, worker_count: '3' }), [['scale', { worker_count: 3 }]])
  assert.deepEqual(scaleSteps(by, { auto: true, min_workers: '1', max_workers: '5' }), [['set', { min_workers: 1, max_workers: 5 }]])
  assert.deepEqual(scaleSteps(auto, { auto: false, worker_count: '2' }), [['unset']])
  assert.deepEqual(scaleSteps(auto, { auto: false, worker_count: '5' }), [['unset'], ['scale', { worker_count: 5 }]])
  assert.equal(scaleProblem(by, { auto: false, worker_count: '3' }), '')
  assert.match(scaleProblem(by, { auto: false, worker_count: '101' }), /0 to 100/)
  assert.match(scaleProblem(by, { auto: true, min_workers: '3', max_workers: '5' }), /2 workers/)
})

test('the ports of a service', () => {
  assert.equal(servicePorts({ ports: [{ protocol: 'TCP', port: 80, node_port: 30080 }, { protocol: 'UDP', port: 53, node_port: 30053 }] }), 'TCP/80, UDP/53')
})

test('a cluster is upgraded to the same or the next minor version', () => {
  const tpl = (id, k8s_version) => ({ id, k8s_version })
  const all = [tpl('now', 'v1.36.8+k3s1'), tpl('patch', 'v1.36.10+k3s1'), tpl('rebuilt', 'v1.36.8+k3s1'), tpl('next', 'v1.37.4+k3s1'),
    tpl('far', 'v1.38.0+k3s1'), tpl('old', 'v1.36.7+k3s2'), tpl('older', 'v1.35.12+k3s1'), tpl('unknown', null), tpl('two', 'v2.0.0+k3s1')]
  const ids = (cluster, list = all) => upgradeChoices(cluster, list).map(t => t.id)
  assert.deepEqual(ids({ template_id: 'now' }), ['patch', 'rebuilt', 'next'])
  assert.deepEqual(ids({ template_id: 'now', next_template_id: 'next' }), ['now', 'patch', 'rebuilt', 'next'])
  assert.deepEqual(ids({ template_id: 'gone' }, [tpl('a', 'v1.37.4+k3s1'), tpl('b', null)]), ['a'])
})

test('a form that the service would refuse is not sent', () => {
  for (const [change, words] of [
    [{ network: null }, 'required'], [{ template: null }, 'required'], [{ name: ' ' }, 'required'],
    [{ name: 'My Cluster' }, 'lower case'], [{ name: 'a-' }, 'lower case'], [{ name: 'a'.repeat(41) }, 'at most 40'],
    [{ worker_count: '101' }, '0 to 100'], [{ worker_count: '-1' }, '0 to 100'], [{ worker_count: '' }, '0 to 100'],
  ]) assert.match(clusterProblem({ ...form, ...change }), new RegExp(words), JSON.stringify(change))
})
