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
