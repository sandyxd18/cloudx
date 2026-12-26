import { useEffect, useState, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Link from '@cloudscape-design/components/link'
import Modal from '@cloudscape-design/components/modal'
import Pagination from '@cloudscape-design/components/pagination'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Alert from '@cloudscape-design/components/alert'
import RadioGroup from '@cloudscape-design/components/radio-group'
import Select from '@cloudscape-design/components/select'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import useEventStream from '../hooks/useEventStream.js'
import { ResourceStatus, BoolStatus, TableEmpty, TableNoMatch, shortId, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

const PAGE_SIZE = 15

// ── Extend volume ────────────────────────────────────────────────────────────
function ExtendModal({ volume, onDismiss, onExtend }) {
  const current = volume.size_gb || volume.size || 0
  const [size, setSize] = useState(String(current + 10))
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    const next = Number(size)
    if (!next || next <= current) { setError(`New size must be greater than ${current} GiB.`); return }
    setLoading(true); setError('')
    try { await onExtend(volume.id, next); onDismiss() }
    catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={`Extend volume — ${volume.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="vol-extend-submit">Extend volume</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <Alert type="info">Current size: <b>{current} GiB</b>. Volumes can only be grown, never shrunk.</Alert>
          <FormField label="New size (GiB)">
            <Input value={size} onChange={({ detail }) => setSize(detail.value)} type="number" inputMode="numeric" controlId="vol-extend-size" />
          </FormField>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

// ── Retype volume ────────────────────────────────────────────────────────────
function RetypeModal({ volume, onDismiss, onRetype }) {
  const [types, setTypes] = useState([])
  const [type, setType] = useState(null)
  const [encryption, setEncryption] = useState('keep')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const encrypted = !!volume.encrypted

  useEffect(() => {
    api.getVolumeTypes()
      .then(d => setTypes((d.items || d || []).filter(t => !volume.backend || t.backend === volume.backend)))
      .catch(e => setError(e.message))
  }, [volume.backend])

  const submit = async () => {
    if (!type) { setError('Choose a volume type.'); return }
    const body = { new_type: type.value }
    if (encryption !== 'keep') body.encrypted = encryption === 'encrypt'
    setLoading(true); setError('')
    try { await onRetype(volume.id, body); onDismiss() }
    catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={`Change type — ${volume.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="vol-retype-submit">Change type</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label="New volume type" description="Types of the volume's backend only; moving to another backend is a migration.">
            <Select
              selectedOption={type}
              onChange={({ detail }) => setType(detail.selectedOption)}
              options={types.map(t => ({ value: t.name, label: t.name, description: `${t.disk_type} · ${String(t.backend || '').toUpperCase()}` }))}
              placeholder="Choose a type"
              empty="No volume types for this backend"
              controlId="vol-retype-type"
            />
          </FormField>
          <FormField
            label="Encryption"
            description="Encrypting or decrypting copies the volume into a new one: it must be detached and have no snapshots."
          >
            <RadioGroup
              value={encryption}
              onChange={({ detail }) => setEncryption(detail.value)}
              items={[
                { value: 'keep', label: encrypted ? 'Keep it encrypted' : 'Keep it unencrypted' },
                encrypted
                  ? { value: 'decrypt', label: 'Decrypt the volume' }
                  : { value: 'encrypt', label: 'Encrypt the volume (LUKS, key in key-manager)' },
              ]}
            />
          </FormField>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

// ── Replication ──────────────────────────────────────────────────────────────
function ReplicationModal({ volume, onDismiss, onEnable }) {
  const [types, setTypes] = useState([])
  const [type, setType] = useState(null)
  const [nodes, setNodes] = useState([])
  const [node, setNode] = useState('')
  const [interval, setIntervalMin] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    api.getVolumeTypes()
      .then(d => {
        const all = (d.items || d || []).filter(t => ['lvm', 'ceph', 'nfs'].includes(t.backend))
        setTypes(all)
        const own = all.find(t => t.name === (volume.type || volume.volume_type))
        if (own) setType({ value: own.name, label: own.name, backend: own.backend })
      })
      .catch(e => setError(e.message))
    api.getStoragePools()   // node names are listed for admins; others type the node
      .then(d => setNodes((d.pools || []).map(p => p.capabilities?.host).filter(h => h && h !== volume.host)))
      .catch(() => setNodes([]))
  }, [volume.type, volume.volume_type, volume.host])

  const lvm = type?.backend === 'lvm'
  const submit = async () => {
    if (!type) { setError('Choose the volume type of the replica.'); return }
    if (lvm && !node.trim()) { setError('An LVM replica needs the storage node it goes to.'); return }
    const body = { target_type: type.value }
    if (lvm) body.target = node.trim()
    if (interval) body.interval = Number(interval)
    setLoading(true); setError('')
    try { await onEnable(volume.id, body); onDismiss() }
    catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={`Enable replication — ${volume.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="vol-replication-submit">Enable replication</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label="Replica volume type" description="Where the replica is kept. A failover moves the volume to this backend and type.">
            <Select
              selectedOption={type}
              onChange={({ detail }) => setType(detail.selectedOption)}
              options={types.map(t => ({ value: t.name, label: t.name, backend: t.backend, description: String(t.backend || '').toUpperCase() }))}
              placeholder="Choose a type"
              controlId="vol-replication-type"
            />
          </FormField>
          {lvm && (
            <FormField label="Storage node" description="The LVM node that keeps the replica; not the volume's own node.">
              {nodes.length
                ? <Select
                    selectedOption={node ? { value: node, label: node } : null}
                    onChange={({ detail }) => setNode(detail.selectedOption.value)}
                    options={nodes.map(h => ({ value: h, label: h }))}
                    placeholder="Choose a node"
                    controlId="vol-replication-node"
                  />
                : <Input value={node} onChange={({ detail }) => setNode(detail.value)} placeholder="node name" controlId="vol-replication-node" />}
            </FormField>
          )}
          <FormField label="Sync every (minutes)" description="Leave empty to sync by hand. 5 minutes or more.">
            <Input type="number" value={interval} onChange={({ detail }) => setIntervalMin(detail.value)} placeholder="e.g. 15" controlId="vol-replication-interval" />
          </FormField>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

function FailoverModal({ volume, onDismiss, onFailover }) {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const failed = volume.replication_status === 'error'
  const submit = async () => {
    setLoading(true); setError('')
    try { await onFailover(volume.id, failed); onDismiss() }
    catch (e) { setError(e.message) } finally { setLoading(false) }
  }
  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={`Fail over to the replica — ${volume.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="vol-failover-submit">Fail over</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <Box>
          The replica ({volume.replication_target_type}{volume.replication_target ? ` on ${volume.replication_target}` : ''}) becomes
          the volume. The current copy stays where it is; remove it yourself once it is not needed.
        </Box>
        {failed && <Alert type="warning">The last sync failed. The replica goes back to the last good sync first.</Alert>}
      </SpaceBetween>
    </Modal>
  )
}

// ── Migrate to another backend ───────────────────────────────────────────────
const BACKENDS = [
  { value: 'lvm', label: 'LVM' },
  { value: 'ceph', label: 'Ceph' },
  { value: 'nfs', label: 'NFS' },
]

function MigrateModal({ volume, onDismiss, onMigrate }) {
  const choices = BACKENDS.filter(b => b.value !== volume.backend)
  const [backend, setBackend] = useState(choices[0].value)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const online = volume.status === 'in-use'
  const submit = async () => {
    setLoading(true); setError('')
    try { await onMigrate(volume.id, backend); onDismiss() }
    catch (e) { setError(e.message) } finally { setLoading(false) }
  }
  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={`Migrate volume — ${volume.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="vol-migrate-submit">Migrate</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <FormField label="Target backend" description={`The volume is on ${String(volume.backend || 'lvm').toUpperCase()} now.`}>
          <RadioGroup value={backend} onChange={({ detail }) => setBackend(detail.value)} items={choices} />
        </FormField>
        <Box>
          {online
            ? 'The volume is attached to a running server: it is copied while the guest keeps running, then the guest switches to the copy.'
            : 'The volume is detached: it is copied to the new backend, then the old copy is deleted. It stays migrating until the copy is done.'}
          {volume.encrypted ? ' It stays encrypted with the same key.' : ''}
        </Box>
        <Box variant="small">A migration can be cancelled until its copy is done; the volume then stays where it was.</Box>
      </SpaceBetween>
    </Modal>
  )
}

// ── Page ─────────────────────────────────────────────────────────────────────
export default function VolumesPage() {
  const navigate = useNavigate()
  const toast = useToast()
  const [volumes, setVolumes] = useState([])
  const [loading, setLoading] = useState(true)
  const [filter, setFilter]   = useState('')
  const [page, setPage]       = useState(1)
  const [selected, setSelected] = useState([])
  const [extendVol, setExtendVol]   = useState(null)
  const [retypeVol, setRetypeVol]   = useState(null)
  const [replicateVol, setReplicateVol] = useState(null)
  const [failoverVol, setFailoverVol] = useState(null)
  const [migrateVol, setMigrateVol] = useState(null)
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    api.getVolumes()
      .then(r => setVolumes(r?.items || []))
      .catch(e => toast(e.message, 'error'))
      .finally(() => setLoading(false))
  }, [toast])

  useEffect(() => { load() }, [load])

  const { lastEvent } = useEventStream()
  useEffect(() => {
    if (lastEvent?.type?.startsWith('volume.')) load()
  }, [lastEvent, load])

  // the selected row as last loaded: the table keeps the object picked, whose status may be old by now
  const one = selected.length === 1 ? (volumes.find(v => v.id === selected[0].id) || selected[0]) : null

  const deleteSelected = async () => {
    if (!selected.length) return
    setDeleting(true)
    for (const v of selected) {
      try { await api.deleteVolume(v.id) } catch { /* continue */ }
    }
    setDeleting(false)
    setDeleteModal(false)
    setSelected([])
    toast(`${selected.length} volume(s) queued for deletion`, 'success')
    load()
  }

  const detach = async (volume) => {
    try { await api.detachVolume(volume.id); toast('Volume detach started', 'success'); load() }
    catch (e) { toast(e.message, 'error') }
  }

  const backup = async (volume) => {
    try {
      await api.createVolumeBackup(volume.id, { name: `backup-${volume.name}` })
      toast('Volume backup started — uploading to object storage', 'success')
    } catch (e) { toast(e.message, 'error') }
  }

  const replicaAction = async (fn, text) => {
    try { await fn(); toast(text, 'success'); load() }
    catch (e) { toast(e.message, 'error') }
  }
  const replicated = one && one.replication_status && !['disabled', 'failed-over'].includes(one.replication_status)

  const q = filter.trim().toLowerCase()
  const filtered = q
    ? volumes.filter(v =>
        v.name?.toLowerCase().includes(q) ||
        v.status?.toLowerCase().includes(q) ||
        (v.type || v.volume_type)?.toLowerCase().includes(q))
    : volumes
  const pageItems = filtered.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)

  const totalGB = volumes.reduce((a, v) => a + (v.size_gb || v.size || 0), 0)

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(volumes.length, selected.length)}
          description={`Persistent block storage — ${totalGB} GiB provisioned across LVM, Ceph and NFS backends`}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh volumes" />
              <ButtonDropdown
                disabled={!selected.length}
                items={[
                  { id: 'extend',   text: 'Extend volume',   disabled: !one },
                  { id: 'retype',   text: 'Change type or encryption', disabled: !one },
                  { id: 'snapshot', text: 'Create snapshot', disabled: !one },
                  { id: 'backup',   text: 'Back up to object storage', disabled: !one },
                  { id: 'bootable', text: one?.bootable ? 'Mark not bootable' : 'Mark bootable', disabled: !one || !['available', 'in-use'].includes(one.status) },
                  { id: 'detach',   text: 'Detach volume',   disabled: !one || one.status !== 'in-use' },
                  { id: 'migrate',  text: 'Migrate to another backend', disabled: !one || !['available', 'in-use'].includes(one.status) },
                  { id: 'cancel-migration', text: 'Cancel migration', disabled: !one || one.status !== 'migrating' },
                  { id: 'replicate', text: 'Enable replication', disabled: !one || !!replicated },
                  { id: 'sync',      text: 'Sync replica', disabled: !replicated || one.replication_status === 'replicating' },
                  { id: 'failover',  text: 'Fail over to replica', disabled: !replicated || one.status !== 'available' },
                  { id: 'unreplicate', text: 'Disable replication', disabled: !replicated },
                  { id: 'delete',   text: 'Delete volume' },
                ]}
                onItemClick={({ detail }) => {
                  if (detail.id === 'delete') setDeleteModal(true)
                  else if (!one) return
                  else if (detail.id === 'extend') setExtendVol(one)
                  else if (detail.id === 'retype') setRetypeVol(one)
                  else if (detail.id === 'snapshot') navigate(`/snapshots/create?volume=${one.id}`)
                  else if (detail.id === 'backup') backup(one)
                  else if (detail.id === 'bootable') replicaAction(() => api.setVolumeBootable(one.id, !one.bootable),
                    one.bootable ? `${one.name} is no longer bootable` : `${one.name} is bootable`)
                  else if (detail.id === 'detach') detach(one)
                  else if (detail.id === 'migrate') setMigrateVol(one)
                  else if (detail.id === 'cancel-migration') replicaAction(() => api.cancelVolumeMigration(one.id),
                    'Cancel requested; the volume stays where it was once the copy has stopped')
                  else if (detail.id === 'replicate') setReplicateVol(one)
                  else if (detail.id === 'sync') replicaAction(() => api.syncReplication(one.id), 'Replica sync started')
                  else if (detail.id === 'failover') setFailoverVol(one)
                  else if (detail.id === 'unreplicate') replicaAction(() => api.disableReplication(one.id), 'Replication disabled; the replica is being removed')
                }}
              >
                Actions
              </ButtonDropdown>
              <Button variant="primary" onClick={() => navigate('/volumes/create')} data-testid="create-volume-btn">Create volume</Button>
            </SpaceBetween>
          }
        >
          Volumes
        </Header>
      }
    >
      <Table
        variant="full-page"
        stickyHeader
        loading={loading}
        loadingText="Loading volumes"
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        items={pageItems}
        trackBy="id"
        columnDefinitions={[
          {
            id: 'name',
            header: 'Volume name',
            cell: item => (
              <SpaceBetween size="xxxs">
                <Link href={`/volumes/${item.id}`} onFollow={(e) => { e.preventDefault(); navigate(`/volumes/${item.id}`) }}>
                  {item.name || '—'}
                </Link>
                <Box variant="small" color="text-body-secondary">{shortId(item.id, 16)}</Box>
              </SpaceBetween>
            ),
            isRowHeader: true,
            sortingField: 'name',
          },
          { id: 'status', header: 'Volume state', cell: item => <ResourceStatus status={item.status} />, sortingField: 'status' },
          { id: 'size', header: 'Size', cell: item => `${item.size_gb || item.size || 0} GiB`, sortingField: 'size_gb' },
          { id: 'type', header: 'Volume type', cell: item => item.type || item.volume_type || item.backend || '—' },
          { id: 'backend', header: 'Backend', cell: item => String(item.backend || '—').toUpperCase() },
          {
            id: 'attached',
            header: 'Attached to',
            cell: item => item.attached_to_server_id
              ? <Link href={`/servers/${item.attached_to_server_id}`} onFollow={(e) => { e.preventDefault(); navigate(`/servers/${item.attached_to_server_id}`) }}>
                  {shortId(item.attached_to_server_id, 12)}
                </Link>
              : item.attached_to_container_id ? `container ${shortId(item.attached_to_container_id, 12)}` : '—',
          },
          { id: 'device', header: 'Device', cell: item => item.target_device ? `/dev/${item.target_device}` : '—' },
          { id: 'bootable', header: 'Bootable', cell: item => <BoolStatus value={item.bootable} /> },
          { id: 'encrypted', header: 'Encrypted', cell: item => <BoolStatus value={item.encrypted} /> },
          { id: 'multiattach', header: 'Multi-attach', cell: item => <BoolStatus value={item.multiattach} /> },
          { id: 'replication', header: 'Replication', cell: item => item.replication_status && item.replication_status !== 'disabled'
              ? <ResourceStatus status={item.replication_status} /> : '—' },
          { id: 'az', header: 'Availability zone', cell: item => item.availability_zone || 'default' },
        ]}
        filter={
          <TextFilter
            filteringText={filter}
            filteringPlaceholder="Find volumes"
            filteringAriaLabel="Filter volumes"
            countText={`${filtered.length} matches`}
            onChange={({ detail }) => { setFilter(detail.filteringText); setPage(1) }}
          />
        }
        pagination={
          <Pagination
            currentPageIndex={page}
            pagesCount={Math.max(1, Math.ceil(filtered.length / PAGE_SIZE))}
            onChange={({ detail }) => setPage(detail.currentPageIndex)}
          />
        }
        empty={
          filter
            ? <TableNoMatch onClear={() => setFilter('')} />
            : <TableEmpty
                title="No volumes"
                description="Create a volume to provision persistent block storage."
                action={<Button variant="primary" onClick={() => navigate('/volumes/create')}>Create volume</Button>}
              />
        }
      />

      {extendVol && (
        <ExtendModal
          volume={extendVol}
          onDismiss={() => setExtendVol(null)}
          onExtend={async (id, size) => { await api.extendVolume(id, { new_size_gb: size }); toast('Volume extend started', 'success'); load() }}
        />
      )}
      {retypeVol && (
        <RetypeModal
          volume={retypeVol}
          onDismiss={() => setRetypeVol(null)}
          onRetype={async (id, body) => { await api.retypeVolume(id, body); toast('Volume type change started', 'success'); load() }}
        />
      )}
      {replicateVol && (
        <ReplicationModal
          volume={replicateVol}
          onDismiss={() => setReplicateVol(null)}
          onEnable={async (id, body) => { await api.enableReplication(id, body); toast('Replication enabled — first sync started', 'success'); load() }}
        />
      )}
      {failoverVol && (
        <FailoverModal
          volume={failoverVol}
          onDismiss={() => setFailoverVol(null)}
          onFailover={async (id, force) => { await api.failoverVolume(id, force); toast('Failover started', 'success'); load() }}
        />
      )}
      {migrateVol && (
        <MigrateModal
          volume={migrateVol}
          onDismiss={() => setMigrateVol(null)}
          onMigrate={async (id, backend) => { await api.migrateVolume(id, backend); toast('Volume migration started', 'success'); load() }}
        />
      )}
      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete Volume"
          loading={deleting}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
