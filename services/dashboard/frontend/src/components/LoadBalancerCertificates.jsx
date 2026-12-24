import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { fmtDate, TableEmpty } from './common.jsx'

const DAY = 86400000

function Expiry({ at }) {
  if (!at) return '—'
  const days = Math.ceil((new Date(at) - Date.now()) / DAY)
  const type = days <= 0 ? 'error' : days <= 30 ? 'warning' : 'success'
  return <StatusIndicator type={type}>{days <= 0 ? 'Expired' : `${days} days`} ({fmtDate(at)})</StatusIndicator>
}

export default function LoadBalancerCertificates({ certificates, listeners, onAdd, onRenew, onDelete }) {
  const names = ids => ids.map(id => listeners.find(l => l.id === id)?.name || id).join(', ')
  return (
    <Table
      items={certificates} trackBy="id" wrapLines
      header={<Header variant="h2" counter={`(${certificates.length})`} actions={<Button onClick={onAdd}>Add certificate</Button>}
        description="For HTTPS listeners. The private keys are in key-manager.">Certificates</Header>}
      columnDefinitions={[
        { id: 'name', header: 'Name', cell: c => c.name, isRowHeader: true },
        { id: 'names', header: 'For', cell: c => c.dns_names?.join(', ') || '—' },
        { id: 'expiry', header: 'Expires in', cell: c => <Expiry at={c.not_after} /> },
        { id: 'used', header: 'Listeners', cell: c => names(c.listeners || []) || '—' },
        { id: 'act', header: 'Actions', cell: c => (
          <SpaceBetween direction="horizontal" size="s">
            <Button variant="inline-link" ariaLabel={`Renew ${c.name}`} onClick={() => onRenew(c)}>Renew</Button>
            <Button variant="inline-link" ariaLabel={`Delete ${c.name}`} disabled={!!c.listeners?.length} disabledReason="A listener serves it" onClick={() => onDelete(c)}>Delete</Button>
          </SpaceBetween>
        ) },
      ]}
      empty={<TableEmpty title="No certificates" description="Add one before you make an HTTPS listener." />}
    />
  )
}
