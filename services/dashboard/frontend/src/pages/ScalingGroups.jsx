import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Link from '@cloudscape-design/components/link'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { ResourceStatus, TableEmpty, TableNoMatch, counterText } from '../components/common.jsx'
import DeleteGroups from '../components/scaling-groups/DeleteGroups.jsx'
import ScaleModal from '../components/scaling-groups/ScaleModal.jsx'
import { numbersOf } from '../utils/scalingGroups.js'

const REFRESH = 10000

export default function ScalingGroupsPage() {
  const toast = useToast()
  const navigate = useNavigate()
  const [groups, setGroups] = useState([])
  const [loading, setLoading] = useState(true)
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null)   // 'scale' | 'delete'

  const load = useCallback(() => api.getScalingGroups().then(rows => {
    setGroups(rows)
    setSelected(old => rows.filter(r => old.some(o => o.id === r.id)))
  }).finally(() => setLoading(false)), [])
  useEffect(() => {
    load().catch(e => toast(e.message, 'error'))
    const timer = setInterval(() => load().catch(() => {}), REFRESH)
    return () => clearInterval(timer)
  }, [load, toast])

  const refresh = () => load().catch(e => toast(e.message, 'error'))
  const close = () => { setModal(null); refresh() }
  const q = filter.trim().toLowerCase()
  const shown = q ? groups.filter(g => g.name.toLowerCase().includes(q) || g.status.includes(q)) : groups

  return (
    <ContentLayout header={
      <Header variant="h1" counter={counterText(groups.length, selected.length)} description="Groups of equal servers that grow and shrink with their load"
        actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Button iconName="refresh" onClick={refresh} ariaLabel="Refresh scaling groups" />
            <Button disabled={!selected.length} onClick={() => setModal('delete')}>Delete</Button>
            <Button disabled={selected.length !== 1 || selected[0].status === 'deleting'} onClick={() => setModal('scale')}>Scale</Button>
            <Button variant="primary" onClick={() => navigate('/scaling-groups/create')}>Create scaling group</Button>
          </SpaceBetween>}>Scaling groups</Header>}>
      <Table variant="full-page" stickyHeader selectionType="multi" trackBy="id" items={shown} loading={loading} loadingText="Loading scaling groups"
        selectedItems={selected} onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        columnDefinitions={[
          { id: 'name', header: 'Name', cell: g => <Link href={`/scaling-groups/${g.id}`} onFollow={e => { e.preventDefault(); navigate(`/scaling-groups/${g.id}`) }}>{g.name}</Link> },
          { id: 'status', header: 'Status', cell: g => (g.problem && g.status === 'active' ? <StatusIndicator type="warning">{g.problem}</StatusIndicator> : <ResourceStatus status={g.status} />) },
          { id: 'servers', header: 'Servers', cell: numbersOf },
          { id: 'limits', header: 'Limits', cell: g => `${g.min_instances} to ${g.max_instances}` },
          { id: 'cpu', header: 'Target CPU', cell: g => (g.target_cpu_percent === null ? 'None' : `${g.target_cpu_percent}%`) },
          { id: 'template', header: 'Template version', cell: g => g.template_version },
        ]}
        filter={<TextFilter filteringText={filter} onChange={({ detail }) => setFilter(detail.filteringText)} filteringPlaceholder="Filter scaling groups" />}
        empty={filter ? <TableNoMatch onClear={() => setFilter('')} />
          : <TableEmpty title="No scaling groups" description="A group keeps a number of equal servers, and adds or removes some with their load." />} />
      {modal === 'scale' && <ScaleModal group={selected[0]} onDismiss={close} onDone={close} />}
      {modal === 'delete' && <DeleteGroups groups={selected} onDismiss={() => setModal(null)} onDone={() => { setSelected([]); close() }} />}
    </ContentLayout>
  )
}
