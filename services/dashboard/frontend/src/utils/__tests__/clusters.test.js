import test from 'node:test'
import assert from 'node:assert/strict'
import { clusterBody, clusterProblem } from '../clusters.js'

const form = { name: ' web ', template: { value: 'tpl-1' }, network: { value: 'n1' }, worker_count: '0' }

test('a new cluster names its network, and can have no workers', () => {
  assert.equal(clusterProblem(form), '')
  assert.deepEqual(clusterBody(form), { name: 'web', template_id: 'tpl-1', network_id: 'n1', worker_count: 0 })
})

test('a form that the service would refuse is not sent', () => {
  for (const [change, words] of [
    [{ network: null }, 'required'], [{ template: null }, 'required'], [{ name: ' ' }, 'required'],
    [{ name: 'My Cluster' }, 'lower case'], [{ name: 'a-' }, 'lower case'], [{ name: 'a'.repeat(41) }, 'at most 40'],
    [{ worker_count: '101' }, '0 to 100'], [{ worker_count: '-1' }, '0 to 100'], [{ worker_count: '' }, '0 to 100'],
  ]) assert.match(clusterProblem({ ...form, ...change }), new RegExp(words), JSON.stringify(change))
})
