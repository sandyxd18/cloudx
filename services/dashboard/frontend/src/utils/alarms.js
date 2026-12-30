// The form of an alarm, what is sent for it, and how alarms are described in words
import { duration } from './messages.js'
import { stepText } from './scalingGroups.js'

export const STATES = { ok: ['success', 'OK'], alarm: ['error', 'In alarm'], insufficient_data: ['pending', 'Not enough data'] }
export const RESOURCES = { server: ['server', 'servers'], volume: ['volume', 'volumes'], load_balancer: ['load balancer', 'load balancers'], database: ['database', 'databases'] }
export const STATISTICS = { avg: 'Average', min: 'Minimum', max: 'Maximum', sum: 'Sum', count: 'Number of samples' }
export const MAX_ACTIONS = 5

export const newAction = () => ({ on: 'alarm', type: 'webhook', url: '', topic: '', group_id: '', change: 'add', amount: '1', unit: 'servers', repeat: true })

export function alarmForm(a) {
  return {
    name: a?.name || '', combined: !!a?.combine, metric_type: a?.metric_type || 'cpu_percent', target: a?.target || 'each',
    resource_id: a?.resource_id || '', group_id: a?.group_id || '', statistic: a?.statistic || 'avg', comparison: a?.comparison || '>',
    threshold: String(a?.threshold ?? 80), period: String(a?.period || 300), evaluation_periods: String(a?.evaluation_periods || 1),
    combine: a?.combine || 'and', alarms: a?.alarms || [], actions: (a?.actions || []).map(x => ({ ...newAction(), ...x, amount: String(x.amount ?? 1) })),
  }
}

function actionBody(a) {
  const what = { webhook: { url: a.url.trim() }, topic: { topic: a.topic }, scaling_group: { group_id: a.group_id, change: a.change, amount: Number(a.amount), unit: a.unit, repeat: a.repeat } }[a.type]
  return { ...(a.id ? { id: a.id } : {}), on: a.on, type: a.type, ...what }
}

const amountReady = (a) => /^[1-9]\d{0,3}$/.test(a.amount) && Number(a.amount) <= (a.unit === 'percent' && a.change === 'remove' ? 100 : 1000)
const actionReady = (a) => !!{ webhook: a.url.trim(), topic: a.topic, scaling_group: a.group_id && amountReady(a) }[a.type]
const number = (text) => (text.trim() === '' ? NaN : Number(text))

function ruleBody(f) {
  if (f.combined) return { combine: f.combine, alarms: f.alarms }
  return {
    metric_type: f.metric_type, target: f.target, ...(f.target === 'resource' ? { resource_id: f.resource_id } : {}), ...(f.target === 'group' ? { group_id: f.group_id } : {}),
    statistic: f.statistic, comparison: f.comparison, threshold: number(f.threshold), period: number(f.period), evaluation_periods: number(f.evaluation_periods),
  }
}

/** What to send. Of an alarm that exists only what changed, because another rule starts it anew. */
export function alarmBody(form, before) {
  const body = (f) => ({ name: f.name.trim(), ...ruleBody(f), actions: f.actions.map(actionBody) })
  const now = body(form)
  if (!before) return now
  const old = body(alarmForm(before))
  const changed = Object.fromEntries(Object.entries(now).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify(old[k])))
  return 'resource_id' in changed || 'group_id' in changed ? { ...changed, target: now.target } : changed
}

/** Why the form cannot be sent, by field; empty when it can. */
export function alarmErrors(f) {
  const e = {}
  if (!f.name.trim()) e.name = 'Give it a name'
  if (f.combined) {
    if (f.alarms.length < 2) e.alarms = 'Choose at least two'
    else if (f.alarms.length > 10) e.alarms = 'At most ten'
  } else {
    if (f.target === 'resource' && !f.resource_id) e.resource_id = 'Choose one'
    if (f.target === 'group' && !f.group_id) e.group_id = 'Choose one'
    if (!Number.isFinite(number(f.threshold))) e.threshold = 'A number'
    const p = number(f.period), n = number(f.evaluation_periods)
    if (!Number.isInteger(p) || p < 60 || p > 86400) e.period = 'From 60 to 86400 seconds'
    if (!Number.isInteger(n) || n < 1) e.evaluation_periods = 'At least 1'
    else if (!e.period && p * n > 86400) e.evaluation_periods = 'All periods together can be a day at most'
  }
  if (!f.actions.every(actionReady)) e.actions = 'Every action needs its target, and a change of a group a whole number'
  return e
}

/** `name(id)` gives the name of a resource, a group or an alarm. `types` are the metrics by name. */
export function ruleText(a, types = {}, name = (id) => id) {
  if (a.combine) return `${a.combine === 'and' ? 'All' : 'One'} of: ${a.alarms.map(name).join(', ')}`
  const meter = types[a.metric_type], [, many] = RESOURCES[meter?.resource_type] || RESOURCES.server
  const what = { each: `any of the ${many}`, project: `all ${many} together`, resource: name(a.resource_id), group: `scaling group ${name(a.group_id)}` }[a.target]
  const unit = a.statistic === 'count' || !meter || meter.unit === 'count' ? '' : ` ${meter.unit}`
  const times = a.evaluation_periods > 1 ? `, ${a.evaluation_periods} times in a row` : ''
  return `${STATISTICS[a.statistic]} of ${a.metric_type} ${a.comparison} ${a.threshold}${unit} over ${duration(a.period)}${times}: ${what}`
}

export function actionText(a, name = (id) => id) {
  if (a.type === 'webhook') return `Call ${a.url}`
  if (a.type === 'topic') return `Publish to the topic ${a.topic}`
  return `${stepText(a)} ${a.change === 'add' ? 'to' : 'from'} ${name(a.group_id)}${a.repeat ? ', every period while it lasts' : ''}`
}

/** The secrets of webhooks in the answer of a create or a change. */
export const newSecrets = (a) => (a.actions || []).filter(x => x.secret).map(x => ({ url: x.url, secret: x.secret }))
