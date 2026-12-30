import { useCallback, useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import ActionModal from '../components/ActionModal.jsx'
import { PageLoading } from '../components/common.jsx'
import DatabaseHealth from '../components/databases/DatabaseHealth.jsx'
import ObjectsTab from '../components/databases/ObjectsTab.jsx'
import PasswordModal from '../components/databases/PasswordModal.jsx'
import PitrTab from '../components/databases/PitrTab.jsx'
import ReplicasTab from '../components/databases/ReplicasTab.jsx'
import SettingsTab from '../components/databases/SettingsTab.jsx'
import ResourceMetrics from '../components/telemetry/ResourceMetrics.jsx'
import { canManage, canPitr, endpointsOf, resizeBody, resizeProblem, usedPercent } from '../utils/databases.js'
import { sizeText } from '../utils/objects.js'

const REFRESH = 5000

function Resize({ instance, onDismiss, onDone }) {
  const [flavors, setFlavors] = useState([])
  const [form, setForm] = useState({ flavor: instance.flavor, size: String(instance.size_gb ?? '') })
  useEffect(() => { api.getFlavors().then(f => setFlavors(f.flavors || f.items || f || [])).catch(() => {}) }, [])
  const problem = resizeProblem(instance, form)
  const submit = async () => { await api.changeDatabase(instance.id, resizeBody(instance, form)); onDone() }
  return (
    <ActionModal title="Change size" action="Change" disabled={Boolean(problem)} submit={submit} onDismiss={onDismiss}>
      <Alert type="warning">The database is away for about a minute while its server stops.</Alert>
      <FormField label="Flavor">
        <Select selectedOption={form.flavor ? { value: form.flavor, label: form.flavor } : null} options={flavors.map(f => ({ value: f.name, label: f.name }))}
          onChange={({ detail }) => setForm(f => ({ ...f, flavor: detail.selectedOption.value }))} />
      </FormField>
      {instance.storage === 'block' && (
        <FormField label="Volume (GB)" description="It can only grow." errorText={/grow/.test(problem) ? problem : ''}>
          <Input type="number" value={form.size} onChange={({ detail }) => setForm(f => ({ ...f, size: detail.value }))} />
        </FormField>
      )}
    </ActionModal>
  )
}

export default function DatabaseDetailPage() {
  const { id } = useParams()
  const toast = useToast()
  const [instance, setInstance] = useState(null)
  const [loading, setLoading] = useState(true)
  const [tab, setTab] = useState(null)
  const [modal, setModal] = useState(null)
  const [password, setPassword] = useState(null)

  const load = useCallback(() => api.getDatabase(id).then(setInstance).finally(() => setLoading(false)), [id])
  useEffect(() => {
    load().catch(e => toast(e.message, 'error'))
    const timer = setInterval(() => load().catch(() => {}), REFRESH)
    return () => clearInterval(timer)
  }, [load, toast])

  if (loading) return <PageLoading text="Loading database" />
  if (!instance) return <Box variant="h2">Database not found</Box>

  const act = async (fn) => { try { await fn(); await load() } catch (e) { toast(e.message, 'error') } }
  const restart = () => act(() => api.databaseAction(id, 'restart'))
  const can = canManage(instance)
  const used = usedPercent(instance.disk)
  const problem = instance.error || instance.health_error
  const tabs = [
    ...(instance.agent ? [
      ...(instance.primary_id ? [] : [{ id: 'objects', label: 'Databases and users', content: <ObjectsTab instance={instance} /> }]),
      { id: 'settings', label: 'Settings', content: <SettingsTab instance={instance} onRestart={restart} /> },
      ...(canPitr(instance) ? [{ id: 'replicas', label: 'Replicas', content: <ReplicasTab instance={instance} onChange={load} /> }] : []),
      ...(canPitr(instance) && !instance.primary_id ? [{ id: 'pitr', label: 'Point in time', content: <PitrTab instance={instance} onChange={load} onRestored={r => setPassword(r)} /> }] : []),
      { id: 'monitoring', label: 'Monitoring', content: <ResourceMetrics type="database" id={id} /> },
    ] : []),
  ]

  return (
    <ContentLayout header={
      <Header variant="h1" actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button iconName="refresh" onClick={() => act(async () => {})} ariaLabel="Refresh database" />
          <Button disabled={instance.status !== 'stopped'} onClick={() => act(() => api.databaseAction(id, 'start'))}>Start</Button>
          <Button disabled={instance.status !== 'active'} onClick={() => act(() => api.databaseAction(id, 'stop'))}>Stop</Button>
          <Button disabled={!can || instance.health !== 'up'} onClick={restart}>Restart database</Button>
          <Button disabled={instance.backend !== 'vm' || !['active', 'stopped'].includes(instance.status)} onClick={() => setModal('resize')}>Change size</Button>
          <Button disabled={!can || instance.health !== 'up' || Boolean(instance.primary_id)} onClick={() => setModal('password')}>Reset admin password</Button>
        </SpaceBetween>}>{instance.name}</Header>}>
      <SpaceBetween size="l">
        {problem && <Alert type={instance.status === 'error' || instance.health === 'down' ? 'error' : 'warning'}>{problem}</Alert>}
        {instance.restart_error && <Alert type="warning" header="The last restart of the database failed">{instance.restart_error}</Alert>}
        {instance.address_error && <Alert type="warning" header="The address of the group could not be set up">{instance.address_error}</Alert>}
        <Container header={<Header variant="h2">Overview</Header>}>
          <KeyValuePairs columns={4} items={[
            { label: 'Status', value: instance.status },
            { label: 'Database', value: <DatabaseHealth instance={instance} /> },
            { label: 'Engine', value: `${instance.engine}${instance.version ? ` ${instance.version}` : ''}` },
            ...(endpointsOf(instance).length ? endpointsOf(instance) : [['Endpoint', '-']]).map(([label, value]) => ({ label, value })),
            ...(instance.role === 'replica' ? [{ label: 'Role', value: 'Replica' }] : []),
            { label: 'Administrator', value: instance.admin_user },
            { label: 'Allowed network', value: instance.allowed_cidr || '-' },
            { label: 'Connections', value: instance.connections == null ? '-' : `${instance.connections} of ${instance.max_connections}` },
            { label: 'Disk', value: used === null ? '-' : `${sizeText(instance.disk.used)} of ${sizeText(instance.disk.size)} (${used}%)` },
            { label: 'Runs on', value: `${instance.backend} / ${instance.storage}` },
            { label: 'Flavor', value: instance.flavor || '-' },
            { label: 'Volume', value: instance.size_gb ? `${instance.size_gb} GB` : '-' },
            { label: 'Id', value: instance.id },
          ]} />
        </Container>
        {tabs.length ? <Tabs activeTabId={tabs.some(t => t.id === tab) ? tab : tabs[0].id} onChange={({ detail }) => setTab(detail.activeTabId)} tabs={tabs} />
          : <Alert type="info">Users, databases, settings and metrics need an instance on a server that was made by this version of CloudX. Connect as the administrator to manage this one.</Alert>}
      </SpaceBetween>
      {modal === 'resize' && <Resize instance={instance} onDismiss={() => setModal(null)} onDone={() => { setModal(null); load() }} />}
      {modal === 'password' && (
        <ActionModal title="Reset the admin password" action="Reset" onDismiss={() => setModal(null)}
          submit={async () => { const r = await api.resetDatabasePassword(id); setModal(null); setPassword({ admin_user: instance.admin_user, password: r.password }) }}>
          <Box>Programs that log in as {instance.admin_user} need the new password within some seconds.</Box>
        </ActionModal>
      )}
      {password && <PasswordModal user={password.admin_user} password={password.password} onDismiss={() => setPassword(null)} />}
    </ContentLayout>
  )
}
