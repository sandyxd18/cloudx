import { useEffect, useState } from 'react'
import { api } from '../../api.js'

const list = (r) => r?.items || r?.load_balancers || (Array.isArray(r) ? r : [])

/** What metrics and alarms are about: {server, volume, load_balancer, database, group, topic}, each [{id, name}]. A service that is not installed gives none. */
export default function useResources() {
  const [found, setFound] = useState({ server: [], volume: [], load_balancer: [], database: [], group: [], topic: [] })
  useEffect(() => {
    let current = true
    const ask = { server: api.getServers, volume: api.getVolumes, load_balancer: api.getLoadBalancers, database: api.getDatabases, group: api.getScalingGroups, topic: api.getTopics }
    for (const [kind, get] of Object.entries(ask)) get().then(r => current && setFound(f => ({ ...f, [kind]: list(r) }))).catch(() => {})
    return () => { current = false }
  }, [])
  return found
}

export const optionsOf = (items) => items.map(i => ({ value: i.id, label: i.name || i.id, description: i.name ? i.id : undefined }))
