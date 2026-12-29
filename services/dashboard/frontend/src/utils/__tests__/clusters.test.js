import test from 'node:test'
import assert from 'node:assert/strict'
import { clusterBody, clusterProblem, upgradeChoices } from '../clusters.js'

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
