import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Link from '@cloudscape-design/components/link'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { canManage, lossText, replicationOf } from '../../utils/databases.js'
import ActionModal from '../ActionModal.jsx'
import { TableEmpty } from '../common.jsx'

const REFRESH = 5000
const MOST = 3

function Replication({ row }) {
  if (row.role !== 'replica') return '-'
  const [type, text] = replicationOf(row) || ['in-progress', row.status]
  return <StatusIndicator type={type}>{text}</StatusIndicator>
}

/** The whole group, seen from the primary or from one of its replicas. */
export default function ReplicasTab({ instance, onChange }) {
  const toast = useToast()
  const navigate = useNavigate()
  const [rows, setRows] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState(null)
  const [modal, setModal] = useState(null) // 'create' | 'promote' | 'rebuild'
  const [name, setName] = useState('')
  const primaryId = instance.primary_id || instance.id

  const load = useCallback(async () => {
    const [primary, replicas] = await Promise.all([api.getDatabase(primaryId), api.getDatabaseReplicas(primaryId)])
    setRows([primary, ...replicas.items])
    setLoading(false)
  }, [primaryId])
  useEffect(() => {
    load().catch(e => { toast(e.message, 'error'); setLoading(false) })
    const timer = setInterval(() => load().catch(() => {}), REFRESH)
    return () => clearInterval(timer)
  }, [load, toast])

  const [primary, ...replicas] = rows
  const one = rows.find(r => r.id === selected)
  const close = () => setModal(null)
  const done = async () => { close(); await Promise.all([load(), onChange()]) }
  const busy = replicas.some(r => r.replication === 'promoting')
  const loss = one ? lossText(one.may_lose) : ''

  return (
    <>
      <Table variant="container" loading={loading} items={rows} trackBy="id" selectionType="single" selectedItems={one ? [one] : []}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems[0]?.id)}
        ariaLabels={{ selectionGroupLabel: 'Members of the group', itemSelectionLabel: (_, r) => r.name }}
        header={
          <Header variant="h2" counter={rows.length ? `(${replicas.length})` : undefined} description="Copies that can be read from. One of them can become the primary."
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button disabled={!one || one.role !== 'replica' || !['ok', 'connecting', 'error'].includes(one.replication) || busy} onClick={() => setModal('promote')}>Make it the primary</Button>
                <Button disabled={!one || one.role !== 'replica' || !['active', 'stopped', 'error'].includes(one.status) || busy} onClick={() => setModal('rebuild')}>Rebuild</Button>
                <Button variant="primary" disabled={!primary || !canManage(primary) || primary.health !== 'up' || replicas.length >= MOST || busy}
                  onClick={() => { setName(''); setModal('create') }}>Create replica</Button>
              </SpaceBetween>}>Replicas</Header>}
        columnDefinitions={[
          { id: 'name', header: 'Name', isRowHeader: true, cell: r => (r.id === instance.id ? r.name : <Link href={`/databases/${r.id}`} onFollow={e => { e.preventDefault(); navigate(`/databases/${r.id}`) }}>{r.name}</Link>) },
          { id: 'role', header: 'Role', cell: r => (r.role === 'replica' ? 'Replica' : 'Primary') },
          { id: 'status', header: 'Status', cell: r => r.status },
          { id: 'replication', header: 'Replication', cell: r => <Replication row={r} /> },
          { id: 'own', header: 'Its own address', cell: r => r.own_host || '-' },
          { id: 'error', header: 'Error', cell: r => r.error || r.replication_error || '-' },
        ]}
        empty={<TableEmpty title="No replicas" description="Create one to read from, or to go on with when the server of the primary fails." />} />
      {modal === 'create' && (
        <ActionModal title="Create replica" action="Create" disabled={!name.trim()} onDismiss={close}
          submit={async () => { await api.createDatabaseReplica(primaryId, { name: name.trim() }); await done() }}>
          {!replicas.length && <Alert type="info">The database gets another address with its first replica. It stays when another one becomes the primary; the address of now works until then.</Alert>}
          {instance.engine === 'mariadb' && !instance.pitr && !replicas.length && <Alert type="warning">MariaDB restarts once for it, which takes some seconds.</Alert>}
          <Box>A server and a volume like those of the primary are made. They count in the quota and on the bill of the project.</Box>
          <FormField label="Name"><Input value={name} onChange={({ detail }) => setName(detail.value)} /></FormField>
        </ActionModal>
      )}
      {modal === 'promote' && one && (
        <ActionModal title={`Make ${one.name} the primary`} action={loss ? 'Go on without them' : 'Change the primary'} onDismiss={close}
          submit={async () => { await api.promoteDatabase(one.id, Boolean(loss)); await done() }}>
          {loss ? <Alert type="warning">{loss}</Alert>
            : <Box>Nothing is lost: {primary.name} stops, {one.name} gets its last changes and takes over. Programs are cut off for some seconds and have to connect again. {primary.name} becomes a replica.</Box>}
        </ActionModal>
      )}
      {modal === 'rebuild' && one && (
        <ActionModal title={`Rebuild ${one.name}`} action="Rebuild" onDismiss={close} submit={async () => { await api.rebuildDatabaseReplica(one.id); await done() }}>
          <Alert type="warning">Its server and its volume are deleted, with the changes that only it has. A new copy of the primary takes their place.</Alert>
        </ActionModal>
      )}
    </>
  )
}
