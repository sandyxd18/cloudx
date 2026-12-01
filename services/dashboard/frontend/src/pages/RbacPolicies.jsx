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
import { TableEmpty, TableNoMatch, shortId, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

const ACTIONS = [
  { value: 'access_as_shared', label: 'Share the network', description: 'The target project can see the network and create ports on it' },
  { value: 'access_as_external', label: 'Allow as external network', description: 'Narrows who can use an external network' },
]

function CreateRbacModal({ networks, onDismiss, onDone }) {
  const toast = useToast()
  const [network, setNetwork] = useState(null)
  const [action, setAction] = useState(ACTIONS[0])
  const [everyone, setEveryone] = useState(false)
  const [project, setProject] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    if (!network) { setError('Choose a network.'); return }
    const target = everyone ? '*' : project.trim()
    if (!target) { setError('Enter the target project id, or choose every project.'); return }
    setLoading(true); setError('')
    try {
      await api.createRbacPolicy({ object_type: 'network', object_id: network.value, action: action.value, target_project: target })
      toast('RBAC policy created', 'success')
      onDone(); onDismiss()
    } catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header="Create RBAC policy"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="rbac-create-submit">Create policy</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label="Network">
            <Select
              selectedOption={network}
              onChange={({ detail }) => setNetwork(detail.selectedOption)}
              options={networks.map(n => ({ value: n.id, label: n.name, description: shortId(n.id, 16) }))}
              placeholder="Choose a network"
              empty="No networks"
              controlId="rbac-network"
            />
          </FormField>
          <FormField label="Action">
            <Select selectedOption={action} onChange={({ detail }) => setAction(detail.selectedOption)} options={ACTIONS} controlId="rbac-action" />
          </FormField>
          <Checkbox checked={everyone} onChange={({ detail }) => setEveryone(detail.checked)}>Every project (*)</Checkbox>
          {!everyone && (
            <FormField label="Target project" description="The id of the project that gets access.">
              <Input value={project} onChange={({ detail }) => setProject(detail.value)} placeholder="project id" data-testid="rbac-target" />
            </FormField>
          )}
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

export default function RbacPoliciesPage() {
  const toast = useToast()
  const [entries, setEntries]   = useState([])
  const [networks, setNetworks] = useState([])
  const [loading, setLoading]   = useState(true)
  const [filter, setFilter]     = useState('')
  const [selected, setSelected] = useState([])
  const [createOpen, setCreateOpen] = useState(false)
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    Promise.allSettled([api.getRbacPolicies(), api.getNetworks()]).then(([rbac, nets]) => {
      if (rbac.status === 'fulfilled') setEntries(rbac.value?.rbac_policies || [])
      else toast(`Could not load RBAC policies: ${rbac.reason?.message}`, 'error')
      if (nets.status === 'fulfilled') setNetworks(nets.value?.items || [])
      setLoading(false)
    })
  }, [toast])

  useEffect(() => { load() }, [load])

  const networkName = (id) => networks.find(n => n.id === id)?.name || shortId(id, 12)

  const deleteSelected = async () => {
    if (!selected.length) return
    setDeleting(true)
    for (const e of selected) {
      try { await api.deleteRbacPolicy(e.id) } catch (err) { toast(`${shortId(e.id, 8)}: ${err.message}`, 'error') }
    }
    setDeleting(false)
    setDeleteModal(false)
    setSelected([])
    load()
  }

  const q = filter.trim().toLowerCase()
  const filtered = q
    ? entries.filter(e => [networkName(e.object_id), e.action, e.target_project].some(v => String(v || '').toLowerCase().includes(q)))
    : entries

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(entries.length, selected.length)}
          description="Who may see and use a network besides its owner"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh RBAC policies" />
              <Button disabled={!selected.length} onClick={() => setDeleteModal(true)} data-testid="delete-rbac-btn">Delete</Button>
              <Button variant="primary" onClick={() => setCreateOpen(true)} data-testid="create-rbac-btn">Create RBAC policy</Button>
            </SpaceBetween>
          }
        >
          RBAC policies
        </Header>
      }
    >
      <Table
        variant="full-page"
        stickyHeader
        loading={loading}
        loadingText="Loading RBAC policies"
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        items={filtered}
        trackBy="id"
        columnDefinitions={[
          { id: 'network', header: 'Network', cell: item => networkName(item.object_id), isRowHeader: true },
          { id: 'action', header: 'Action', cell: item => ACTIONS.find(a => a.value === item.action)?.label || item.action },
          { id: 'target', header: 'Target project', cell: item => item.target_project === '*' ? 'Every project' : shortId(item.target_project, 16) },
          { id: 'owner', header: 'Owner project', cell: item => shortId(item.project_id, 16) || '—' },
          { id: 'id', header: 'Policy ID', cell: item => shortId(item.id, 16) },
        ]}
        filter={
          <TextFilter
            filteringText={filter}
            filteringPlaceholder="Find RBAC policies"
            filteringAriaLabel="Filter RBAC policies"
            countText={`${filtered.length} matches`}
            onChange={({ detail }) => setFilter(detail.filteringText)}
          />
        }
        empty={
          filter
            ? <TableNoMatch onClear={() => setFilter('')} />
            : <TableEmpty
                title="No RBAC policies"
                description="Create a policy to share a network with another project."
                action={<Button variant="primary" onClick={() => setCreateOpen(true)}>Create RBAC policy</Button>}
              />
        }
      />

      {createOpen && <CreateRbacModal networks={networks} onDismiss={() => setCreateOpen(false)} onDone={load} />}
      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          title="Delete RBAC Policy"
          loading={deleting}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
