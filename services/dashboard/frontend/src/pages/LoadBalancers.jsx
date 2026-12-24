import { useEffect, useState, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Link from '@cloudscape-design/components/link'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { PageLoading, TableEmpty, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import { STATUS, isPending } from '../utils/loadBalancers.js'

export default function LoadBalancersPage() {
  const navigate = useNavigate()
  const toast = useToast()
  const [loading, setLoading] = useState(true)
  const [items, setItems] = useState([])
  const [selected, setSelected] = useState([])
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const data = await api.getLoadBalancers()
      setItems(data.load_balancers || [])
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setLoading(false)
    }
  }, [toast])

  useEffect(() => { load() }, [load])

  useEffect(() => {
    if (!items.some(isPending)) return undefined
    const timer = setTimeout(load, 3000)
    return () => clearTimeout(timer)
  }, [items, load])

  const deleteSelected = async () => {
    if (!selected.length) return
    setDeleting(true)
    let gone = 0
    for (const lb of selected) {
      try { await api.deleteLoadBalancer(lb.id); gone += 1 } catch (e) { toast(`${lb.name}: ${e.message}`, 'error') }
    }
    setDeleting(false)
    setDeleteModal(false)
    setSelected([])
    if (gone) toast(`Deleting ${gone} load balancer(s)`, 'success')
    load()
  }

  if (loading && !items.length) return <PageLoading text="Loading load balancers" />

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(items.length, selected.length)}
          description="One address for several servers: network load balancers in OVN, application load balancers in HAProxy"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh load balancers" />
              <ButtonDropdown
                disabled={!selected.length}
                items={[
                  { id: 'delete', text: 'Delete load balancer' },
                ]}
                onItemClick={({ detail }) => {
                  if (detail.id === 'delete') setDeleteModal(true)
                }}
              >
                Actions
              </ButtonDropdown>
              <Button variant="primary" onClick={() => navigate('/load-balancers/create')}>
                Create load balancer
              </Button>
            </SpaceBetween>
          }
        >
          Load Balancers
        </Header>
      }
    >
      <Table
        variant="full-page"
        stickyHeader
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy="id"
        columnDefinitions={[
          {
            id: 'name',
            header: 'Name',
            cell: item => (
              <Link href={`/load-balancers/${item.id}`} onFollow={(e) => { e.preventDefault(); navigate(`/load-balancers/${item.id}`) }}>
                {item.name}
              </Link>
            ),
            sortingField: 'name',
          },
          {
            id: 'type',
            header: 'Type',
            cell: item => (
              <Box>{item.lb_type === 'ALB' ? 'Application (L7)' : 'Network (L4)'}</Box>
            ),
          },
          { id: 'vip', header: 'VIP Address', cell: item => item.vip_address || '-' },
          { id: 'fip', header: 'Floating IP', cell: item => item.vip_floating_ip || '-' },
          { id: 'nodes', header: 'Nodes', cell: item => (item.lb_type !== 'ALB' ? 'All' : item.sides?.length ? item.sides.map(s => s.host).join(', ') : item.host || '-') },
          {
            id: 'status',
            header: 'Provisioning status',
            cell: item => (
              <>
                <StatusIndicator type={STATUS[item.provisioning_status] || 'info'}>{item.provisioning_status}</StatusIndicator>
                {item.status_reason && <div><Box variant="small">{item.status_reason}</Box></div>}
              </>
            ),
          },
          {
            id: 'operating',
            header: 'Operating status',
            cell: item => (
              <StatusIndicator type={STATUS[item.operating_status] || 'info'}>
                {item.operating_status}
              </StatusIndicator>
            ),
          },
        ]}
        items={items}
        loading={loading && !items.length}
        loadingText="Loading load balancers"
        empty={<TableEmpty title="No load balancers" subtitle="Create a load balancer to distribute traffic." />}
        header={<Header variant="h2">Load Balancers</Header>}
      />
      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete Load Balancer"
          loading={deleting}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
