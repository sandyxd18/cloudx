import { useCallback, useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { fmtBytes } from './common.jsx'
import { STATUS, statRows } from '../utils/loadBalancers.js'

const REFRESH = 15000   // the nodes report every 30 seconds
const count = n => (n === null || n === undefined ? '—' : n.toLocaleString())
const bytes = n => (n === 0 ? '0 B' : n < 1024 && n > 0 ? `${n} B` : fmtBytes(n))

/** What was counted since each part was made. */
export default function LoadBalancerStats({ lb, pools }) {
  const [stats, setStats] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const load = useCallback(() => api.getLoadBalancerStats(lb.id)
    .then(s => { setStats(s); setError('') })
    .catch(e => setError(e.message))
    .finally(() => setLoading(false)), [lb.id])

  useEffect(() => {
    load()
    const timer = setInterval(load, REFRESH)
    return () => clearInterval(timer)
  }, [load])

  if (error) return <Alert type="error" statusIconAriaLabel="Error" action={<Button onClick={load}>Retry</Button>}>{error}</Alert>
  const shown = lb.lb_type === 'ALB' ? [
    { id: 'open', header: 'Open now', cell: r => count(r.active_connections) },
    { id: 'connections', header: 'Connections', cell: r => count(r.total_connections) },
    { id: 'requests', header: 'Requests', cell: r => count(r.requests) },
    { id: 'errors', header: 'Errors', cell: r => count(r.errors) },
    { id: 'in', header: 'Bytes in', cell: r => bytes(r.bytes_in) },
    { id: 'out', header: 'Bytes out', cell: r => bytes(r.bytes_out) },
  ] : []
  return (
    <Table
      items={stats ? statRows(stats, pools) : []} loading={loading} loadingText="Loading statistics" trackBy={r => r.kind + r.id} wrapLines
      header={<Header variant="h2" actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh statistics" />}
        description={lb.lb_type === 'ALB' ? 'Counted since each of them was made; new numbers every 30 seconds. Errors are answers with a 5xx, and for members also connections that failed.'
          : 'A network load balancer runs in OVN, which does not count. The health of its members is known.'}>Statistics</Header>}
      columnDefinitions={[
        { id: 'kind', header: 'What', cell: r => r.kind },
        { id: 'label', header: 'Name', cell: r => r.label, isRowHeader: true },
        { id: 'status', header: 'Status', cell: r => (r.operating_status ? <StatusIndicator type={STATUS[r.operating_status] || 'info'}>{r.operating_status}</StatusIndicator> : '—') },
        ...shown,
      ]}
    />
  )
}
