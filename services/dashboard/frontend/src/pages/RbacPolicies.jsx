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
  { value: 'access_as_shared', label: 'Share the object', description: 'The target project can see and use it (a network: create ports on it)' },
  { value: 'access_as_external', label: 'Allow as external network', description: 'Narrows who can use an external network' },
]

// What an entry can be about: the type the API takes, how it reads in the table, and the key of its list in the API reply
const KINDS = [
  { value: 'network', label: 'Network' },
  { value: 'qos_policy', label: 'QoS policy' },
  { value: 'subnetpool', label: 'Subnet pool' },
  { value: 'address_scope', label: 'Address scope' },
  { value: 'security_group', label: 'Security group' },
]
const kindLabel = (type) => KINDS.find(k => k.value === type)?.label || type

function CreateRbacModal({ objects, onDismiss, onDone }) {
  const toast = useToast()
  const [kind, setKind] = useState(KINDS[0])
  const [network, setNetwork] = useState(null)
  const [action, setAction] = useState(ACTIONS[0])
  const [everyone, setEveryone] = useState(false)
  const [project, setProject] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    if (!network) { setError(`Choose a ${kind.label.toLowerCase()}.`); return }
    const target = everyone ? '*' : project.trim()
    if (!target) { setError('Enter the target project id, or choose every project.'); return }
    setLoading(true); setError('')
    try {
      await api.createRbacPolicy({ object_type: kind.value, object_id: network.value, action: action.value, target_project: target })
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
          <FormField label="Object type">
            <Select
              selectedOption={kind}
              onChange={({ detail }) => {
                setKind(detail.selectedOption); setNetwork(null)
                if (detail.selectedOption.value !== 'network') setAction(ACTIONS[0])  // access_as_external is for networks only
              }}
              options={KINDS}
              controlId="rbac-kind"
            />
          </FormField>
          <FormField label={kind.label}>
            <Select
              selectedOption={network}
              onChange={({ detail }) => setNetwork(detail.selectedOption)}
              options={(objects[kind.value] || []).map(n => ({ value: n.id, label: n.name, description: shortId(n.id, 16) }))}
              placeholder={`Choose a ${kind.label.toLowerCase()}`}
              empty={`No ${kind.label.toLowerCase()}s`}
              controlId="rbac-network"
            />
          </FormField>
          <FormField label="Action">
            <Select
              selectedOption={action}
              onChange={({ detail }) => setAction(detail.selectedOption)}
              options={kind.value === 'network' ? ACTIONS : ACTIONS.slice(0, 1)}
              controlId="rbac-action"
            />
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
  const [objects, setObjects] = useState({})
  const [loading, setLoading]   = useState(true)
  const [filter, setFilter]     = useState('')
  const [selected, setSelected] = useState([])
  const [createOpen, setCreateOpen] = useState(false)
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    Promise.allSettled([api.getRbacPolicies(), api.getNetworks(), api.getQosPolicies(), api.getSubnetPools(), api.getAddressScopes(), api.getSecurityGroups()])
      .then(([rbac, nets, qos, pools, scopes, groups]) => {
        if (rbac.status === 'fulfilled') setEntries(rbac.value?.rbac_policies || [])
        else toast(`Could not load RBAC policies: ${rbac.reason?.message}`, 'error')
        const list = (r, key) => (r.status === 'fulfilled' ? (r.value?.[key] || []) : [])
        setObjects({
          network: list(nets, 'items'), qos_policy: list(qos, 'policies'),
          subnetpool: list(pools, 'subnet_pools'), address_scope: list(scopes, 'address_scopes'),
          security_group: list(groups, 'items'),
        })
        setLoading(false)
      })
  }, [toast])

  useEffect(() => { load() }, [load])

  const objectName = (e) => (objects[e.object_type] || []).find(n => n.id === e.object_id)?.name || shortId(e.object_id, 12)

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
    ? entries.filter(e => [kindLabel(e.object_type), objectName(e), e.action, e.target_project].some(v => String(v || '').toLowerCase().includes(q)))
    : entries

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(entries.length, selected.length)}
          description="Who may see and use a network, QoS policy, subnet pool, address scope or security group besides its owner"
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
          { id: 'type', header: 'Type', cell: item => kindLabel(item.object_type) },
          { id: 'object', header: 'Object', cell: item => objectName(item), isRowHeader: true },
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
                description="Create a policy to share a network, QoS policy, subnet pool, address scope or security group with another project."
                action={<Button variant="primary" onClick={() => setCreateOpen(true)}>Create RBAC policy</Button>}
              />
        }
      />

      {createOpen && <CreateRbacModal objects={objects} onDismiss={() => setCreateOpen(false)} onDone={load} />}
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
