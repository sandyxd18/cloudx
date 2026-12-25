import { useEffect, useState, useCallback } from 'react'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useAuth, useToast } from '../context.jsx'
import { PageLoading, TableEmpty, fmtDate } from '../components/common.jsx'
import { Notifications, Recoveries } from '../components/ha/History.jsx'
import Hosts from '../components/ha/Hosts.jsx'
import Segments from '../components/ha/Segments.jsx'

function Protected({ items, names, servers, act }) {
  const [pick, setPick] = useState(null)
  const [selected, setSelected] = useState([])
  const free = servers.filter(s => !items.some(p => p.server_id === s.id))
  return (
    <Table selectionType="multi" trackBy="server_id" selectedItems={selected} onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
      ariaLabels={{ selectionGroupLabel: 'Protected servers', allItemsSelectionLabel: () => 'All protected servers', itemSelectionLabel: (_, p) => names[p.server_id] || p.server_id }}
      header={<Header variant="h2" counter={`(${items.length})`} actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button disabled={!selected.length} onClick={() => act(async () => { for (const p of selected) await api.unprotectServer(p.server_id); setSelected([]) })}>Unprotect</Button>
          <Select selectedOption={pick} onChange={({ detail }) => setPick(detail.selectedOption)} placeholder="Choose a server" empty="Every server is protected"
            options={free.map(s => ({ value: s.id, label: s.name }))} />
          <Button variant="primary" disabled={!pick} onClick={() => act(async () => { await api.protectServer(pick.value); setPick(null) })}>Protect</Button>
        </SpaceBetween>}>Protected servers</Header>}
      columnDefinitions={[
        { id: 'name', header: 'Server', isRowHeader: true, cell: p => names[p.server_id] || p.server_id },
        { id: 'since', header: 'Protected since', cell: p => fmtDate(p.created_at) },
      ]}
      items={items} empty={<TableEmpty title="No protected servers" description="Choose a server above and protect it." />} />
  )
}

export default function HighAvailabilityPage() {
  const toast = useToast()
  const { user } = useAuth()
  const isAdmin = user?.role === 'admin'
  const [data, setData] = useState(null)

  const load = useCallback(async () => {
    try {
      const none = { items: [] }
      const [hosts, prot, recs, srv, segments, notes] = await Promise.all([isAdmin ? api.getHaHosts() : none, api.getHaProtected(), api.getHaRecoveries(), api.getServers(),
        isAdmin ? api.getHaSegments() : none, isAdmin ? api.getHaNotifications() : none])
      setData({ hosts: hosts.items, prot: prot.items, recs: recs.items, servers: srv.servers || srv.items || [], segments: segments.items, notes: notes.items })
    } catch (e) {
      toast(e.message, 'error')
      setData(d => d || { hosts: [], prot: [], recs: [], servers: [], segments: [], notes: [] })
    }
  }, [toast, isAdmin])

  // While servers are moved, the page follows.
  const moving = data?.hosts.some(h => h.state === 'recovering') || data?.recs.some(r => r.status === 'pending' || r.status === 'running')
  useEffect(() => { load() }, [load])
  useEffect(() => {
    if (!moving) return undefined
    const t = setInterval(load, 3000)
    return () => clearInterval(t)
  }, [moving, load])

  const act = async fn => {
    try { await fn(); await load() } catch (e) { toast(e.message, 'error') }
  }

  if (!data) return <PageLoading text="Loading high availability" />
  const names = Object.fromEntries(data.servers.map(s => [s.id, s.name]))

  return (
    <ContentLayout header={
      <Header variant="h1" description="When a host goes down, its protected servers are started on another one. Servers with a volume on their own host cannot be protected."
        actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh" />}>
        High availability
      </Header>}>
      <Tabs tabs={[
        { id: 'protected', label: 'Protected servers', content: <Protected items={data.prot} names={names} servers={data.servers} act={act} /> },
        ...(isAdmin ? [{ id: 'hosts', label: 'Hosts', content: <Hosts items={data.hosts} segments={data.segments} act={act} reload={load} /> },
          { id: 'segments', label: 'Segments', content: <Segments items={data.segments} act={act} reload={load} /> }] : []),
        { id: 'recoveries', label: 'Recoveries', content: <Recoveries items={data.recs} names={names} isAdmin={isAdmin} act={act} /> },
        ...(isAdmin ? [{ id: 'reports', label: 'Reports', content: <Notifications items={data.notes} /> }] : []),
      ]} />
    </ContentLayout>
  )
}
