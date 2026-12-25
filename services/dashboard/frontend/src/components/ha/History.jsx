import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { TableEmpty, fmtDate, shortId } from '../common.jsx'

const TYPES = { done: 'success', finished: 'success', failed: 'error', error: 'error', skipped: 'warning', ignored: 'stopped', pending: 'pending' }
const status = (x) => <StatusIndicator type={TYPES[x.status] || 'in-progress'}>{x.status}</StatusIndicator>

export function Recoveries({ items, names, isAdmin, act }) {
  return (
    <Table trackBy="id" wrapLines header={<Header variant="h2" counter={`(${items.length})`}>Recoveries</Header>}
      columnDefinitions={[
        { id: 'server', header: 'Server', isRowHeader: true, cell: r => (r.server_id ? names[r.server_id] || shortId(r.server_id, 8) : '-') },
        { id: 'host', header: 'From host', cell: r => r.host },
        { id: 'status', header: 'Status', minWidth: 130, cell: status },
        { id: 'attempts', header: 'Retries', cell: r => r.attempts },
        { id: 'msg', header: 'Message', cell: r => r.message || '-' },
        { id: 'at', header: 'Started', cell: r => fmtDate(r.started_at) },
        ...(isAdmin ? [{ id: 'actions', header: 'Actions', cell: r => (r.status === 'failed'
          ? <Button variant="inline-link" ariaLabel={`Try ${names[r.server_id] || r.server_id} again`} onClick={() => act(() => api.retryHaRecovery(r.id))}>Try again</Button> : '-') }] : []),
      ]}
      items={items} empty={<TableEmpty title="No recoveries" description="Nothing has failed over." />} />
  )
}

/** The reports that a host is down, for the admin. */
export function Notifications({ items }) {
  return (
    <Table trackBy="id" wrapLines header={<Header variant="h2" counter={`(${items.length})`}>Reports</Header>}
      columnDefinitions={[
        { id: 'host', header: 'Host', isRowHeader: true, cell: n => n.host },
        { id: 'source', header: 'Reported by', cell: n => n.source },
        { id: 'status', header: 'Status', minWidth: 130, cell: status },
        { id: 'msg', header: 'Result', cell: n => n.message || '-' },
        { id: 'at', header: 'Reported', cell: n => fmtDate(n.created_at) },
        { id: 'end', header: 'Finished', cell: n => (n.finished_at ? fmtDate(n.finished_at) : '-') },
      ]}
      items={items} empty={<TableEmpty title="No reports" description="No host has been reported as down." />} />
  )
}
