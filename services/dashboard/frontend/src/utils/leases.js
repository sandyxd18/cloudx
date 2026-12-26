const STATE = { active: 'success', partial: 'warning', starting: 'in-progress', expired: 'stopped' }

export const leaseState = s => STATE[s] || 'pending'

/** Places on the nodes: how many have a server, and how many of those asked for there is no room for. */
export function leasePlaces(lease) {
  if (!['active', 'partial'].includes(lease.status)) return '—'
  const places = `${lease.used} of ${lease.held} used`
  return lease.held < lease.amount ? `${places}, ${lease.amount - lease.held} missing` : places
}

/** The leases a server of this flavor can take a place from, for a Select. */
export function leaseOptions(leases, flavor) {
  return leases
    .filter(l => ['active', 'partial'].includes(l.status) && l.flavor === flavor)
    .map(l => ({ value: l.id, label: l.name, description: `${Math.max(0, l.held - l.used)} of ${l.amount} places free` }))
}

const pad = n => String(n).padStart(2, '0')

/** The UTC time of the API ("2030-01-01T08:00:00") as the value of a datetime-local field. */
export function toLocalField(utc) {
  const d = new Date(utc + 'Z')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export const ON_END = [
  { value: 'keep', label: 'Keep the instances', description: 'They run on as ordinary instances' },
  { value: 'delete', label: 'Delete the instances', description: 'With their root volumes; the data on them is gone' },
]

/** What the edit form changes about a lease: only the fields that differ, so that an end nobody touched keeps its seconds. */
export function leaseChanges(lease, form) {
  const out = {}
  if (form.name !== lease.name) out.name = form.name
  if (Number(form.amount) !== lease.amount) out.amount = Number(form.amount)
  if (form.end !== toLocalField(lease.end_at)) out.end_at = new Date(form.end).toISOString()
  if (form.onEnd !== lease.on_end) out.on_end = form.onEnd
  return out
}
