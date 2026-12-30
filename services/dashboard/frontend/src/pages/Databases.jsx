import { useEffect, useState, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Link from '@cloudscape-design/components/link'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { imageOptions } from '../utils/images.js'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { PageLoading, TableEmpty, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import DatabaseHealth from '../components/databases/DatabaseHealth.jsx'
import PasswordModal from '../components/databases/PasswordModal.jsx'
import RestoreToTime from '../components/databases/RestoreToTime.jsx'

const stateType = s => (s === 'active' ? 'success' : s === 'error' ? 'error' : s === 'stopped' ? 'stopped' : 'pending')
const opt = v => ({ value: v, label: v })
const ENGINES = ['postgresql', 'mariadb'].map(opt)
const BACKENDS = ['vm', 'container'].map(opt)
const STORAGES = ['local', 'block', 'file'].map(opt)

export default function DatabasesPage() {
  const toast = useToast()
  const navigate = useNavigate()
  const [loading, setLoading] = useState(true)
  const [items, setItems] = useState([])
  const [backups, setBackups] = useState([])
  const [selB, setSelB] = useState([])
  const [networks, setNetworks] = useState([])
  const [images, setImages] = useState([])
  const [flavors, setFlavors] = useState([])
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null) // 'create' | 'delete'
  const [busy, setBusy] = useState(false)
  const [secret, setSecret] = useState(null)
  const [name, setName] = useState('')
  const [engine, setEngine] = useState(ENGINES[0])
  const [backend, setBackend] = useState(BACKENDS[0])
  const [storage, setStorage] = useState(STORAGES[0])
  const [size, setSize] = useState('5')
  const [net, setNet] = useState(null)
  const [image, setImage] = useState(null)
  const [flavor, setFlavor] = useState(null)

  const one = selected.length === 1 ? selected[0] : null
  const vm = backend.value === 'vm'

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [d, n, i, f, b] = await Promise.all([api.getDatabases(), api.getNetworks(), api.getImages(), api.getFlavors(), api.getDatabaseBackups()])
      setItems(d.items || [])
      setBackups(b.items || [])
      setNetworks((n.networks || n.items || n || []).filter(x => !x.external))
      setImages(i.images || i.items || i || [])
      setFlavors(f.flavors || f.items || f || [])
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

  const oneB = selB.length === 1 ? selB[0] : null
  const backupOk = one && one.status === 'active' && one.backend === 'vm' && one.storage === 'block' && !one.primary_id
  const restore = () => run(async () => { setSecret(await api.restoreDatabaseBackup(oneB.id, { name, network_id: net.value, image: image.value, flavor: flavor.value })) }, () => { setName(''); setSelB([]) })

  const create = () => {
    const body = { name, engine: engine.value, backend: backend.value, network_id: net.value, storage: vm ? storage.value : 'local' }
    if (vm) { body.image = image.value; body.flavor = flavor.value }
    if (vm && body.storage !== 'local') body.size_gb = Number(size)
    return run(async () => { setSecret(await api.createDatabase(body)) }, () => setName(''))
  }

  if (loading && !items.length) return <PageLoading text="Loading databases" />

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(items.length, selected.length)}
          description="PostgreSQL and MariaDB on a VM or in a container. Reachable only from the allowed network."
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh" />
              <Button disabled={!one || one.status !== 'stopped'} onClick={() => run(() => api.databaseAction(one.id, 'start'))}>Start</Button>
              <Button disabled={!one || one.status !== 'active'} onClick={() => run(() => api.databaseAction(one.id, 'stop'))}>Stop</Button>
              <Button disabled={!backupOk} onClick={() => run(() => api.createDatabaseBackup(one.id, `${one.name}-backup`))}>Backup</Button>
              <Button disabled={!selected.length} onClick={() => setModal('delete')}>Delete</Button>
              <Button variant="primary" onClick={() => setModal('create')}>Create database</Button>
            </SpaceBetween>
          }
        >
          Databases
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
          { id: 'name', header: 'Name', cell: i => <Link href={`/databases/${i.id}`} onFollow={e => { e.preventDefault(); navigate(`/databases/${i.id}`) }}>{i.name}</Link>, sortingField: 'name', isRowHeader: true },
          { id: 'engine', header: 'Engine', cell: i => i.engine },
          { id: 'role', header: 'Role', cell: i => i.role || '-' },
          { id: 'backend', header: 'Backend', cell: i => `${i.backend} / ${i.storage}` },
          { id: 'endpoint', header: 'Endpoint', cell: i => (i.host ? `${i.host}:${i.port}` : '-') },
          { id: 'status', header: 'Status', cell: i => <StatusIndicator type={stateType(i.status)}>{i.status}</StatusIndicator> },
          { id: 'health', header: 'Database', cell: i => <DatabaseHealth instance={i} /> },
          { id: 'error', header: 'Error', cell: i => i.error || '-' },
        ]}
        items={items}
        loading={loading}
        empty={<TableEmpty title="No databases" description="Create a PostgreSQL or MariaDB instance." />}
      />
      <Table
        variant="container"
        header={<Header variant="h2" counter={`(${backups.length})`}
          actions={<SpaceBetween direction="horizontal" size="xs">
            <Button disabled={!oneB || oneB.status !== 'available'} onClick={() => setModal('restore')}>Restore</Button>
            <Button disabled={!oneB?.pitr || !oneB.instance_id} onClick={() => setModal('time')}>Restore to a time</Button>
            <Button disabled={!oneB} onClick={() => run(() => api.deleteDatabaseBackup(oneB.id), () => setSelB([]))}>Delete backup</Button>
          </SpaceBetween>}>Backups</Header>}
        selectionType="single"
        selectedItems={selB}
        onSelectionChange={({ detail }) => setSelB(detail.selectedItems)}
        trackBy="id"
        columnDefinitions={[
          { id: 'name', header: 'Name', cell: b => b.name },
          { id: 'engine', header: 'Engine', cell: b => b.engine },
          { id: 'size', header: 'Size (GB)', cell: b => b.size_gb },
          { id: 'status', header: 'Status', cell: b => <StatusIndicator type={b.status === 'available' ? 'success' : b.status === 'error' ? 'error' : 'pending'}>{b.status}</StatusIndicator> },
          { id: 'error', header: 'Error', cell: b => b.error || '-' },
        ]}
        items={backups}
        empty={<TableEmpty title="No backups" description="Select an active VM database with block storage and choose Backup." />}
      />
      {modal === 'time' && oneB && <RestoreToTime id={oneB.instance_id} onDismiss={() => setModal(null)} onDone={r => { setModal(null); setSecret(r); load() }} />}
      {modal === 'restore' && (
        <Modal visible onDismiss={() => setModal(null)} header="Restore backup as a new database"
          footer={<SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setModal(null)}>Cancel</Button>
            <Button variant="primary" loading={busy} disabled={!name || !net || !image || !flavor} onClick={restore}>Restore</Button>
          </SpaceBetween>}>
          <SpaceBetween size="m">
            <Alert type="info">Use the same Ubuntu image as the original so the engine version matches.</Alert>
            <FormField label="New name"><Input value={name} onChange={({ detail }) => setName(detail.value)} /></FormField>
            <FormField label="Network">
              <Select selectedOption={net} onChange={({ detail }) => setNet(detail.selectedOption)}
                options={networks.map(n => ({ value: n.id, label: n.name }))} placeholder="Choose a network" />
            </FormField>
            <FormField label="Image">
              <Select selectedOption={image} onChange={({ detail }) => setImage(detail.selectedOption)}
                options={imageOptions(images)} placeholder="Choose an image" />
            </FormField>
            <FormField label="Flavor">
              <Select selectedOption={flavor} onChange={({ detail }) => setFlavor(detail.selectedOption)}
                options={flavors.map(n => ({ value: n.name, label: n.name }))} placeholder="Choose a flavor" />
            </FormField>
          </SpaceBetween>
        </Modal>
      )}
      {modal === 'create' && (
        <Modal visible onDismiss={() => setModal(null)} header="Create database"
          footer={<SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setModal(null)}>Cancel</Button>
            <Button variant="primary" loading={busy} disabled={!name || !net || (vm && (!image || !flavor))} onClick={create}>Create</Button>
          </SpaceBetween>}>
          <SpaceBetween size="m">
            <FormField label="Name"><Input value={name} onChange={({ detail }) => setName(detail.value)} /></FormField>
            <FormField label="Engine"><Select selectedOption={engine} onChange={({ detail }) => setEngine(detail.selectedOption)} options={ENGINES} /></FormField>
            <FormField label="Backend" description="A container supports local storage only.">
              <Select selectedOption={backend} onChange={({ detail }) => setBackend(detail.selectedOption)} options={BACKENDS} />
            </FormField>
            <FormField label="Network">
              <Select selectedOption={net} onChange={({ detail }) => setNet(detail.selectedOption)}
                options={networks.map(n => ({ value: n.id, label: n.name }))} placeholder="Choose a network" />
            </FormField>
            {vm && (
              <>
                <FormField label="Image" description="An Ubuntu cloud image. One made by scripts/build-db-image.sh is ready sooner.">
                  <Select selectedOption={image} onChange={({ detail }) => setImage(detail.selectedOption)}
                    options={imageOptions(images)} placeholder="Choose an image" />
                </FormField>
                <FormField label="Flavor">
                  <Select selectedOption={flavor} onChange={({ detail }) => setFlavor(detail.selectedOption)}
                    options={flavors.map(n => ({ value: n.name, label: n.name }))} placeholder="Choose a flavor" />
                </FormField>
                <FormField label="Storage" description="NFS is not recommended for databases; prefer block.">
                  <Select selectedOption={storage} onChange={({ detail }) => setStorage(detail.selectedOption)} options={STORAGES} />
                </FormField>
                {storage.value !== 'local' && (
                  <FormField label="Size (GB)"><Input type="number" value={size} onChange={({ detail }) => setSize(detail.value)} /></FormField>
                )}
              </>
            )}
          </SpaceBetween>
        </Modal>
      )}
      {secret && (
        <PasswordModal user={secret.admin_user} password={secret.password} onDismiss={() => setSecret(null)} />
      )}
      {modal === 'delete' && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete database"
          loading={busy}
          onDismiss={() => setModal(null)}
          onConfirm={() => run(async () => { for (const s of selected) await api.deleteDatabase(s.id) }, () => setSelected([]))}
        />
      )}
    </ContentLayout>
  )
}
