import { useEffect, useState, useCallback } from 'react'
import Alert from '@cloudscape-design/components/alert'
import AttributeEditor from '@cloudscape-design/components/attribute-editor'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import FormField from '@cloudscape-design/components/form-field'
import Checkbox from '@cloudscape-design/components/checkbox'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { PageLoading, TableEmpty, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import ContainerTerminal from '../components/ContainerTerminal.jsx'
import RegistriesModal from '../components/RegistriesModal.jsx'
import { mountOptions, mountsBody, mountsText } from '../utils/mounts.js'

const stateType = s => (s === 'running' ? 'success' : s === 'error' ? 'error' : s === 'stopped' ? 'stopped' : s === 'unknown' ? 'warning' : 'pending')
const POLICIES = [
  { value: 'always', label: 'Always', description: 'Started again whenever it ends' },
  { value: 'on-failure', label: 'On failure', description: 'Started again when its exit code is not 0' },
  { value: 'no', label: 'Never', description: 'It runs once' },
]
const policyOf = v => POLICIES.find(p => p.value === v) || POLICIES[0]

export default function ContainersPage() {
  const toast = useToast()
  const [loading, setLoading] = useState(true)
  const [items, setItems] = useState([])
  const [networks, setNetworks] = useState([])
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null) // 'create' | 'edit' | 'logs' | 'shell' | 'registries' | 'delete'
  const [busy, setBusy] = useState(false)
  const [logs, setLogs] = useState('')
  const [name, setName] = useState('')
  const [image, setImage] = useState('')
  const [net, setNet] = useState(null)
  const [cpu, setCpu] = useState('0.5')
  const [mem, setMem] = useState('128')
  const [policy, setPolicy] = useState(POLICIES[0])
  const [force, setForce] = useState(false)
  const [registries, setRegistries] = useState([])
  const [registry, setRegistry] = useState(null)
  const [mounts, setMounts] = useState([]) // { source, path, readOnly }
  const [sources, setSources] = useState([])

  const one = selected.length === 1 ? selected[0] : null

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [c, t, r] = await Promise.all([api.getContainers(), api.getNetworks(), api.getRegistries().catch(() => ({ items: [] }))])
      setRegistries(r.items || [])
      setItems(c.items || [])
      setNetworks((t.networks || t.items || t || []).filter(x => !x.external))
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setLoading(false)
    }
  }, [toast])

  useEffect(() => { load() }, [load])

  const run = async (fn, after) => {
    setBusy(true)
    try {
      await fn()
      setModal(null)
      if (after) after()
      load()
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setBusy(false)
    }
  }

  const openCreate = () => {
    setName(''); setImage(''); setCpu('0.5'); setMem('128'); setPolicy(POLICIES[0]); setRegistry(null); setMounts([]); setModal('create')
    Promise.all([api.getVolumes().catch(() => ({})), api.getShares().catch(() => ({}))]).then(([v, s]) => setSources(mountOptions(v.items, s.items)))
  }
  const openEdit = () => { setName(one.name); setCpu(String(one.cpu)); setMem(String(one.memory_mb)); setPolicy(policyOf(one.restart_policy)); setModal('edit') }
  const openDelete = () => { setForce(false); setModal('delete') }
  const settings = { name, cpu: Number(cpu), memory_mb: Number(mem), restart_policy: policy.value }

  const showLogs = async () => {
    try { setLogs((await api.getContainerLogs(one.id)).logs || '(no output yet)'); setModal('logs') } catch (e) { toast(e.message, 'error') }
  }

  if (loading && !items.length) return <PageLoading text="Loading containers" />

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(items.length, selected.length)}
          description="Single containers with their own address on a tenant network. Security groups apply as for instances."
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh" />
              <Button onClick={() => setModal('registries')}>Registries</Button>
              <Button disabled={!one} onClick={showLogs}>Logs</Button>
              <Button disabled={!one || one.status !== 'running'} onClick={() => setModal('shell')}>Shell</Button>
              <Button disabled={!one || one.status === 'running'} onClick={() => run(() => api.containerAction(one.id, 'start'))}>Start</Button>
              <Button disabled={!one || one.status !== 'running'} onClick={() => run(() => api.containerAction(one.id, 'stop'))}>Stop</Button>
              <Button disabled={!one} onClick={() => run(() => api.containerAction(one.id, 'restart'))}>Restart</Button>
              <Button disabled={!one || one.status === 'deleting'} onClick={openEdit}>Edit</Button>
              <Button disabled={!selected.length} onClick={openDelete}>Delete</Button>
              <Button variant="primary" onClick={openCreate}>Create container</Button>
            </SpaceBetween>
          }
        >
          Containers
        </Header>
      }
    >
      <Table
        variant="container"
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy="id"
        columnDefinitions={[
          { id: 'name', header: 'Name', cell: i => i.name, sortingField: 'name' },
          { id: 'image', header: 'Image', cell: i => i.image },
          { id: 'ip', header: 'IP address', cell: i => i.ip },
          { id: 'status', header: 'Status', cell: i => <StatusIndicator type={stateType(i.status)}>{i.status}</StatusIndicator> },
          { id: 'error', header: 'Error', cell: i => i.error || '-' },
          { id: 'size', header: 'CPU / memory', cell: i => `${i.cpu} / ${i.memory_mb} MB` },
          { id: 'policy', header: 'Restart', cell: i => policyOf(i.restart_policy).label },
          { id: 'mounts', header: 'Mounts', cell: i => mountsText(i.mounts) },
          { id: 'host', header: 'Host', cell: i => i.host },
        ]}
        items={items}
        loading={loading}
        empty={<TableEmpty title="No containers" description="Create a container from a registry image." />}
      />
      {(modal === 'create' || modal === 'edit') && (
        <Modal visible onDismiss={() => setModal(null)} header={modal === 'edit' ? `Edit ${one?.name}` : 'Create container'}
          footer={<SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setModal(null)}>Cancel</Button>
            {modal === 'edit' && <Button variant="primary" loading={busy} disabled={!name || !one} onClick={() => run(() => api.updateContainer(one.id, settings), () => setSelected([]))}>Save</Button>}
            {modal === 'create' && <Button variant="primary" loading={busy} disabled={!name || !image || !net || mounts.some(m => !m.source || !m.path)}
              onClick={() => run(() => api.createContainer({ ...settings, image, network_id: net.value, ...(registry?.value ? { registry: registry.value } : {}), ...mountsBody(mounts) }))}>Create</Button>}
          </SpaceBetween>}>
          <SpaceBetween size="m">
            <FormField label="Name"><Input value={name} onChange={({ detail }) => setName(detail.value)} /></FormField>
            {modal === 'create' && <FormField label="Image" description="For example nginx:1.27. The node pulls it from the registry.">
              <Input value={image} onChange={({ detail }) => setImage(detail.value)} />
            </FormField>}
            {modal === 'create' && registries.length > 0 && <FormField label="Registry login" description="For a private image. It has to be a login at the registry in the name of the image.">
              <Select selectedOption={registry} onChange={({ detail }) => setRegistry(detail.selectedOption)} placeholder="None"
                options={[{ value: '', label: 'None' }, ...registries.map(r => ({ value: r.id, label: r.name, description: r.domain }))]} />
            </FormField>}
            {modal === 'create' && <FormField label="Network">
              <Select selectedOption={net} onChange={({ detail }) => setNet(detail.selectedOption)}
                options={networks.map(n => ({ value: n.id, label: n.name }))} placeholder="Choose a network" />
            </FormField>}
            <FormField label="CPU" constraintText="0.1 to 4"><Input type="number" value={cpu} onChange={({ detail }) => setCpu(detail.value)} /></FormField>
            <FormField label="Memory (MB)" constraintText="64 to 4096"><Input type="number" value={mem} onChange={({ detail }) => setMem(detail.value)} /></FormField>
            <FormField label="Restart policy">
              <Select selectedOption={policy} onChange={({ detail }) => setPolicy(detail.selectedOption)} options={POLICIES} />
            </FormField>
            {modal === 'create' && <FormField label="Volumes and shares" description="They keep their data when the container is deleted.">
              <AttributeEditor
                items={mounts}
                addButtonText="Add a mount"
                removeButtonText="Remove"
                disableAddButton={mounts.length >= 8}
                onAddButtonClick={() => setMounts([...mounts, { source: null, path: '', readOnly: false }])}
                onRemoveButtonClick={({ detail }) => setMounts(mounts.filter((_, n) => n !== detail.itemIndex))}
                definition={[
                  { label: 'Volume or share', control: (m, i) => <Select selectedOption={m.source} options={sources} placeholder="Choose" empty="No volumes or NFS shares"
                    onChange={({ detail }) => setMounts(mounts.map((x, n) => (n === i ? { ...x, source: detail.selectedOption } : x)))} /> },
                  { label: 'Path', control: (m, i) => <Input value={m.path} placeholder="/data"
                    onChange={({ detail }) => setMounts(mounts.map((x, n) => (n === i ? { ...x, path: detail.value } : x)))} /> },
                  { label: 'Access', control: (m, i) => <Checkbox checked={m.readOnly}
                    onChange={({ detail }) => setMounts(mounts.map((x, n) => (n === i ? { ...x, readOnly: detail.checked } : x)))}>Read-only</Checkbox> },
                ]}
              />
            </FormField>}
            {modal === 'edit' && <Box color="text-body-secondary">CPU and memory change while the container runs.</Box>}
          </SpaceBetween>
        </Modal>
      )}
      {modal === 'logs' && one && (
        <Modal visible size="large" onDismiss={() => setModal(null)} header={`Logs: ${one.name}`}>
          <Box variant="code"><pre style={{ whiteSpace: 'pre-wrap', margin: 0 }}>{logs}</pre></Box>
        </Modal>
      )}
      {modal === 'shell' && one && <ContainerTerminal container={one} onDismiss={() => setModal(null)} />}
      {modal === 'registries' && <RegistriesModal items={registries} reload={load} onDismiss={() => setModal(null)} />}
      {modal === 'delete' && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete container"
          loading={busy}
          onDismiss={() => setModal(null)}
          onConfirm={() => run(async () => { for (const s of selected) await api.deleteContainer(s.id, force) }, () => setSelected([]))}
        >
          {selected.some(s => s.status === 'unknown' || s.status === 'deleting') && (
            <SpaceBetween size="s">
              <Alert type="warning">The node of a container with the status unknown does not answer. Without force the container goes when the node is back.</Alert>
              <Checkbox checked={force} onChange={({ detail }) => setForce(detail.checked)} description="Possible when the node has been away for 5 minutes. If it comes back, it stops the container and keeps its data.">Force</Checkbox>
            </SpaceBetween>
          )}
        </DeleteModal>
      )}
    </ContentLayout>
  )
}