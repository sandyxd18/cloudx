// Filters of the event log, and the form of a webhook subscription

const SINCE = { '1h': 3600, '1d': 86400, '7d': 7 * 86400, '30d': 30 * 86400 }

export const SINCE_OPTIONS = [
  { value: '', label: 'Any time' }, { value: '1h', label: 'Last hour' }, { value: '1d', label: 'Last 24 hours' },
  { value: '7d', label: 'Last 7 days' }, { value: '30d', label: 'Last 30 days' },
]

/** The query of the event log for what is chosen on the page. */
export function logQuery({ types = [], resourceId = '', source = '', since = '' }, now = Date.now()) {
  return {
    event_type: types.join(','),
    resource_id: resourceId.trim(),
    source,
    since: SINCE[since] ? new Date(now - SINCE[since] * 1000).toISOString() : '',
  }
}

/** Choices for event types: every kind of event of a resource (volume.*), then each event by itself. */
export function typeOptions(types) {
  const starts = [...new Set(types.map(t => t.event_type.split('.').slice(0, t.event_type.startsWith('compute.') || t.event_type.startsWith('network.') ? 2 : 1).join('.')))]
    .filter(s => types.filter(t => t.event_type.startsWith(`${s}.`)).length > 1)
  return [
    { label: 'Groups', options: starts.map(s => ({ value: `${s}.*`, label: `${s}.*`, description: `Every event that starts with ${s}.` })) },
    { label: 'Events', options: types.map(t => ({ value: t.event_type, label: t.event_type, description: t.description })) },
  ].filter(g => g.options.length)
}

/** What a user typed as names of events: separated by commas or spaces. */
export const typeNames = (text) => [...new Set(text.split(/[\s,]+/).filter(Boolean))]

export function webhookForm(s) {
  return { name: s?.name || '', endpoint_url: s?.endpoint_url || '', event_types: s ? (s.event_types.includes('*') ? [] : s.event_types) : [],
    other: '', is_active: s?.is_active ?? true, all_projects: s?.all_projects ?? false }
}

/** No event chosen means all of them. Of an existing subscription only what changed is sent, so that its URL is not checked again for nothing. */
export function webhookBody(form, before) {
  const types = [...new Set([...form.event_types, ...typeNames(form.other)])]
  const body = { name: form.name.trim(), endpoint_url: form.endpoint_url.trim(), event_types: types.length ? types : ['*'], is_active: form.is_active }
  if (!before) return form.all_projects ? { ...body, all_projects: true } : body
  return Object.fromEntries(Object.entries(body).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify(before[k])))
}
