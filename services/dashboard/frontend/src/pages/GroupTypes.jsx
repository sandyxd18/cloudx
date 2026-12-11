// Volume group types (admin): `default` and `consistency` come built in. A type whose group snapshots are consistent
// pauses the guests of the group's volumes so every snapshot is of the same moment.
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
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { BoolStatus, TableEmpty, counterText, shortId } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

function CreateGroupTypeModal({ onDismiss, onDone }) {
  const toast = useToast()
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [consistent, setConsistent] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    if (!name.trim()) { setError('Name is required.'); return }
    setLoading(true); setError('')
    try {
      await api.createGroupType({ name: name.trim(), description: description.trim() || null, specs: { consistent_snapshot: consistent } })
      toast(`Group type ${name.trim()} created`, 'success')
      onDone(); onDismiss()
    } catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal visible onDismiss={onDismiss} header="Create group type"
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={onDismiss}>Cancel</Button>
        <Button variant="primary" loading={loading} onClick={submit} data-testid="group-type-create-submit">Create group type</Button>
      </SpaceBetween></Box>}>
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label="Name">
            <Input value={name} onChange={({ detail }) => setName(detail.value)} placeholder="database" data-testid="group-type-name" />
          </FormField>
          <FormField label="Description" description="Optional.">
            <Input value={description} onChange={({ detail }) => setDescription(detail.value)} />
          </FormField>
          <Checkbox checked={consistent} onChange={({ detail }) => setConsistent(detail.checked)}
            description="Group snapshots pause the servers using the group's volumes for a moment, so every snapshot is of the same instant.">
            Consistent snapshots
          </Checkbox>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

export default function GroupTypesPage() {
  const toast = useToast()
  const [types, setTypes] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState([])
  const [createOpen, setCreateOpen] = useState(false)
  const [deleteModal, setDeleteModal] = useState(false)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    api.getGroupTypes()
      .then(r => setTypes(r?.group_types || []))
      .catch(e => toast(`Could not load group types: ${e.message}`, 'error'))
      .finally(() => setLoading(false))
  }, [toast])

  useEffect(() => { load() }, [load])

  const one = selected.length === 1 ? selected[0] : null

  const toggleConsistent = async () => {
    if (!one) return
    try {
      await api.updateGroupType(one.id, { specs: { consistent_snapshot: !one.consistent_snapshot } })
      toast(`Group type ${one.name} updated`, 'success')
      setSelected([]); load()
    } catch (e) { toast(`${one.name}: ${e.message}`, 'error') }
  }

  const deleteSelected = async () => {
    setBusy(true)
    for (const t of selected) {
      try { await api.deleteGroupType(t.id) } catch (e) { toast(`${t.name}: ${e.message}`, 'error') }
    }
    setBusy(false); setDeleteModal(false); setSelected([]); load()
  }

  return (
    <ContentLayout header={
      <Header variant="h1" counter={counterText(types.length, selected.length)}
        description="Kinds of volume groups. A type with consistent snapshots pauses the servers of a group's volumes while its snapshots are taken."
        actions={<SpaceBetween direction="horizontal" size="xs">
          <Button iconName="refresh" onClick={load} ariaLabel="Refresh group types" />
          <ButtonDropdown disabled={!selected.length}
            items={[
              { id: 'toggle', text: one?.consistent_snapshot ? 'Turn consistent snapshots off' : 'Turn consistent snapshots on', disabled: !one },
              { id: 'delete', text: 'Delete' },
            ]}
            onItemClick={({ detail }) => detail.id === 'delete' ? setDeleteModal(true) : toggleConsistent()}>
            Actions
          </ButtonDropdown>
          <Button variant="primary" onClick={() => setCreateOpen(true)} data-testid="create-group-type-btn">Create group type</Button>
        </SpaceBetween>}>
        Group types
      </Header>}>
      <Table variant="full-page" stickyHeader loading={loading} loadingText="Loading group types"
        selectionType="multi" selectedItems={selected} onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        items={types} trackBy="id"
        columnDefinitions={[
          { id: 'name', header: 'Name', isRowHeader: true, cell: t => (
            <SpaceBetween size="xxxs"><span>{t.name}</span><Box variant="small" color="text-body-secondary">{shortId(t.id, 16)}</Box></SpaceBetween>) },
          { id: 'consistent', header: 'Consistent snapshots', cell: t => <BoolStatus value={!!t.consistent_snapshot} /> },
          { id: 'description', header: 'Description', cell: t => t.description || '—' },
        ]}
        empty={<TableEmpty title="No group types" description="Create a group type." />}
      />
      {createOpen && <CreateGroupTypeModal onDismiss={() => setCreateOpen(false)} onDone={load} />}
      {deleteModal && (
        <DeleteModal visible itemCount={selected.length} itemName={one?.name} title="Delete group type" loading={busy}
          onDismiss={() => setDeleteModal(false)} onConfirm={deleteSelected} />
      )}
    </ContentLayout>
  )
}
