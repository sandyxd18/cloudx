// Volume groups: volumes snapshotted together (a volume is in one group at most), and their group snapshots. A group made
// from a group snapshot gets new volumes restored from it; a group made from another group gets clones of its volumes.
import { useEffect, useState, useCallback } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import Checkbox from '@cloudscape-design/components/checkbox'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Multiselect from '@cloudscape-design/components/multiselect'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { ResourceStatus, TableEmpty, counterText, fmtDate, shortId } from '../components/common.jsx'

const MEMBER_OK = ['available', 'in-use']

function Dialog({ header, submitText, loading, onDismiss, onSubmit, error, testid, children, danger }) {
  return (
    <Modal visible onDismiss={onDismiss} header={header}
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={onDismiss}>Cancel</Button>
        <Button variant="primary" loading={loading} onClick={onSubmit} data-testid={testid}>{submitText}</Button>
      </SpaceBetween></Box>}>
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          {danger && <Alert type="warning" statusIconAriaLabel="Warning">{danger}</Alert>}
          {children}
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

// Run `fn`, report its error in the dialog, else close it and reload.
function useSubmit(onDismiss, onDone) {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const run = async (fn) => {
    setLoading(true); setError('')
    try { await fn(); onDone(); onDismiss() } catch (e) { setError(e.message) } finally { setLoading(false) }
  }
  return { loading, error, setError, run }
}

const volumeOption = v => ({ value: v.id, label: v.name || shortId(v.id), description: `${v.type || 'no type'} · ${v.size} GB · ${v.status}` })

function CreateGroupModal({ volumes, onDismiss, onDone }) {
  const toast = useToast()
  const { loading, error, setError, run } = useSubmit(onDismiss, onDone)
  const [name, setName] = useState('')
  const [groupTypes, setGroupTypes] = useState([])
  const [volumeTypes, setVolumeTypes] = useState([])
  const [groupType, setGroupType] = useState(null)
  const [types, setTypes] = useState([])
  const [members, setMembers] = useState([])

  useEffect(() => {
    api.getGroupTypes().then(r => {
      const list = (r?.group_types || []).map(t => ({ value: t.name, label: t.name, description: t.consistent_snapshot ? 'Consistent snapshots' : undefined }))
      setGroupTypes(list)
      setGroupType(list.find(o => o.value === 'default') || list[0] || null)
    }).catch(e => setError(e.message))
    api.getVolumeTypes().then(r => setVolumeTypes((r?.items || r || []).map(t => ({ value: t.name, label: t.name, description: t.backend }))))
      .catch(e => setError(e.message))
  }, [setError])

  const allowed = types.map(o => o.value)
  const candidates = volumes.filter(v => !v.group_id && MEMBER_OK.includes(v.status) && (!v.type || allowed.includes(v.type))).map(volumeOption)

  const submit = () => {
    if (!name.trim()) { setError('Name is required.'); return }
    if (!types.length) { setError('Choose at least one volume type the group allows.'); return }
    run(async () => {
      await api.createVolumeGroup({ name: name.trim(), group_type: groupType?.value, volume_types: allowed, volumes: members.map(o => o.value) })
      toast(`Volume group ${name.trim()} created`, 'success')
    })
  }

  return (
    <Dialog header="Create volume group" submitText="Create group" loading={loading} error={error} onDismiss={onDismiss} onSubmit={submit} testid="volume-group-create-submit">
      <FormField label="Name">
        <Input value={name} onChange={({ detail }) => setName(detail.value)} placeholder="database" data-testid="volume-group-name" />
      </FormField>
      <FormField label="Group type" description="With consistent snapshots, the servers using the group's volumes are paused for a moment while its snapshots are taken.">
        <Select selectedOption={groupType} onChange={({ detail }) => setGroupType(detail.selectedOption)} options={groupTypes} controlId="volume-group-type" />
      </FormField>
      <FormField label="Volume types" description="The group's volumes must be of one of these types.">
        <Multiselect selectedOptions={types} onChange={({ detail }) => setTypes(detail.selectedOptions)} options={volumeTypes} placeholder="Choose volume types" controlId="volume-group-types" />
      </FormField>
      <FormField label="Volumes" description="Optional. Volumes not in another group, of the types above.">
        <Multiselect selectedOptions={members} onChange={({ detail }) => setMembers(detail.selectedOptions)} options={candidates} placeholder="Choose volumes" controlId="volume-group-volumes" />
      </FormField>
    </Dialog>
  )
}

function MembersModal({ group, adding, volumes, onDismiss, onDone }) {
  const toast = useToast()
  const { loading, error, setError, run } = useSubmit(onDismiss, onDone)
  const [chosen, setChosen] = useState([])
  const options = adding
    ? volumes.filter(v => !v.group_id && MEMBER_OK.includes(v.status) && (!v.type || group.volume_types.includes(v.type))).map(volumeOption)
    : volumes.filter(v => v.group_id === group.id).map(volumeOption)

  const submit = () => {
    if (!chosen.length) { setError('Choose at least one volume.'); return }
    const key = adding ? 'add_volumes' : 'remove_volumes'
    run(async () => {
      await api.volumeGroupAction(group.id, { [key]: { volumes: chosen.map(o => o.value) } })
      toast(`${group.name}: ${chosen.length} volume(s) ${adding ? 'added' : 'removed'}`, 'success')
    })
  }

  return (
    <Dialog header={`${adding ? 'Add volumes to' : 'Remove volumes from'} ${group.name}`} submitText={adding ? 'Add volumes' : 'Remove volumes'}
      loading={loading} error={error} onDismiss={onDismiss} onSubmit={submit} testid="volume-group-members-submit">
      {options.length === 0
        ? <Box color="text-body-secondary">{adding ? `No volume can join: it must be available or in use, in no other group, and of a type the group allows (${group.volume_types.join(', ')}).` : 'The group has no volumes.'}</Box>
        : <FormField label="Volumes"><Multiselect selectedOptions={chosen} onChange={({ detail }) => setChosen(detail.selectedOptions)} options={options} placeholder="Choose volumes" controlId="volume-group-members" /></FormField>}
    </Dialog>
  )
}

function NameModal({ header, label, submitText, testid, onSubmit, onDismiss, onDone, note }) {
  const { loading, error, setError, run } = useSubmit(onDismiss, onDone)
  const [name, setName] = useState('')
  const submit = () => {
    if (!name.trim()) { setError('Name is required.'); return }
    run(() => onSubmit(name.trim()))
  }
  return (
    <Dialog header={header} submitText={submitText} loading={loading} error={error} onDismiss={onDismiss} onSubmit={submit} testid={testid}>
      {note && <Box color="text-body-secondary">{note}</Box>}
      <FormField label={label}><Input value={name} onChange={({ detail }) => setName(detail.value)} data-testid={`${testid}-name`} /></FormField>
    </Dialog>
  )
}

function DeleteGroupModal({ groups, onDismiss, onDone }) {
  const toast = useToast()
  const { loading, error, run } = useSubmit(onDismiss, onDone)
  const [withVolumes, setWithVolumes] = useState(false)
  const hasVolumes = groups.some(g => g.volumes.length)
  const submit = () => run(async () => {
    const failed = []
    for (const g of groups) {
      try { await api.deleteVolumeGroup(g.id, withVolumes) } catch (e) { failed.push(`${g.name}: ${e.message}`) }
    }
    if (failed.length) throw new Error(failed.join(' · '))
    toast(`${groups.length} volume group(s) deleted`, 'success')
  })
  return (
    <Dialog header={groups.length === 1 ? `Delete ${groups[0].name}` : `Delete ${groups.length} volume groups`} submitText="Delete"
      loading={loading} error={error} onDismiss={onDismiss} onSubmit={submit} testid="volume-group-delete-submit"
      danger={withVolumes ? 'The volumes of the group are deleted too. A volume that is attached or has snapshots stops the delete.' : undefined}>
      {hasVolumes
        ? <Checkbox checked={withVolumes} onChange={({ detail }) => setWithVolumes(detail.checked)}
            description="Without this, a group that still has volumes is not deleted: remove them from it first.">
            Delete the group's volumes too
          </Checkbox>
        : <Box>The group has no volumes.</Box>}
    </Dialog>
  )
}

export default function VolumeGroupsPage() {
  const toast = useToast()
  const [groups, setGroups] = useState([])
  const [snapshots, setSnapshots] = useState([])
  const [volumes, setVolumes] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState([])
  const [selectedSnaps, setSelectedSnaps] = useState([])
  const [modal, setModal] = useState(null)   // {kind, ...}

  const load = useCallback(() => {
    setLoading(true)
    Promise.allSettled([api.getVolumeGroups(), api.getGroupSnapshots(), api.getVolumes()]).then(([g, s, v]) => {
      if (g.status === 'fulfilled') setGroups(g.value?.groups || []); else toast(`Could not load volume groups: ${g.reason.message}`, 'error')
      if (s.status === 'fulfilled') setSnapshots(s.value?.group_snapshots || [])
      if (v.status === 'fulfilled') setVolumes(v.value?.items || [])
      setLoading(false)
    })
  }, [toast])

  useEffect(() => { load() }, [load])

  const one = selected.length === 1 ? selected[0] : null
  const oneSnap = selectedSnaps.length === 1 ? selectedSnaps[0] : null
  const close = () => setModal(null)
  const reload = () => { setSelected([]); setSelectedSnaps([]); load() }
  const volumeName = id => volumes.find(v => v.id === id)?.name || shortId(id)
  const groupName = id => groups.find(g => g.id === id)?.name || shortId(id)

  const deleteSnapshots = async () => {
    for (const s of selectedSnaps) {
      try { await api.deleteGroupSnapshot(s.id); toast(`Group snapshot ${s.name} deleted`, 'success') } catch (e) { toast(`${s.name}: ${e.message}`, 'error') }
    }
    reload()
  }

  return (
    <ContentLayout header={
      <Header variant="h1" counter={counterText(groups.length, selected.length)}
        description="Volumes snapshotted together. A volume is in one group at most, and of a type its group allows."
        actions={<SpaceBetween direction="horizontal" size="xs">
          <Button iconName="refresh" onClick={load} ariaLabel="Refresh volume groups" />
          <ButtonDropdown disabled={!selected.length}
            items={[
              { id: 'add', text: 'Add volumes', disabled: !one },
              { id: 'remove', text: 'Remove volumes', disabled: !one },
              { id: 'snapshot', text: 'Take group snapshot', disabled: !one },
              { id: 'clone', text: 'Clone group', disabled: !one },
              { id: 'delete', text: 'Delete' },
            ]}
            onItemClick={({ detail }) => setModal({ kind: detail.id })}>
            Actions
          </ButtonDropdown>
          <Button variant="primary" onClick={() => setModal({ kind: 'create' })} data-testid="create-volume-group-btn">Create volume group</Button>
        </SpaceBetween>}>
        Volume groups
      </Header>}>
      <SpaceBetween size="l">
        <Table stickyHeader loading={loading} loadingText="Loading volume groups"
          selectionType="multi" selectedItems={selected} onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
          items={groups} trackBy="id"
          columnDefinitions={[
            { id: 'name', header: 'Name', isRowHeader: true, cell: g => (
              <SpaceBetween size="xxxs"><span>{g.name}</span><Box variant="small" color="text-body-secondary">{shortId(g.id, 16)}</Box></SpaceBetween>) },
            { id: 'status', header: 'Status', cell: g => <SpaceBetween size="xxxs"><ResourceStatus status={g.status} />{g.error_message && <Box variant="small" color="text-status-error">{g.error_message}</Box>}</SpaceBetween> },
            { id: 'type', header: 'Group type', cell: g => g.group_type + (g.consistent_snapshot ? ' (consistent)' : '') },
            { id: 'types', header: 'Volume types', cell: g => g.volume_types.join(', ') || '—' },
            { id: 'volumes', header: 'Volumes', cell: g => g.volumes.length ? g.volumes.map(volumeName).join(', ') : '—' },
            { id: 'created', header: 'Created', cell: g => fmtDate(g.created_at) },
          ]}
          empty={<TableEmpty title="No volume groups" description="Create a group to snapshot several volumes together."
            action={<Button onClick={() => setModal({ kind: 'create' })}>Create volume group</Button>} />}
        />

        <Table stickyHeader loading={loading} loadingText="Loading group snapshots"
          header={<Header variant="h2" counter={counterText(snapshots.length, selectedSnaps.length)}
            description="A snapshot of every volume of a group. Delete the group snapshot to delete its volume snapshots."
            actions={<ButtonDropdown disabled={!selectedSnaps.length}
              items={[{ id: 'restore', text: 'Create group from snapshot', disabled: !oneSnap || oneSnap.status !== 'available' }, { id: 'delete', text: 'Delete' }]}
              onItemClick={({ detail }) => detail.id === 'delete' ? deleteSnapshots() : setModal({ kind: 'restore' })}>
              Actions
            </ButtonDropdown>}>
            Group snapshots
          </Header>}
          selectionType="multi" selectedItems={selectedSnaps} onSelectionChange={({ detail }) => setSelectedSnaps(detail.selectedItems)}
          items={snapshots} trackBy="id"
          columnDefinitions={[
            { id: 'name', header: 'Name', isRowHeader: true, cell: s => s.name },
            { id: 'status', header: 'Status', cell: s => <SpaceBetween size="xxxs"><ResourceStatus status={s.status} />{s.error_message && <Box variant="small" color="text-status-error">{s.error_message}</Box>}</SpaceBetween> },
            { id: 'group', header: 'Group', cell: s => groupName(s.group_id) },
            { id: 'snapshots', header: 'Volume snapshots', cell: s => s.snapshots.length },
            { id: 'created', header: 'Created', cell: s => fmtDate(s.created_at) },
          ]}
          empty={<TableEmpty title="No group snapshots" description="Choose a group and take a group snapshot." />}
        />
      </SpaceBetween>

      {modal?.kind === 'create' && <CreateGroupModal volumes={volumes} onDismiss={close} onDone={reload} />}
      {(modal?.kind === 'add' || modal?.kind === 'remove') && one && (
        <MembersModal group={one} adding={modal.kind === 'add'} volumes={volumes} onDismiss={close} onDone={reload} />)}
      {modal?.kind === 'snapshot' && one && (
        <NameModal header={`Take a group snapshot of ${one.name}`} label="Group snapshot name" submitText="Take snapshot" testid="group-snapshot-create"
          note={one.consistent_snapshot ? 'The servers using the group\'s volumes are paused for a moment while the snapshots are taken.' : undefined}
          onSubmit={async name => { await api.createGroupSnapshot({ name, group: one.id }); toast(`Group snapshot ${name} started`, 'success') }}
          onDismiss={close} onDone={reload} />)}
      {modal?.kind === 'clone' && one && (
        <NameModal header={`Clone ${one.name}`} label="New group name" submitText="Clone group" testid="volume-group-clone"
          note="Each volume of the group is cloned into the new group as <new group>-<volume>. The volumes must not be attached."
          onSubmit={async name => { await api.createVolumeGroup({ name, source_group: one.id }); toast(`Group ${name} is being made`, 'success') }}
          onDismiss={close} onDone={reload} />)}
      {modal?.kind === 'restore' && oneSnap && (
        <NameModal header={`Create a group from ${oneSnap.name}`} label="New group name" submitText="Create group" testid="volume-group-restore"
          note="Each volume snapshot becomes a new volume in the new group, named <new group>-<volume>."
          onSubmit={async name => { await api.createVolumeGroup({ name, group_snapshot: oneSnap.id }); toast(`Group ${name} is being made`, 'success') }}
          onDismiss={close} onDone={reload} />)}
      {modal?.kind === 'delete' && selected.length > 0 && <DeleteGroupModal groups={selected} onDismiss={close} onDone={reload} />}
    </ContentLayout>
  )
}
