import { useEffect, useState, useCallback } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { BoolStatus, TableEmpty, TableNoMatch, shortId, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

const VERSIONS = [{ value: '4', label: 'IPv4' }, { value: '6', label: 'IPv6' }]

function CreateScopeModal({ onDismiss, onDone }) {
  const toast = useToast()
  const [name, setName] = useState('')
  const [version, setVersion] = useState(VERSIONS[0])
  const [shared, setShared] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    if (!name.trim()) { setError('Name is required.'); return }
    setLoading(true); setError('')
    try {
      await api.createAddressScope({ name: name.trim(), ip_version: Number(version.value), shared })
      toast(`Address scope ${name.trim()} created`, 'success')
      onDone(); onDismiss()
    } catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header="Create address scope"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="address-scope-create-submit">Create scope</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label="Name">
            <Input value={name} onChange={({ detail }) => setName(detail.value)} placeholder="tenant-scope" data-testid="address-scope-name" />
          </FormField>
          <FormField label="IP version" description="Every subnet pool in the scope uses this version, and their prefixes never overlap.">
            <Select selectedOption={version} onChange={({ detail }) => setVersion(detail.selectedOption)} options={VERSIONS} controlId="address-scope-version" />
          </FormField>
          <Checkbox checked={shared} onChange={({ detail }) => setShared(detail.checked)} description="Other projects can put their subnet pools in this scope.">
            Shared
          </Checkbox>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

export default function AddressScopesPage() {
  const toast = useToast()
  const [scopes, setScopes]     = useState([])
  const [loading, setLoading]   = useState(true)
  const [filter, setFilter]     = useState('')
  const [selected, setSelected] = useState([])
  const [createOpen, setCreateOpen] = useState(false)
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    api.getAddressScopes()
      .then(r => setScopes(r?.address_scopes || []))
      .catch(e => toast(`Could not load address scopes: ${e.message}`, 'error'))
      .finally(() => setLoading(false))
  }, [toast])

  useEffect(() => { load() }, [load])

  const deleteSelected = async () => {
    if (!selected.length) return
    setDeleting(true)
    for (const s of selected) {
      try { await api.deleteAddressScope(s.id) } catch (e) { toast(`${s.name}: ${e.message}`, 'error') }
    }
    setDeleting(false)
    setDeleteModal(false)
    setSelected([])
    load()
  }

  const q = filter.trim().toLowerCase()
  const filtered = q ? scopes.filter(s => s.name?.toLowerCase().includes(q)) : scopes

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(scopes.length, selected.length)}
          description="Groups of subnet pools whose address ranges never overlap"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh address scopes" />
              <Button disabled={!selected.length} onClick={() => setDeleteModal(true)} data-testid="delete-address-scope-btn">Delete</Button>
              <Button variant="primary" onClick={() => setCreateOpen(true)} data-testid="create-address-scope-btn">Create address scope</Button>
            </SpaceBetween>
          }
        >
          Address scopes
        </Header>
      }
    >
      <Table
        variant="full-page"
        stickyHeader
        loading={loading}
        loadingText="Loading address scopes"
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        items={filtered}
        trackBy="id"
        columnDefinitions={[
          {
            id: 'name',
            header: 'Scope name',
            cell: item => (
              <SpaceBetween size="xxxs">
                <span>{item.name}</span>
                <Box variant="small" color="text-body-secondary">{shortId(item.id, 16)}</Box>
              </SpaceBetween>
            ),
            isRowHeader: true,
            sortingField: 'name',
          },
          { id: 'version', header: 'IP version', cell: item => `IPv${item.ip_version}` },
          { id: 'shared', header: 'Shared', cell: item => <BoolStatus value={!!item.shared} /> },
          { id: 'project', header: 'Project', cell: item => shortId(item.project_id, 12) || '—' },
        ]}
        filter={
          <TextFilter
            filteringText={filter}
            filteringPlaceholder="Find address scopes"
            filteringAriaLabel="Filter address scopes"
            countText={`${filtered.length} matches`}
            onChange={({ detail }) => setFilter(detail.filteringText)}
          />
        }
        empty={
          filter
            ? <TableNoMatch onClear={() => setFilter('')} />
            : <TableEmpty
                title="No address scopes"
                description="Create a scope, then put subnet pools in it."
                action={<Button variant="primary" onClick={() => setCreateOpen(true)}>Create address scope</Button>}
              />
        }
      />

      {createOpen && <CreateScopeModal onDismiss={() => setCreateOpen(false)} onDone={load} />}
      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete Address Scope"
          loading={deleting}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
