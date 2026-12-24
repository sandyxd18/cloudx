/** What the page for high availability shows and sends. */

export const METHODS = [
  { value: 'auto', label: 'Any host', description: 'The other hosts of the segment that are not reserved' },
  { value: 'reserved_host', label: 'Reserved hosts', description: 'Only hosts that are kept empty for this' },
  { value: 'auto_priority', label: 'Any host, then a reserved one', description: 'A reserved host only when no other has room' },
  { value: 'rh_priority', label: 'A reserved host, then any', description: 'Other hosts only when no reserved one is left' },
]
export const methodLabel = (m) => METHODS.find(x => x.value === m)?.label || m

const DOWN = {
  recovering: { type: 'in-progress', text: 'Its servers are moved' },
  fenced: { type: 'error', text: 'Down, cut off from its disks' },
  down: { type: 'error', text: 'Down' },
}

export function hostStatus(h) {
  if (DOWN[h.state]) return DOWN[h.state]
  if (h.maintenance) return { type: 'stopped', text: 'In maintenance' }
  if (h.held) return { type: 'warning', text: 'Silent, held: too much of its segment is silent' }
  if (h.state === 'suspect') return { type: 'pending', text: 'Silent' }
  if (h.faults) return { type: 'warning', text: `No new servers: ${h.faults}` }
  return { type: 'success', text: 'Up' }
}

export const segmentForm = (s) => ({
  name: s?.name || '', description: s?.description || '', recovery_method: s?.recovery_method || 'auto',
  max_down_percent: String(s?.max_down_percent || 50), protect_all: s?.protect_all || false,
})

export const segmentBody = (f) => ({
  name: f.name.trim(), description: f.description.trim() || null, recovery_method: f.recovery_method,
  max_down_percent: Number(f.max_down_percent), protect_all: f.protect_all,
})

export const percentOk = (v) => Number.isInteger(Number(v)) && Number(v) >= 1 && Number(v) <= 100
