import { useEffect, useState, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Link from '@cloudscape-design/components/link'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import TextFilter from '@cloudscape-design/components/text-filter'
import { api } from '../api.js'
import { useAuth, useToast } from '../context.jsx'
import { TableEmpty, TableNoMatch, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import { Blacklist, RecordSearch, Transfers } from '../components/dns/DnsTabs.jsx'
import { ZoneModal } from '../components/dns/ZoneModals.jsx'
import ZoneStatus from '../components/dns/ZoneStatus.jsx'
import { withText } from '../utils/dns.js'

export default function DnsPage() {
  const navigate = useNavigate()
  const toast = useToast()
  const { user } = useAuth()
  const [loading, setLoading] = useState(true)
  const [items, setItems] = useState([])
  const [selected, setSelected] = useState([])
  const [filter, setFilter] = useState('')
  const [deleteModal, setDeleteModal] = useState(false)
  const [createModal, setCreateModal] = useState(false)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      setItems((await api.getZones()).zones || [])
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setLoading(false)
    }
  }, [toast])

  useEffect(() => { load() }, [load])

  const deleteSelected = async () => {
    setBusy(true)
    for (const z of selected) {
      try { await api.deleteZone(z.id) } catch (e) { toast(e.message, 'error') }
    }
    setBusy(false)
    setDeleteModal(false)
    setSelected([])
    load()
  }

  const removable = selected.length > 0 && selected.every(z => z.kind === 'user')
  const open = (z) => navigate(`/dns/${z.id}`)

  const zones = (
    <Table
      header={
        <Header
          variant="h2"
          counter={counterText(items.length, selected.length)}
          description="The platform's own zones are managed automatically and read-only."
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh zones" />
              <Button disabled={!removable} onClick={() => setDeleteModal(true)}>Delete</Button>
              <Button variant="primary" onClick={() => setCreateModal(true)}>Create zone</Button>
            </SpaceBetween>
          }
        >
          Zones
        </Header>
      }
      filter={<TextFilter filteringText={filter} filteringPlaceholder="Find zones" filteringAriaLabel="Find zones" onChange={({ detail }) => setFilter(detail.filteringText)} />}
      selectionType="multi"
      selectedItems={selected}
      onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
      ariaLabels={{ selectionGroupLabel: 'Zones', allItemsSelectionLabel: () => 'Select all zones', itemSelectionLabel: (_, z) => `Select ${z.name}` }}
      trackBy="id"
      columnDefinitions={[
        { id: 'name', header: 'Zone', isRowHeader: true, cell: z => <Link href={`/dns/${z.id}`} onFollow={(e) => { e.preventDefault(); open(z) }}>{z.name}</Link> },
        { id: 'scope', header: 'Scope', cell: z => z.scope },
        { id: 'type', header: 'Records', cell: z => (z.type === 'secondary' ? 'Copied' : z.dnssec ? 'Kept here, signed' : 'Kept here') },
        { id: 'kind', header: 'Owner', cell: z => (z.kind === 'platform' ? 'Platform' : z.project_id === user?.project_id ? 'This project' : z.project_id) },
        { id: 'status', header: 'Status', cell: z => <ZoneStatus zone={z} /> },
        { id: 'serial', header: 'Version', cell: z => z.serial },
        { id: 'description', header: 'Description', cell: z => z.description || '—' },
      ]}
      items={withText(items, filter, ['name', 'description', 'project_id'])}
      loading={loading && !items.length}
      loadingText="Loading zones"
      empty={filter ? <TableNoMatch onClear={() => setFilter('')} /> : <TableEmpty title="No zones" description="Create a zone to host your records." />}
    />
  )

  return (
    <ContentLayout header={<Header variant="h1" description="Zones and records">DNS</Header>}>
      <Tabs
        tabs={[
          { id: 'zones', label: 'Zones', content: zones },
          { id: 'search', label: 'Find records', content: <RecordSearch /> },
          { id: 'transfers', label: 'Transfers', content: <Transfers onTaken={load} /> },
          ...(user?.role === 'admin' ? [{ id: 'reserved', label: 'Reserved names', content: <Blacklist /> }] : []),
        ]}
      />
      {createModal && <ZoneModal onDismiss={() => setCreateModal(false)} onDone={open} />}
      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete zone"
          loading={busy}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
