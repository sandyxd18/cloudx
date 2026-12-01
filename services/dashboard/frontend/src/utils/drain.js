// What `cloudx host drain` does, for the dashboard: the plan for the servers of a node and the reading of a server
// that is being moved. Same rules as cli/cloudx_cli/commands/host.py.

/** One entry per server on `node`: {server, id, action, reason}; action is live-migrate, cold-migrate or skip. A server
 *  is held back when it is not ACTIVE or SHUTOFF, or when it is ACTIVE and one of its volumes (root or attached) is a
 *  local volume on `node`: that disk cannot follow it live. */
export function planDrain(node, servers, volumes) {
  const plan = []
  for (const s of servers) {
    if (s.host !== node) continue
    const entry = { server: s.name || s.id, id: s.id }
    if (s.status === 'SHUTOFF') { plan.push({ ...entry, action: 'cold-migrate', reason: 'stopped: moved cold' }); continue }
    if (s.status !== 'ACTIVE') {
      plan.push({ ...entry, action: 'skip', reason: `status is ${s.status}, only ACTIVE and SHUTOFF servers are moved` })
      continue
    }
    const local = volumes.filter(v =>
      (v.attached_to_server_id === s.id || v.id === s.root_volume_id) && v.host === node && v.backend !== 'ceph')
    if (local.length) {
      plan.push({ ...entry, action: 'skip', reason: `volume ${local.map(v => v.name || v.id).join(', ')} is a local LV on ${node}` })
    } else {
      plan.push({ ...entry, action: 'live-migrate', reason: 'running, no local volume on the node' })
    }
  }
  return plan
}

/** Reads a server while it moves off `node`: {done:false} while it is still moving, else {done:true, result, reason}
 *  with result "migrated" or "failed". */
export function moveOutcome(node, action, current) {
  const want = action === 'cold-migrate' ? 'SHUTOFF' : 'ACTIVE'
  if (current.status === 'ERROR') return { done: true, result: 'failed', reason: `status is ERROR (host ${current.host})` }
  if (current.status === want) {
    if (current.host && current.host !== node) return { done: true, result: 'migrated', reason: `moved to ${current.host}` }
    return { done: true, result: 'failed', reason: `came back ${current.status} on ${node}: the migration was cancelled or rolled back` }
  }
  return { done: false }
}
