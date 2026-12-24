// Costs, budgets and prices: what is shown and what is sent

export const money = (n, cur = 'IDR') =>
  `${cur} ${Number(n || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
export const amount = (n, digits = 4) => Number(n || 0).toLocaleString(undefined, { maximumFractionDigits: digits })
export const day = (d) => (d ? String(d).slice(0, 10) : '-')

// ── costs ───────────────────────────────────────────────────────────────────

// The colours are those of the design system, some a step darker or lighter so that they stay apart for everybody (light, dark)
const GROUPS = [
  ['Servers', ['vcpu', 'ram'], ['#688ae8', '#486de8']],
  ['Block storage', ['volume', 'snapshot', 'backup'], ['#c33d69', '#c33d69']],
  ['Addresses and load balancers', ['floating_ip', 'load_balancer', 'load_balancer_alb', 'load_balancer_nlb'], ['#2ea597', '#2ea597']],
  ['Images, objects and shares', ['image', 'object_storage', 'share'], ['#8456ce', '#a071ea']],
  ['Containers', ['container_vcpu', 'container_ram'], ['#e07941', '#c55305']],
]
const OTHER = ['Other', [], ['#7d8998', '#7d8998']]

/** The days of the costs as series of a stacked chart; groups that cost nothing are left out. */
export function costSeries(days, dark = false) {
  return [...GROUPS, OTHER].map(group => {
    const [title, , colors] = group
    const mine = (type) => (GROUPS.find(g => g[1].includes(type)) || OTHER) === group
    return { title, type: 'bar', color: colors[dark ? 1 : 0],
      data: days.map(d => ({ x: d.date, y: Object.entries(d.by_type).reduce((sum, [type, cost]) => sum + (mine(type) ? Number(cost) : 0), 0) })) }
  }).filter(s => s.data.some(p => p.y))
}

/** "10% more", or null when there is nothing to compare with. */
export function versus(now, before) {
  if (!Number(before)) return null
  const percent = Math.round((Number(now) / Number(before) - 1) * 100)
  return percent === 0 ? 'about the same' : `${Math.abs(percent).toLocaleString()}% ${percent > 0 ? 'more' : 'less'}`
}

/** This month and those before, [{value: "2026-12", label}]. */
export function months(now = new Date(), count = 12) {
  return Array.from({ length: count }, (_, i) => {
    const d = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - i, 1))
    return { value: d.toISOString().slice(0, 7), label: d.toLocaleString(undefined, { month: 'long', year: 'numeric', timeZone: 'UTC' }) }
  })
}

// ── budgets ─────────────────────────────────────────────────────────────────

export const MAX_NOTIFICATIONS = 5
export const BASES = { actual: 'Costs until now', forecast: 'Forecast of the month' }
export const newNotification = () => ({ type: 'webhook', url: '', topic: '' })

const same = (a, b) => JSON.stringify(a) === JSON.stringify(b)
const changes = (now, old) => Object.fromEntries(Object.entries(now).filter(([k, v]) => !same(v, old[k])))
const plain = (n) => (n === null || n === undefined ? '' : String(Number(n)))   // "20.0000" -> "20"
const number = (text) => (String(text).trim() === '' ? NaN : Number(text))
const percents = (text) => text.split(/[\s,;%]+/).filter(Boolean).map(Number)

// What a budget is for: a project, "domain:<id>", or nothing for the project in use
const owner = (id) => (!id ? {} : id.startsWith('domain:') ? { domain_id: id.slice(7) } : { project_id: id })

export function budgetForm(b) {
  return {
    name: b?.name || '', amount: plain(b?.amount), basis: b?.basis || 'actual', thresholds: (b?.thresholds || [50, 80, 100]).join(', '), project_id: '',
    notifications: (b?.notifications || []).map(n => ({ ...newNotification(), ...n })),
  }
}

export function budgetBody(form, before) {
  const body = (f) => ({
    name: f.name.trim(), amount: String(f.amount).trim(), basis: f.basis, thresholds: percents(f.thresholds),
    notifications: f.notifications.map(n => ({ ...(n.id ? { id: n.id } : {}), type: n.type, ...(n.type === 'webhook' ? { url: n.url.trim() } : { topic: n.topic }) })),
  })
  return before ? changes(body(form), body(budgetForm(before))) : { ...body(form), ...owner(form.project_id) }
}

export function budgetErrors(f) {
  const e = {}, limits = percents(f.thresholds)
  if (!f.name.trim()) e.name = 'Give it a name'
  if (!(number(f.amount) > 0)) e.amount = 'A number above 0'
  if (!limits.length || limits.length > 10 || !limits.every(p => Number.isInteger(p) && p >= 1 && p <= 1000)) e.thresholds = 'Up to ten whole numbers from 1 to 1000, like 50, 80, 100'
  if (!f.notifications.every(n => (n.type === 'webhook' ? n.url.trim() : n.topic))) e.notifications = 'Every notification needs its target'
  return e
}

/** The highest threshold that the costs passed this month: warned of, or passed since the last check. */
export const topThreshold = (b) => [...b.reached.map(r => r.threshold), ...b.thresholds.filter(t => t <= b.percent)].sort((x, y) => y - x)[0]
export const newSecrets = (b) => (b.notifications || []).filter(n => n.secret).map(n => ({ url: n.url, secret: n.secret }))
export const notificationText = (n) => (n.type === 'webhook' ? `Call ${n.url}` : `Publish to the topic ${n.topic}`)

// ── prices ──────────────────────────────────────────────────────────────────

export const UNITS = {
  vcpu: 'vcpu-hour', ram: 'gb-hour', volume: 'gb-hour', floating_ip: 'hour', load_balancer: 'hour', load_balancer_alb: 'hour', load_balancer_nlb: 'hour', snapshot: 'gb-hour',
  backup: 'gb-hour', image: 'gb-hour', object_storage: 'gb-hour', share: 'gb-hour', container_vcpu: 'vcpu-hour', container_ram: 'gb-hour',
}

export const priceScope = (p) => [p.project_id && `Project ${p.project_id}`, p.volume_type && `Volume type ${p.volume_type}`].filter(Boolean).join(', ') || 'Everyone'

/** ["First 100: IDR 0.00 / gb-hour", "Then: IDR 25.00 / gb-hour"]; tiers count the average amount over the month */
export function priceSteps(p) {
  const each = (rate) => `${money(rate, p.currency)} / ${p.unit || 'hour'}`
  const tiers = p.tiers || []
  return [...tiers.map((t, i) => `${i ? 'Up to' : 'First'} ${amount(t.up_to)}: ${each(t.rate)}`), tiers.length ? `Then: ${each(p.rate_per_unit)}` : each(p.rate_per_unit)]
}

export function priceForm(p) {
  return {
    resource_type: p?.resource_type || 'vcpu', project_id: p?.project_id || '', volume_type: p?.volume_type || '', rate_per_unit: plain(p?.rate_per_unit),
    tiers: (p?.tiers || []).map(t => ({ up_to: plain(t.up_to), rate: plain(t.rate) })), is_active: p ? p.is_active : true, description: p?.description || '', valid_from: '',
  }
}

/** Of a price that is there only what changed. `valid_from` alone changes nothing. */
export function priceBody(form, before) {
  const body = (f) => ({
    rate_per_unit: String(f.rate_per_unit).trim(), tiers: f.tiers.length ? f.tiers.map(t => ({ up_to: String(t.up_to).trim(), rate: String(t.rate).trim() })) : null,
    is_active: f.is_active, description: f.description.trim() || null,
  })
  const from = form.valid_from ? { valid_from: `${form.valid_from}T00:00:00Z` } : {}
  if (before) {
    const changed = changes(body(form), body(priceForm(before)))
    return Object.keys(changed).length ? { ...changed, ...from } : {}
  }
  return {
    resource_type: form.resource_type, unit: UNITS[form.resource_type] || 'hour', ...body(form), ...from,
    ...(form.project_id ? { project_id: form.project_id } : {}), ...(form.resource_type === 'volume' && form.volume_type.trim() ? { volume_type: form.volume_type.trim() } : {}),
  }
}

export function priceErrors(f) {
  const e = {}
  if (!(number(f.rate_per_unit) >= 0)) e.rate_per_unit = 'A number, 0 or more'
  if (!f.tiers.every((t, i) => number(t.up_to) > (i ? number(f.tiers[i - 1].up_to) : 0) && number(t.rate) >= 0)) e.tiers = 'Each tier needs a rate, and has to end above the one before'
  if (f.valid_from && (!/^\d{4}-\d\d-\d\d$/.test(f.valid_from) || Number.isNaN(Date.parse(f.valid_from)))) e.valid_from = 'A date like 2027-01-31'
  return e
}
