import test from 'node:test'
import assert from 'node:assert/strict'
import { actionText, alarmBody, alarmErrors, alarmForm, newAction, newSecrets, ruleText } from '../alarms.js'
import { fmtValue } from '../metrics.js'

const have = {
  name: 'hot', combine: null, alarms: null, metric_type: 'cpu_percent', target: 'resource', resource_id: 's1', group_id: null, statistic: 'avg', comparison: '>', threshold: 0,
  period: 300, evaluation_periods: 2,
  actions: [{ id: 'x', on: 'alarm', type: 'webhook', url: 'https://h/' }, { id: 'y', on: 'ok', type: 'topic', topic: 'news', topic_id: 't1' },
    { id: 'z', on: 'alarm', type: 'scaling_group', group_id: 'g', change: 'add', repeat: false }],
}

test('a scaling group changes by more than one server', () => {
  const action = { ...newAction(), type: 'scaling_group', group_id: 'g' }
  const sent = a => alarmBody({ ...alarmForm(), name: 'x', actions: [a] }).actions[0]
  assert.deepEqual(sent(action), { on: 'alarm', type: 'scaling_group', group_id: 'g', change: 'add', amount: 1, unit: 'servers', repeat: true })
  assert.deepEqual(sent({ ...action, change: 'remove', amount: '50', unit: 'percent' }), { on: 'alarm', type: 'scaling_group', group_id: 'g', change: 'remove', amount: 50, unit: 'percent', repeat: true })
  assert.equal(alarmForm({ actions: [{ ...action, amount: 3 }] }).actions[0].amount, '3')
  const errors = (more) => alarmErrors({ ...alarmForm(), name: 'x', actions: [{ ...action, ...more }] }).actions
  assert.equal(errors({}), undefined)
  for (const wrong of [{ amount: '' }, { amount: '0' }, { amount: '1.5' }, { amount: '101', unit: 'percent', change: 'remove' }]) assert.ok(errors(wrong), JSON.stringify(wrong))
  assert.equal(actionText({ ...action, amount: 1, unit: 'servers', repeat: false }), 'Add 1 server to g')
  assert.equal(actionText({ ...action, change: 'remove', amount: 50, unit: 'percent', repeat: false }), 'Remove 50% of the servers from g')
})

test('a new alarm', () => {
  assert.deepEqual(alarmBody({ ...alarmForm(), name: ' hot ' }), { name: 'hot', metric_type: 'cpu_percent', target: 'each', statistic: 'avg', comparison: '>',
    threshold: 80, period: 300, evaluation_periods: 1, actions: [] })
  assert.deepEqual(alarmBody({ ...alarmForm(), name: 'both', combined: true, combine: 'or', alarms: ['a', 'b'], actions: [{ ...newAction(), type: 'topic', topic: 'news' }] }),
    { name: 'both', combine: 'or', alarms: ['a', 'b'], actions: [{ on: 'alarm', type: 'topic', topic: 'news' }] })
})

test('of an alarm that exists only what changed is sent', () => {
  const form = alarmForm(have)
  assert.deepEqual(alarmBody(form, have), {})
  assert.deepEqual(alarmBody({ ...form, threshold: '5' }, have), { threshold: 5 })
  assert.deepEqual(alarmBody({ ...form, resource_id: 's2' }, have), { resource_id: 's2', target: 'resource' })
  assert.deepEqual(alarmBody({ ...form, target: 'each' }, have), { target: 'each' })
  assert.deepEqual(alarmBody({ ...form, actions: form.actions.slice(0, 1) }, have), { actions: [{ id: 'x', on: 'alarm', type: 'webhook', url: 'https://h/' }] })
})

test('what is missing', () => {
  const ok = { ...alarmForm(), name: 'a' }
  assert.deepEqual(alarmErrors(ok), {})
  const bad = (change) => Object.keys(alarmErrors({ ...ok, ...change }))
  assert.deepEqual(bad({ name: ' ' }), ['name'])
  assert.deepEqual(bad({ target: 'resource' }), ['resource_id'])
  assert.deepEqual(bad({ target: 'group' }), ['group_id'])
  assert.deepEqual(bad({ threshold: '' }), ['threshold'])
  assert.deepEqual(bad({ period: '30' }), ['period'])
  assert.deepEqual(bad({ period: '3600', evaluation_periods: '25' }), ['evaluation_periods'])
  assert.deepEqual(bad({ combined: true, alarms: ['a'], threshold: '' }), ['alarms'])
  assert.deepEqual(bad({ actions: [newAction()] }), ['actions'])
})

test('in words', () => {
  const types = { cpu_percent: { resource_type: 'server', unit: '%' }, lb_requests: { resource_type: 'load_balancer', unit: 'req/s' } }
  assert.equal(ruleText(have, types, () => 'web'), 'Average of cpu_percent > 0 % over 5 min, 2 times in a row: web')
  assert.equal(ruleText({ ...have, target: 'each', metric_type: 'lb_requests', evaluation_periods: 1, period: 60 }, types), 'Average of lb_requests > 0 req/s over 1 min: any of the load balancers')
  assert.equal(ruleText({ ...have, metric_type: 'n', evaluation_periods: 1 }, { n: { resource_type: 'load_balancer', unit: 'count' } }), 'Average of n > 0 over 5 min: s1')
  assert.equal(ruleText({ combine: 'or', alarms: ['a', 'b'] }, types, id => id.toUpperCase()), 'One of: A, B')
  assert.deepEqual(have.actions.map(a => actionText(a, () => 'web-asg')), ['Call https://h/', 'Publish to the topic news', 'Add 1 server to web-asg'])
  assert.deepEqual(newSecrets({ actions: [{ url: 'u', secret: 's' }, { url: 'v' }] }), [{ url: 'u', secret: 's' }])
})

test('values with their unit', () => {
  assert.deepEqual([[12.345, '%'], [0, 'B/s'], [1536, 'B/s'], [5 * 1024 ** 2, 'B/s'], [3, 'count'], [2.5, 'iops'], [undefined, '%']].map(a => fmtValue(...a)),
    ['12.35%', '0 B/s', '1.5 KiB/s', '5 MiB/s', '3', '2.5 iops', '-'])
})
