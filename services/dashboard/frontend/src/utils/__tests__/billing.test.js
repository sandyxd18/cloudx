import test from 'node:test'
import assert from 'node:assert/strict'
import { budgetBody, budgetErrors, budgetForm, costSeries, months, money, priceBody, priceErrors, priceForm, priceSteps, versus, topThreshold } from '../billing.js'

const day = (date, by_type) => ({ date, total: '0', by_type })

test('the costs of a day are stacked by what they are for, in one order', () => {
  const series = costSeries([day('2026-12-01', { volume: '5', vcpu: '10', ram: '2.5' }), day('2026-12-02', { volume: '6', licence: '1' })])
  assert.deepEqual(series.map(s => s.title), ['Servers', 'Block storage', 'Other'])
  assert.deepEqual(series[0].data.map(p => p.y), [12.5, 0])
  assert.deepEqual(series[2].data.map(p => [p.x, p.y]), [['2026-12-01', 0], ['2026-12-02', 1]])
})

test('a colour belongs to a group, whatever else is shown', () => {
  const [volumes] = costSeries([day('2026-12-01', { volume: '5' })])
  assert.deepEqual(volumes.color, costSeries([day('2026-12-01', { vcpu: '1', volume: '5' })])[1].color)
  assert.notEqual(costSeries([day('2026-12-01', { ram: '5' })], true)[0].color, costSeries([day('2026-12-01', { ram: '5' })])[0].color)
  assert.deepEqual(costSeries([]), [])
})

test('compared with last month', () => {
  assert.equal(versus('110', '100'), '10% more')
  assert.equal(versus('50', '100'), '50% less')
  assert.equal(versus('100.2', '100'), 'about the same')
  assert.equal(versus('5', '0'), null)
  assert.equal(versus('5', null), null)
})

test('the months to choose from', () => {
  const m = months(new Date('2026-02-10T12:00:00Z'), 3)
  assert.deepEqual(m.map(x => x.value), ['2026-02', '2026-01', '2025-12'])
})

test('money', () => {
  assert.equal(money('1234.5', 'USD').replace(/[.,\s]/g, ''), 'USD123450')
})

const N = { id: 'n1', type: 'webhook', url: 'https://a.example' }
const B = { id: 'b', name: 'ops', project_id: 'p', domain_id: null, amount: '500000.0000', basis: 'actual', thresholds: [50, 80, 100], notifications: [N, { id: 'n2', type: 'topic', topic: 'news', topic_id: 't' }] }

test('a new budget', () => {
  const f = { ...budgetForm(), name: ' ops ', amount: '500000', thresholds: '80, 50 100', notifications: [{ type: 'webhook', url: ' https://a.example ', topic: 'x' }, { type: 'topic', url: '', topic: 'news' }] }
  assert.deepEqual(budgetErrors(f), {})
  assert.deepEqual(budgetBody(f), { name: 'ops', amount: '500000', basis: 'actual', thresholds: [80, 50, 100],
    notifications: [{ type: 'webhook', url: 'https://a.example' }, { type: 'topic', topic: 'news' }] })
  assert.equal(budgetBody({ ...f, project_id: 'p2' }).project_id, 'p2')
  const whole = budgetBody({ ...f, project_id: 'domain:d1' })
  assert.deepEqual([whole.domain_id, whole.project_id], ['d1', undefined])
})

test('of a budget that is there only what changed is sent', () => {
  const f = budgetForm(B)
  assert.deepEqual(budgetBody(f, B), {})
  assert.deepEqual(budgetBody({ ...f, amount: '9' }, B), { amount: '9' })
  assert.deepEqual(budgetBody({ ...f, notifications: f.notifications.slice(0, 1) }, B), { notifications: [N] })
})

test('what is wrong with a budget', () => {
  const f = budgetForm(B)
  for (const [change, field] of [[{ name: ' ' }, 'name'], [{ amount: '' }, 'amount'], [{ amount: '0' }, 'amount'], [{ amount: 'x' }, 'amount'], [{ thresholds: '' }, 'thresholds'],
    [{ thresholds: '50, x' }, 'thresholds'], [{ thresholds: '0' }, 'thresholds'], [{ thresholds: '1001' }, 'thresholds'], [{ thresholds: '1 2 3 4 5 6 7 8 9 10 11' }, 'thresholds'],
    [{ notifications: [{ type: 'topic', url: 'https://x', topic: '' }] }, 'notifications']]) {
    assert.deepEqual(Object.keys(budgetErrors({ ...f, ...change })), [field])
  }
})

const P = { id: 3, resource_type: 'volume', unit: 'gb-hour', rate_per_unit: '20.0000', tiers: [{ up_to: '100', rate: '0' }], description: 'x', is_active: true, project_id: null, volume_type: null, currency: 'IDR' }

test('a new price', () => {
  const f = { ...priceForm(), resource_type: 'volume', rate_per_unit: '25', volume_type: ' ssd ', tiers: [{ up_to: '100', rate: '0' }], valid_from: '2027-01-01' }
  assert.deepEqual(priceErrors(f), {})
  assert.deepEqual(priceBody(f), { resource_type: 'volume', unit: 'gb-hour', rate_per_unit: '25', tiers: [{ up_to: '100', rate: '0' }], is_active: true, description: null,
    valid_from: '2027-01-01T00:00:00Z', volume_type: 'ssd' })
  assert.equal(priceBody({ ...priceForm(), resource_type: 'vcpu', rate_per_unit: '1', volume_type: 'ssd', project_id: 'p' }).volume_type, undefined)
})

test('of a price that is there only what changed is sent', () => {
  const f = priceForm(P)
  assert.deepEqual(priceBody(f, P), {})
  assert.deepEqual(priceBody({ ...f, valid_from: '2027-01-01' }, P), {})
  assert.deepEqual(priceBody({ ...f, rate_per_unit: '20' }, P), {})
  assert.deepEqual(priceBody({ ...f, rate_per_unit: '30', valid_from: '2027-01-01' }, P), { rate_per_unit: '30', valid_from: '2027-01-01T00:00:00Z' })
  assert.deepEqual(priceBody({ ...f, tiers: [] }, P), { tiers: null })
  assert.deepEqual(priceBody({ ...f, is_active: false }, P), { is_active: false })
})

test('what is wrong with a price', () => {
  const f = priceForm(P)
  for (const [change, field] of [[{ rate_per_unit: '' }, 'rate_per_unit'], [{ rate_per_unit: '-1' }, 'rate_per_unit'], [{ tiers: [{ up_to: '100', rate: '' }] }, 'tiers'],
    [{ tiers: [{ up_to: '100', rate: '1' }, { up_to: '100', rate: '2' }] }, 'tiers'], [{ tiers: [{ up_to: '0', rate: '1' }] }, 'tiers'], [{ valid_from: '2027-13-01' }, 'valid_from'], [{ valid_from: 'soon' }, 'valid_from']]) {
    assert.deepEqual(Object.keys(priceErrors({ ...f, ...change })), [field])
  }
})

test('the steps of a price', () => {
  assert.deepEqual(priceSteps(P).map(s => s.split(':')[0]), ['First 100', 'Then'])
  assert.equal(priceSteps({ ...P, tiers: null }).length, 1)
})

test('a budget shows the threshold that its costs passed, also before the next check, and keeps one that was warned of', () => {
  const b = { thresholds: [50, 80, 100], reached: [] }
  assert.equal(topThreshold({ ...b, percent: 49.9 }), undefined)
  assert.equal(topThreshold({ ...b, percent: 79.2 }), 50)
  assert.equal(topThreshold({ ...b, percent: 400, reached: [{ threshold: 50 }] }), 100)
  assert.equal(topThreshold({ ...b, percent: 10, reached: [{ threshold: 50 }, { threshold: 80 }] }), 80)
})
