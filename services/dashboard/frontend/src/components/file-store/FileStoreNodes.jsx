import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty, timeAgo } from '../common.jsx'
import { roomText } from '../../utils/shares.js'

/** The nodes that hold shares, for the admin. */
export default function FileStoreNodes({ items, reload }) {
  const toast = useToast()
  const set = async (n) => {
    try { await api.updateFileStoreNode(n.host, { enabled: !n.enabled }); await reload() } catch (e) { toast(e.message, 'error') }
  }
  return (
    <Table
      trackBy="host"
      header={<Header variant="h2" counter={`(${items.length})`} description="Nothing new comes to a disabled node. What it has stays until you move it.">Nodes</Header>}
      columnDefinitions={[
        { id: 'host', header: 'Node', isRowHeader: true, cell: n => n.host },
        { id: 'status', header: 'Status', cell: n => (
          <StatusIndicator type={n.status !== 'up' ? 'error' : n.enabled ? 'success' : 'stopped'}>{n.status !== 'up' ? 'Silent' : n.enabled ? 'Up' : 'Up, disabled'}</StatusIndicator>
        ) },
        { id: 'room', header: 'Free space', cell: n => roomText(n.room_gb) },
        { id: 'protocols', header: 'Protocols', cell: n => n.protocols.map(p => p.toUpperCase()).join(', ') },
        { id: 'nets', header: 'Share networks', cell: n => n.share_networks },
        { id: 'seen', header: 'Last heard', cell: n => timeAgo(n.last_seen) },
        { id: 'actions', header: 'Actions', cell: n => <Button variant="inline-link" ariaLabel={`${n.enabled ? 'Disable' : 'Enable'} ${n.host}`} onClick={() => set(n)}>{n.enabled ? 'Disable' : 'Enable'}</Button> },
      ]}
      items={items}
      empty={<TableEmpty title="No nodes" description="A node shows here once its file-store-worker runs." />}
    />
  )
}
