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
import { TableEmpty, TableNoMatch, counterText, fmtBytes } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import FileStoreNodes from '../components/file-store/FileStoreNodes.jsx'
import { ShareModal } from '../components/file-store/ShareModals.jsx'
import ShareNetworks from '../components/file-store/ShareNetworks.jsx'
import ShareStatus from '../components/file-store/ShareStatus.jsx'
import { withText } from '../utils/dns.js'
import { busy } from '../utils/shares.js'

export default function FileStorePage() {
  const navigate = useNavigate()
  const toast = useToast()
  const { user } = useAuth()
  const isAdmin = user?.role === 'admin'
  const [loading, setLoading] = useState(true)
  const [shares, setShares] = useState([])
  const [nets, setNets] = useState([])
  const [nodes, setNodes] = useState([])
  const [selected, setSelected] = useState([])
  const [filter, setFilter] = useState('')
  const [modal, setModal] = useState(null)   // 'create' | 'delete'
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(async () => {
    try {
      const [s, n, h] = await Promise.all([api.getShares(), api.getShareNetworks(), isAdmin ? api.getFileStoreNodes() : { items: [] }])
      setShares(s.items || [])
      setNets(n.items || [])
      setNodes(h.items || [])
      setSelected(before => (s.items || []).filter(x => before.some(b => b.id === x.id)))
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setLoading(false)
    }
  }, [toast, isAdmin])

  useEffect(() => { load() }, [load])

  const pending = busy(shares, nets)
  useEffect(() => {
    if (!pending) return undefined
    const timer = setInterval(load, 4000)
    return () => clearInterval(timer)
  }, [pending, load])

  const deleteSelected = async () => {
    setDeleting(true)
    for (const s of selected) {
      try { await api.deleteShare(s.id) } catch (e) { toast(e.message, 'error') }
    }
    setDeleting(false)
    setModal(null)
    load()
  }

  const open = (s) => navigate(`/file-store/${s.id}`)
  const netOf = (s) => nets.find(n => n.id === s.share_network_id)
  const usable = nets.some(n => n.status === 'active')

  const list = (
    <Table
      header={
        <Header
          variant="h2"
          counter={counterText(shares.length, selected.length)}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh shares" />
              <Button disabled={!selected.length} onClick={() => setModal('delete')}>Delete</Button>
              <Button variant="primary" disabled={!usable} disabledReason="Create a share network first" onClick={() => setModal('create')}>Create share</Button>
            </SpaceBetween>
          }
        >
          Shares
        </Header>
      }
      filter={<TextFilter filteringText={filter} filteringPlaceholder="Find shares" filteringAriaLabel="Find shares" onChange={({ detail }) => setFilter(detail.filteringText)} />}
      selectionType="multi"
      selectedItems={selected}
      onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
      ariaLabels={{ selectionGroupLabel: 'Shares', allItemsSelectionLabel: () => 'Select all shares', itemSelectionLabel: (_, s) => `Select ${s.name}` }}
      trackBy="id"
      columnDefinitions={[
        { id: 'name', header: 'Share', isRowHeader: true, cell: s => <Link href={`/file-store/${s.id}`} onFollow={(e) => { e.preventDefault(); open(s) }}>{s.name}</Link> },
        { id: 'size', header: 'Size', cell: s => `${s.size_gb} GB` },
        { id: 'used', header: 'Used', cell: s => fmtBytes(s.used_bytes) },
        { id: 'protocol', header: 'Protocol', cell: s => s.protocol },
        { id: 'network', header: 'Share network', cell: s => netOf(s)?.name || '—' },
        { id: 'status', header: 'Status', cell: s => <ShareStatus of={s} /> },
      ]}
      items={withText(shares, filter, ['name', 'protocol', 'export_location'])}
      loading={loading}
      loadingText="Loading shares"
      empty={filter ? <TableNoMatch onClear={() => setFilter('')} /> : <TableEmpty title="No shares" description={usable ? 'Create a share, then allow the addresses that may mount it.' : 'Create a share network first.'} />}
    />
  )

  return (
    <ContentLayout header={<Header variant="h1" description="Shares of files that several servers use at the same time">File Store</Header>}>
      <Tabs
        tabs={[
          { id: 'shares', label: 'Shares', content: list },
          { id: 'networks', label: 'Share networks', content: <ShareNetworks items={nets} shares={shares} nodes={nodes} isAdmin={isAdmin} reload={load} /> },
          ...(isAdmin ? [{ id: 'nodes', label: 'Nodes', content: <FileStoreNodes items={nodes} reload={load} /> }] : []),
        ]}
      />
      {modal === 'create' && <ShareModal nets={nets} onDismiss={() => setModal(null)} onDone={open} />}
      {modal === 'delete' && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete share"
          description="Its files are deleted with it. A share with snapshots cannot be deleted."
          loading={deleting}
          onDismiss={() => setModal(null)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
