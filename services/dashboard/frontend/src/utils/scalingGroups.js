// Scaling groups: the fields of the forms (see components/Fields.jsx), and what the pages say
import { imageOptions } from './images.js'
import { bodyOf } from './loadBalancers.js'

const byId = (rows, more = {}) => rows.map(r => ({ value: r.id, label: r.name, ...more }))
const orNone = (options, label = 'None') => [{ value: '', label }, ...options]

/** How many servers a group has, and when. `group`: one that is there already. */
export function ruleFields({ zones = [], pools = [], group } = {}) {
  return [
    { key: 'name', label: 'Name', required: true },
    { key: 'description', label: 'Description' },
    { key: 'min_instances', label: 'Minimum', kind: 'number', start: '1', required: true, hint: 'The group never has fewer servers.' },
    { key: 'max_instances', label: 'Maximum', kind: 'number', start: '5', required: true },
    ...(group ? [] : [{ key: 'desired_instances', label: 'Servers to begin with', kind: 'number', hint: 'Empty: the minimum.' }]),
    { key: 'target_cpu_percent', label: 'Target CPU (%)', kind: 'number', start: '70', hint: 'Empty: only alarms and users change the number of servers.' },
    { key: 'cooldown_seconds', label: 'Seconds between two scale-outs', kind: 'number', start: '300', required: true },
    { key: 'scale_in_cooldown_seconds', label: 'Seconds between two scale-ins', kind: 'number', start: '600', required: true },
    { key: 'zones', label: 'Availability zones', kind: 'many', options: zones.map(z => ({ value: z, label: z })), hint: 'The servers are spread over them. None: any node.' },
    ...(group ? [] : [
      { key: 'load_balancer_pool_id', label: 'Load balancer pool', kind: 'select', options: orNone(pools.map(p => ({ value: p.id, label: p.name, description: p.protocol }))) },
      { key: 'load_balancer_port', label: 'Port of the servers', kind: 'number', when: v => Boolean(v.load_balancer_pool_id), hint: 'Empty: the port of the pool.' },
    ]),
    { key: 'drain_seconds', label: 'Seconds to finish connections', kind: 'number', when: v => Boolean((group || v).load_balancer_pool_id), hint: 'Before a server leaves the pool. Empty: 30.' },
    { key: 'replace_broken', label: 'Replace broken servers', kind: 'bool', start: true, hint: 'The disk of a broken server goes with it, so keep data that matters elsewhere.' },
    { key: 'health_check', label: 'A server is broken when', kind: 'select', start: 'server', when: v => Boolean((group || v).load_balancer_pool_id), options: [
      { value: 'server', label: 'it is gone, in ERROR, or on a node that is down' },
      { value: 'load-balancer', label: 'it also fails the health check of the pool' }] },
    { key: 'grace_seconds', label: 'Seconds that a new server has to get ready', kind: 'number', start: '300', required: true },
  ]
}

/** What the servers of a group are made from. */
export function templateFields({ images = [], flavors = [], networks = [], securityGroups = [], keypairs = [], volumeTypes = [] } = {}) {
  const named = rows => rows.map(r => ({ value: r.name, label: r.name }))
  return [
    { key: 'image_id', label: 'Image', kind: 'select', required: true, options: orNone(imageOptions(images), 'Choose an image') },
    { key: 'flavor_id', label: 'Flavor', kind: 'select', required: true, options: orNone(flavors.map(f => ({ value: f.id || f.name, label: f.name, description: `${f.vcpus} vCPU · ${f.ram_mb} MB RAM` })), 'Choose a flavor') },
    { key: 'network_id', label: 'Network', kind: 'select', required: true, options: orNone(byId(networks), 'Choose a network') },
    { key: 'extra_network_ids', label: 'More networks', kind: 'many', options: byId(networks) },
    { key: 'security_groups', label: 'Security groups', kind: 'many', options: byId(securityGroups), hint: 'None: the default of the project.' },
    { key: 'key_name', label: 'Key pair', kind: 'select', options: orNone(named(keypairs)) },
    { key: 'volume_size', label: 'Root volume (GB)', kind: 'number', hint: 'Empty: that of the flavor.' },
    { key: 'volume_type', label: 'Volume type', kind: 'select', options: orNone(named(volumeTypes), 'Default') },
    { key: 'user_data', label: 'User data', kind: 'area', hint: 'For cloud-init, for example #cloud-config.' },
  ]
}

/** A template version as the row of its form. */
export const templateRow = t => ({ ...t, security_groups: t.security_group_ids })

/** The request for a new group, or with `row` for what differs from it. */
export function groupBody(fields, values, row) {
  const body = bodyOf(fields, values, row)
  if (!row && fields.some(f => f.key === 'target_cpu_percent') && !('target_cpu_percent' in body)) body.target_cpu_percent = null   // left out it is the default
  for (const f of fields) {
    if (f.kind === 'many' && body[f.key] === null) body[f.key] = []
    if (f.kind === 'area' && body[f.key]) body[f.key] = values[f.key]   // with its last line break
  }
  return body
}

const plain = ['UTC', ...(Intl.supportedValuesOf?.('timeZone') || [])]
const ZONES = [...new Set(plain)].map(z => ({ value: z, label: z }))

/** Other limits at certain times. `zone`: that of the user. */
export function scheduleFields(zone = Intl.DateTimeFormat().resolvedOptions().timeZone) {
  return [
    { key: 'cron', label: 'When', required: true, hint: 'Minute, hour, day of the month, month, day of the week. "0 8 * * 1-5" is 8:00 from Monday to Friday.' },
    { key: 'timezone', label: 'Time zone', kind: 'select', options: ZONES, start: ZONES.some(z => z.value === zone) ? zone : 'UTC', required: true },
    { key: 'min_instances', label: 'Minimum from then on', kind: 'number', hint: 'Empty: it stays as it is.' },
    { key: 'max_instances', label: 'Maximum from then on', kind: 'number', hint: 'Empty: it stays as it is.' },
    { key: 'desired_instances', label: 'Servers at that time', kind: 'number', hint: 'Empty: as many as before, within the limits.' },
  ]
}

export function scheduleText(s) {
  const parts = [s.min_instances !== null && `minimum ${s.min_instances}`, s.max_instances !== null && `maximum ${s.max_instances}`,
    s.desired_instances !== null && `${s.desired_instances} server${s.desired_instances === 1 ? '' : 's'}`].filter(Boolean).join(', ')
  return parts.charAt(0).toUpperCase() + parts.slice(1)
}

export const UNITS = [{ value: 'servers', label: 'servers' }, { value: 'percent', label: 'percent of the servers' }]

/** An address that changes a group. */
export function webhookFields() {
  return [
    { key: 'name', label: 'Name', hint: 'For you, and for the history of the group.' },
    { key: 'change', label: 'A call', kind: 'select', start: 'add', required: true, options: [{ value: 'add', label: 'adds' }, { value: 'remove', label: 'removes' }] },
    { key: 'amount', label: 'How many', kind: 'number', start: '1', required: true },
    { key: 'unit', label: 'Of what', kind: 'select', start: 'servers', required: true, options: UNITS },
  ]
}

/** A change of a group by an alarm or a webhook in words. */
export function stepText({ change, amount = 1, unit = 'servers' }) {
  return `${change === 'add' ? 'Add' : 'Remove'} ${unit === 'percent' ? `${amount}% of the servers` : `${amount} server${Number(amount) === 1 ? '' : 's'}`}`
}

export const numbersOf = g => (g.server_count === g.desired_instances ? String(g.server_count) : `${g.server_count} of ${g.desired_instances}`)

/** A refresh of a group in one line, or null when there was none. */
export function refreshLine(g) {
  const r = g.refresh
  if (!r) return null
  if (r.status === 'running') return `${g.outdated_count} server${g.outdated_count === 1 ? '' : 's'} still to be renewed, ${r.at_once} at a time`
  if (r.status === 'done' && r.message) return r.message
  return [{ done: 'All servers were renewed', failed: 'It stopped', cancelled: 'It was cancelled' }[r.status], r.message].filter(Boolean).join('. ')
}

/** What is wrong with another number of servers, or ''. */
export function numberProblem(g, text) {
  const n = Number(text)
  if (!/^\d+$/.test(text) || n < g.min_instances || n > g.max_instances) return `A whole number from ${g.min_instances} to ${g.max_instances}, the limits of the group.`
  return n === g.desired_instances ? 'That is what it is set to already.' : ''
}
