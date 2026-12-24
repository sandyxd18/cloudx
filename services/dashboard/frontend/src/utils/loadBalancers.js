/* What a load balancer can do depends on its type: an NLB is OVN, which only passes packets on; an ALB is HAProxy. */

export const STATUS = {
  ACTIVE: 'success', PENDING_CREATE: 'in-progress', PENDING_UPDATE: 'in-progress', PENDING_DELETE: 'in-progress', ERROR: 'error',
  ONLINE: 'success', OFFLINE: 'stopped',
}

export const isPending = lb => !!lb?.provisioning_status?.startsWith('PENDING_')

const pick = labels => value => ({ value, label: labels[value] || value })
const algorithm = pick({ ROUND_ROBIN: 'Round Robin', LEAST_CONNECTIONS: 'Least Connections', SOURCE_IP: 'Source IP' })
const plain = pick({})

/* The first of each list is the default. */
export const protocols = type => (type === 'ALB' ? ['HTTP', 'TCP'] : ['TCP', 'UDP']).map(plain)
export const algorithms = type => (type === 'ALB' ? ['ROUND_ROBIN', 'LEAST_CONNECTIONS', 'SOURCE_IP'] : ['ROUND_ROBIN', 'SOURCE_IP']).map(algorithm)
export const monitors = (type, protocol) => (type === 'ALB' ? ['TCP', 'HTTP', 'HTTPS'] : [protocol === 'UDP' ? 'UDP' : 'TCP']).map(plain)

/* `chosen` when the list has it, else the default: after a change of the type or the protocol. */
export const keep = (options, chosen) => options.find(o => o.value === chosen?.value) || options[0]

export const addressOf = server => server.ip_address || (server.addresses && Object.values(server.addresses)[0]?.[0]?.addr) || null

/* All of it or nothing: when a part is refused, the load balancer goes again, so that a second try does not leave two. */
export async function createAll(api, { lb, listener, pool, monitor }) {
  const made = await api.createLoadBalancer(lb)
  try {
    const ls = await api.createListener(made.id, listener)
    const p = await api.createPool(ls.id, pool)
    if (monitor) await api.createHealthMonitor(p.id, monitor)
  } catch (e) {
    await api.deleteLoadBalancer(made.id).catch(() => {})
    throw e
  }
  return made
}
