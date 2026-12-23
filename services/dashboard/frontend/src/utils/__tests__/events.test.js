import test from 'node:test'
import assert from 'node:assert/strict'
import { logQuery, typeNames, typeOptions, webhookBody, webhookForm } from '../events.js'

const sub = { name: 'n', endpoint_url: 'https://x/', event_types: ['volume.*'], is_active: true, all_projects: false }

test('the filters of the page as a query', () => {
  assert.deepEqual(logQuery({ types: ['volume.*', 'server.update'], resourceId: ' v1 ', source: 'user', since: '1h' }, Date.UTC(2026, 11, 23, 10)),
    { event_type: 'volume.*,server.update', resource_id: 'v1', source: 'user', since: '2026-12-23T09:00:00.000Z' })
  assert.deepEqual(logQuery({}), { event_type: '', resource_id: '', source: '', since: '' })
})

test('types are offered in groups and one by one', () => {
  const [groups, events] = typeOptions(['volume.create.end', 'volume.update', 'compute.instance.resize', 'compute.instance.crashed', 'network.create.end', 'image.upload.end']
    .map(event_type => ({ event_type, description: 'd' })))
  assert.deepEqual(groups.options.map(o => o.value), ['volume.*', 'compute.instance.*'])
  assert.equal(events.options.length, 6)
  assert.deepEqual(typeOptions([]), [])
})

test('names that somebody typed', () => {
  assert.deepEqual(typeNames(' app.deployed, app.failed\napp.deployed '), ['app.deployed', 'app.failed'])
})

test('a new webhook', () => {
  assert.deepEqual(webhookBody({ ...webhookForm(), name: ' n ', endpoint_url: ' https://x/ ' }), { name: 'n', endpoint_url: 'https://x/', event_types: ['*'], is_active: true })
  assert.deepEqual(webhookBody({ ...webhookForm(), name: 'n', endpoint_url: 'u', event_types: ['volume.*'], other: 'app.x', all_projects: true }),
    { name: 'n', endpoint_url: 'u', event_types: ['volume.*', 'app.x'], is_active: true, all_projects: true })
})

test('of a webhook that exists only the changes are sent', () => {
  assert.deepEqual(webhookBody(webhookForm(sub), sub), {})
  assert.deepEqual(webhookBody({ ...webhookForm(sub), is_active: false }, sub), { is_active: false })
  assert.deepEqual(webhookBody({ ...webhookForm(sub), event_types: [] }, sub), { event_types: ['*'] })
  assert.deepEqual(webhookBody(webhookForm({ ...sub, event_types: ['*'] }), { ...sub, event_types: ['*'] }), {})
})
