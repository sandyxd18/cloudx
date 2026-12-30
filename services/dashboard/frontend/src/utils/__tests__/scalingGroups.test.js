import test from 'node:test'
import assert from 'node:assert/strict'
import { initial, missing } from '../loadBalancers.js'
import { groupBody, numberProblem, numbersOf, refreshLine, ruleFields, templateFields, templateRow, scheduleFields, scheduleText, stepText, webhookFields } from '../scalingGroups.js'

const things = {
  images: [{ id: 'img', name: 'cirros' }], flavors: [{ id: 'f1', name: 'tiny', vcpus: 1, ram_mb: 512 }], networks: [{ id: 'n1', name: 'net' }, { id: 'n2', name: 'back' }],
  securityGroups: [{ id: 'sg1', name: 'web' }], keypairs: [{ name: 'laptop' }], volumeTypes: [{ name: 'ssd' }], zones: ['a', 'b'], pools: [{ id: 'p1', name: 'web', protocol_port: 80 }],
}
const template = { version: 3, image_id: 'img', flavor_id: 'f1', network_id: 'n1', extra_network_ids: ['n2'], security_group_ids: ['sg1'], key_name: 'laptop', user_data: '#cloud-config\n', volume_size: 10, volume_type: null }
const group = { name: 'web', description: null, min_instances: 0, max_instances: 5, target_cpu_percent: null, cooldown_seconds: 300, scale_in_cooldown_seconds: 600, drain_seconds: 30, zones: [], replace_broken: false, health_check: 'server', grace_seconds: 300 }

test('a new group: what is not filled in is left to the service', () => {
  const fields = [...ruleFields(things), ...templateFields(things)]
  const start = initial(fields)
  assert.deepEqual(missing(fields, start).sort(), ['Flavor', 'Image', 'Name', 'Network'])
  const body = groupBody(fields, { ...start, name: 'web', image_id: 'img', flavor_id: 'f1', network_id: 'n1', min_instances: '0' })
  assert.deepEqual(body, { name: 'web', image_id: 'img', flavor_id: 'f1', network_id: 'n1', min_instances: 0, max_instances: 5, target_cpu_percent: 70, cooldown_seconds: 300, scale_in_cooldown_seconds: 600, grace_seconds: 300 })
})

test('a new group without a CPU target says so', () => {
  const fields = ruleFields(things)
  const { target_cpu_percent } = groupBody(fields, { ...initial(fields), name: 'g', target_cpu_percent: '' })
  assert.equal(target_cpu_percent, null)
})

test('a new group in a pool', () => {
  const fields = ruleFields(things)
  const keys = v => fields.filter(f => !f.when || f.when(v)).map(f => f.key)
  assert.ok(!keys(initial(fields)).includes('load_balancer_port'))
  const body = groupBody(fields, { ...initial(fields), name: 'g', load_balancer_pool_id: 'p1', load_balancer_port: '8080', drain_seconds: '60', zones: ['a'] })
  assert.deepEqual([body.load_balancer_pool_id, body.load_balancer_port, body.drain_seconds, body.zones], ['p1', 8080, 60, ['a']])
})

test('an edit sends only what differs', () => {
  const fields = ruleFields({ ...things, group })
  assert.ok(!fields.some(f => ['load_balancer_pool_id', 'desired_instances'].includes(f.key)))
  const start = initial(fields, group)
  assert.deepEqual(groupBody(fields, start, group), {})
  assert.deepEqual(groupBody(fields, { ...start, min_instances: '2', target_cpu_percent: '60', zones: ['b'] }, group), { min_instances: 2, target_cpu_percent: 60, zones: ['b'] })
  const hot = { ...group, target_cpu_percent: 70 }
  assert.deepEqual(groupBody(fields, { ...initial(fields, hot), target_cpu_percent: '' }, hot), { target_cpu_percent: null })
})

test('a new template sends only what differs, and user data as it was typed', () => {
  const fields = templateFields(things)
  const row = templateRow(template)
  const start = initial(fields, row)
  assert.equal(start.user_data, '#cloud-config\n')
  assert.deepEqual(groupBody(fields, start, row), {})
  assert.deepEqual(groupBody(fields, { ...start, security_groups: [], key_name: '', user_data: '#cloud-config\nruncmd: [ls]\n', volume_size: '' }, row),
    { security_groups: [], key_name: null, user_data: '#cloud-config\nruncmd: [ls]\n', volume_size: null })
})

test('the choices keep what is chosen when it is not in the list', () => {
  const key = templateFields({ ...things, keypairs: [] }).find(f => f.key === 'key_name')
  assert.deepEqual(key.options.map(o => o.value), [''])
})

test('how many servers there are, and are wanted', () => {
  assert.equal(numbersOf({ server_count: 2, desired_instances: 5 }), '2 of 5')
  assert.equal(numbersOf({ server_count: 5, desired_instances: 5 }), '5')
})

test('another number of servers', () => {
  const g = { min_instances: 1, max_instances: 4, desired_instances: 2 }
  assert.equal(numberProblem(g, '3'), '')
  for (const bad of ['', '0', '5', '1.5', 'x', '-1']) assert.match(numberProblem(g, bad), /from 1 to 4/)
  assert.match(numberProblem(g, '2'), /already/)
})

test('broken servers: the service decides unless something was chosen, and the pool counts only for a group with one', () => {
  const fields = ruleFields(things)
  const start = { ...initial(fields), name: 'web' }
  assert.equal(start.replace_broken, true)
  assert.equal('replace_broken' in groupBody(fields, start), false)
  assert.equal(groupBody(fields, { ...start, replace_broken: false }).replace_broken, false)
  assert.equal('health_check' in groupBody(fields, { ...start, health_check: 'load-balancer' }), false)
  assert.equal(groupBody(fields, { ...start, health_check: 'load-balancer', load_balancer_pool_id: 'p1' }).health_check, 'load-balancer')
  const edit = ruleFields({ ...things, group })
  assert.deepEqual(groupBody(edit, { ...initial(edit, group), replace_broken: true, grace_seconds: '60' }, group), { replace_broken: true, grace_seconds: 60 })
})

test('a refresh in one line', () => {
  assert.equal(refreshLine({ refresh: null }), null)
  assert.equal(refreshLine({ outdated_count: 1, refresh: { status: 'running', at_once: 2 } }), '1 server still to be renewed, 2 at a time')
  assert.equal(refreshLine({ refresh: { status: 'done', message: null } }), 'All servers were renewed')
  assert.equal(refreshLine({ refresh: { status: 'done', message: 'There was nothing to renew' } }), 'There was nothing to renew')
  assert.equal(refreshLine({ refresh: { status: 'failed', message: 'The new server x does not work' } }), 'It stopped. The new server x does not work')
})

test('a schedule sends what it changes', () => {
  const fields = scheduleFields('Asia/Jakarta')
  const start = initial(fields)
  assert.equal(start.timezone, 'Asia/Jakarta')
  assert.deepEqual(groupBody(fields, { ...start, cron: ' 0 8 * * 1-5 ', min_instances: '4' }), { cron: '0 8 * * 1-5', timezone: 'Asia/Jakarta', min_instances: 4 })
  assert.equal(scheduleFields('Nowhere/Else').find(f => f.key === 'timezone').options[0].value, 'UTC')
})

test('what a schedule sets', () => {
  assert.equal(scheduleText({ min_instances: 4, max_instances: null, desired_instances: null }), 'Minimum 4')
  assert.equal(scheduleText({ min_instances: 0, max_instances: 2, desired_instances: 1 }), 'Minimum 0, maximum 2, 1 server')
})

test('what a webhook does', () => {
  const fields = webhookFields()
  assert.deepEqual(groupBody(fields, { ...initial(fields), amount: '50', unit: 'percent', change: 'remove' }), { change: 'remove', amount: 50, unit: 'percent' })
  assert.equal(stepText({ change: 'add', amount: 2, unit: 'servers' }), 'Add 2 servers')
  assert.equal(stepText({ change: 'remove', amount: 25, unit: 'percent' }), 'Remove 25% of the servers')
})
