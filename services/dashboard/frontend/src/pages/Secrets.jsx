import { useEffect, useState, useCallback } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Multiselect from '@cloudscape-design/components/multiselect'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import TextFilter from '@cloudscape-design/components/text-filter'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { TableEmpty, TableNoMatch, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import KeyManagerDetail from '../components/KeyManagerDetail.jsx'
import { CONTAINER_ROLES, containerRefs, expirationIso, orderBody, parseMetadata } from '../utils/secrets.js'

const SECRET_TYPE_OPTIONS = [
  { value: 'passphrase', label: 'Passphrase' },
  { value: 'symmetric', label: 'Symmetric Key' },
  { value: 'certificate', label: 'Certificate / Public Key' },
  { value: 'opaque', label: 'Opaque Data' },
]

const KEY_BITS = [128, 192, 256].map(n => ({ value: String(n), label: `AES-${n}` }))
const RSA_BITS = [2048, 3072, 4096].map(n => ({ value: String(n), label: `RSA-${n}` }))

const CONTAINER_TYPE_OPTIONS = [
  { value: 'generic', label: 'Generic Container' },
  { value: 'certificate', label: 'Certificate Bundle' },
  { value: 'rsa', label: 'RSA Keypair' },
]

export default function SecretsPage() {
  const toast = useToast()
  const [activeTab, setActiveTab] = useState('secrets')

  // Secrets state
  const [secrets, setSecrets] = useState([])
  const [loadingSecrets, setLoadingSecrets] = useState(true)
  const [secretFilter, setSecretFilter] = useState('')
  const [selectedSecrets, setSelectedSecrets] = useState([])
  const [showCreateSecret, setShowCreateSecret] = useState(false)
  const [secretForm, setSecretForm] = useState({
    name: '',
    secret_type: SECRET_TYPE_OPTIONS[0],
    payload: '',
    algorithm: 'aes',
    bit_length: '256',
    expiration: '',
    metadata: '',
  })
  const [creatingSecret, setCreatingSecret] = useState(false)
  const [secretError, setSecretError] = useState('')
  const [viewSecret, setViewSecret] = useState(null)
  const [viewContainer, setViewContainer] = useState(null)
  const [showOrder, setShowOrder] = useState(false)
  const [orderForm, setOrderForm] = useState({ kind: 'key', name: '', bits: '256', passphrase: '' })
  const [ordering, setOrdering] = useState(false)
  const [orderError, setOrderError] = useState('')
  const [deleteSecretModal, setDeleteSecretModal] = useState(false)
  const [deletingSecret, setDeletingSecret] = useState(false)

  // Containers state
  const [containers, setContainers] = useState([])
  const [loadingContainers, setLoadingContainers] = useState(true)
  const [containerFilter, setContainerFilter] = useState('')
  const [selectedContainers, setSelectedContainers] = useState([])
  const [showCreateContainer, setShowCreateContainer] = useState(false)
  const [containerForm, setContainerForm] = useState({
    name: '',
    container_type: CONTAINER_TYPE_OPTIONS[0],
    selectedSecrets: [],
    picks: {},
  })
  const [creatingContainer, setCreatingContainer] = useState(false)
  const [containerError, setContainerError] = useState('')
  const [deleteContainerModal, setDeleteContainerModal] = useState(false)
  const [deletingContainer, setDeletingContainer] = useState(false)

  const loadSecrets = useCallback(() => {
    setLoadingSecrets(true)
    api.getSecrets()
      .then(r => setSecrets(r?.items || (Array.isArray(r) ? r : [])))
      .catch(e => toast(e.message, 'error'))
      .finally(() => setLoadingSecrets(false))
  }, [toast])

  const loadContainers = useCallback(() => {
    setLoadingContainers(true)
    api.getSecretContainers()
      .then(r => setContainers(r?.items || (Array.isArray(r) ? r : [])))
      .catch(e => toast(e.message, 'error'))
      .finally(() => setLoadingContainers(false))
  }, [toast])

  useEffect(() => {
    loadSecrets()
    loadContainers()
  }, [loadSecrets, loadContainers])

  const handleCreateSecret = async () => {
    if (!secretForm.name.trim()) {
      setSecretError('Secret name is required.')
      return
    }
    setCreatingSecret(true); setSecretError('')
    try {
      const metadata = parseMetadata(secretForm.metadata)
      const expiration = expirationIso(secretForm.expiration)
      await api.createSecret({
        name: secretForm.name.trim(),
        secret_type: secretForm.secret_type.value,
        payload: secretForm.payload.trim() || undefined,   // none: the payload can be given later
        algorithm: secretForm.algorithm.trim() || undefined,
        bit_length: parseInt(secretForm.bit_length, 10) || undefined,
        expiration,
        metadata: Object.keys(metadata).length ? metadata : undefined,
      })
      toast('Secret created in Key Manager vault', 'success')
      setShowCreateSecret(false)
      setSecretForm({
        name: '',
        secret_type: SECRET_TYPE_OPTIONS[0],
        payload: '',
        algorithm: 'aes',
        bit_length: '256',
        expiration: '',
        metadata: '',
      })
      loadSecrets()
    } catch (e) {
      setSecretError(e.message)
    } finally {
      setCreatingSecret(false)
    }
  }

  const handleOrder = async () => {
    setOrdering(true); setOrderError('')
    try {
      const body = orderBody(orderForm.kind, orderForm)
      await api.createOrder(body)
      toast(orderForm.kind === 'key' ? 'Key generated' : 'RSA key pair generated: see the container', 'success')
      setShowOrder(false)
      setOrderForm({ kind: 'key', name: '', bits: '256', passphrase: '' })
      loadSecrets()
      loadContainers()
    } catch (e) {
      setOrderError(e.message)
    } finally {
      setOrdering(false)
    }
  }

  const handleCreateContainer = async () => {
    if (!containerForm.name.trim()) {
      setContainerError('Container name is required.')
      return
    }
    setCreatingContainer(true); setContainerError('')
    try {
      const type = containerForm.container_type.value
      const refs = containerRefs(type, CONTAINER_ROLES[type]
        ? Object.fromEntries(Object.entries(containerForm.picks).map(([role, option]) => [role, option?.value]))
        : containerForm.selectedSecrets.map(s => s.value))
      await api.createSecretContainer({
        name: containerForm.name.trim(),
        container_type: containerForm.container_type.value,
        secret_refs: refs,
      })
      toast('Secret container created successfully', 'success')
      setShowCreateContainer(false)
      setContainerForm({
        name: '',
        container_type: CONTAINER_TYPE_OPTIONS[0],
        selectedSecrets: [],
        picks: {},
      })
      loadContainers()
    } catch (e) {
      setContainerError(e.message)
    } finally {
      setCreatingContainer(false)
    }
  }

  const handleDeleteSecrets = async () => {
    if (!selectedSecrets.length) return
    setDeletingSecret(true)
    for (const s of selectedSecrets) {
      try { await api.deleteSecret(s.id) } catch (e) { toast(e.message, 'error') }
    }
    setDeletingSecret(false)
    setDeleteSecretModal(false)
    setSelectedSecrets([])
    toast(`${selectedSecrets.length} secret(s) deleted`, 'success')
    loadSecrets()
  }

  const handleDeleteContainers = async () => {
    if (!selectedContainers.length) return
    setDeletingContainer(true)
    for (const c of selectedContainers) {
      try { await api.deleteSecretContainer(c.id) } catch (e) { toast(e.message, 'error') }
    }
    setDeletingContainer(false)
    setDeleteContainerModal(false)
    setSelectedContainers([])
    toast(`${selectedContainers.length} container(s) deleted`, 'success')
    loadContainers()
  }

  const sq = secretFilter.trim().toLowerCase()
  const filteredSecrets = sq
    ? secrets.filter(s => s.name?.toLowerCase().includes(sq) || s.secret_type?.toLowerCase().includes(sq))
    : secrets

  const cq = containerFilter.trim().toLowerCase()
  const filteredContainers = cq
    ? containers.filter(c => c.name?.toLowerCase().includes(cq) || c.container_type?.toLowerCase().includes(cq))
    : containers

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          description="Barbican-compatible Key Manager vault for symmetric keys, passphrases, and certificates"
        >
          Key Manager & Secrets
        </Header>
      }
    >
      <Tabs
        activeTabId={activeTab}
        onChange={({ detail }) => setActiveTab(detail.activeTabId)}
        tabs={[
          {
            id: 'secrets',
            label: 'Secrets',
            content: (
              <Table
                variant="full-page"
                stickyHeader
                selectionType="multi"
                selectedItems={selectedSecrets}
                onSelectionChange={({ detail }) => setSelectedSecrets(detail.selectedItems)}
                trackBy="id"
                header={
                  <Header
                    variant="h2"
                    counter={counterText(secrets.length, selectedSecrets.length)}
                    actions={
                      <SpaceBetween direction="horizontal" size="xs">
                        <Button iconName="refresh" onClick={loadSecrets} ariaLabel="Refresh secrets" />
                        <Button disabled={!selectedSecrets.length} onClick={() => setDeleteSecretModal(true)}>
                          Delete
                        </Button>
                        <Button onClick={() => setShowOrder(true)}>Generate key</Button>
                        <Button variant="primary" onClick={() => setShowCreateSecret(true)}>
                          Store secret
                        </Button>
                      </SpaceBetween>
                    }
                  >
                    Encrypted Secrets
                  </Header>
                }
                columnDefinitions={[
                  { id: 'name', header: 'Secret Name', cell: item => <Box fontWeight="bold">{item.name}</Box>, sortingField: 'name' },
                  { id: 'type', header: 'Type', cell: item => item.secret_type?.toUpperCase() || 'OPAQUE' },
                  { id: 'algorithm', header: 'Algorithm', cell: item => item.algorithm || '—' },
                  { id: 'bit_length', header: 'Bit Length', cell: item => item.bit_length || '—' },
                  { id: 'expiration', header: 'Expires', cell: item => item.expiration || '—' },
                  { id: 'created_at', header: 'Created', cell: item => item.created_at || '—' },
                  {
                    id: 'actions',
                    header: 'Actions',
                    cell: item => (
                      <Button variant="inline-link" onClick={() => setViewSecret(item)}>
                        Details
                      </Button>
                    ),
                  },
                ]}
                items={filteredSecrets}
                loading={loadingSecrets}
                loadingText="Loading secrets"
                filter={
                  <TextFilter
                    filteringText={secretFilter}
                    onChange={({ detail }) => setSecretFilter(detail.filteringText)}
                    filteringPlaceholder="Filter secrets"
                  />
                }
                empty={
                  secretFilter ? (
                    <TableNoMatch onClear={() => setSecretFilter('')} />
                  ) : (
                    <TableEmpty title="No secrets stored" subtitle="Store keys, certificates, or passphrases securely in the vault." />
                  )
                }
              />
            ),
          },
          {
            id: 'containers',
            label: 'Secret Containers',
            content: (
              <Table
                variant="full-page"
                stickyHeader
                selectionType="multi"
                selectedItems={selectedContainers}
                onSelectionChange={({ detail }) => setSelectedContainers(detail.selectedItems)}
                trackBy="id"
                header={
                  <Header
                    variant="h2"
                    counter={counterText(containers.length, selectedContainers.length)}
                    actions={
                      <SpaceBetween direction="horizontal" size="xs">
                        <Button iconName="refresh" onClick={loadContainers} ariaLabel="Refresh containers" />
                        <Button disabled={!selectedContainers.length} onClick={() => setDeleteContainerModal(true)}>
                          Delete
                        </Button>
                        <Button variant="primary" onClick={() => setShowCreateContainer(true)}>
                          Create container
                        </Button>
                      </SpaceBetween>
                    }
                  >
                    Secret Containers
                  </Header>
                }
                columnDefinitions={[
                  { id: 'name', header: 'Container Name', cell: item => <Box fontWeight="bold">{item.name}</Box>, sortingField: 'name' },
                  { id: 'type', header: 'Type', cell: item => item.container_type?.toUpperCase() || 'GENERIC' },
                  { id: 'secrets', header: 'Associated Secrets', cell: item => (item.secret_refs?.length || 0) + ' secret(s)' },
                  { id: 'created_at', header: 'Created', cell: item => item.created_at || '—' },
                  {
                    id: 'actions',
                    header: 'Actions',
                    cell: item => (
                      <Button variant="inline-link" onClick={() => setViewContainer(item)}>
                        Details
                      </Button>
                    ),
                  },
                ]}
                items={filteredContainers}
                loading={loadingContainers}
                loadingText="Loading containers"
                filter={
                  <TextFilter
                    filteringText={containerFilter}
                    onChange={({ detail }) => setContainerFilter(detail.filteringText)}
                    filteringPlaceholder="Filter containers"
                  />
                }
                empty={
                  containerFilter ? (
                    <TableNoMatch onClear={() => setContainerFilter('')} />
                  ) : (
                    <TableEmpty title="No secret containers" subtitle="Group secrets into bundles such as TLS/SSL certificates or RSA pairs." />
                  )
                }
              />
            ),
          },
        ]}
      />

      {/* Modal: Store Secret */}
      {showCreateSecret && (
        <Modal
          visible
          onDismiss={() => setShowCreateSecret(false)}
          header="Store Secret in Vault"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setShowCreateSecret(false)}>Cancel</Button>
                <Button variant="primary" loading={creatingSecret} onClick={handleCreateSecret}>
                  Save secret
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {secretError && <Box color="text-status-error">{secretError}</Box>}
            <FormField label="Secret Name">
              <Input
                value={secretForm.name}
                onChange={({ detail }) => setSecretForm(f => ({ ...f, name: detail.value }))}
                placeholder="db-root-password"
                autoFocus
              />
            </FormField>
            <FormField label="Secret Type">
              <Select
                selectedOption={secretForm.secret_type}
                onChange={({ detail }) => setSecretForm(f => ({ ...f, secret_type: detail.selectedOption }))}
                options={SECRET_TYPE_OPTIONS}
              />
            </FormField>
            <FormField label="Payload / Secret Value" description="Leave it empty to give the payload later">
              <Textarea
                value={secretForm.payload}
                onChange={({ detail }) => setSecretForm(f => ({ ...f, payload: detail.value }))}
                placeholder="Enter password, secret key, or certificate contents"
                rows={5}
              />
            </FormField>
            <SpaceBetween direction="horizontal" size="m">
              <FormField label="Algorithm (Optional)">
                <Input
                  value={secretForm.algorithm}
                  onChange={({ detail }) => setSecretForm(f => ({ ...f, algorithm: detail.value }))}
                />
              </FormField>
              <FormField label="Bit Length (Optional)">
                <Input
                  value={secretForm.bit_length}
                  onChange={({ detail }) => setSecretForm(f => ({ ...f, bit_length: detail.value }))}
                />
              </FormField>
            </SpaceBetween>
            <FormField label="Expires (Optional)" description="After this time the secret is gone for users; services still read keys they use.">
              <input
                type="datetime-local"
                value={secretForm.expiration}
                onChange={e => setSecretForm(f => ({ ...f, expiration: e.target.value }))}
              />
            </FormField>
            <FormField label="Metadata (Optional)" description="KEY=VALUE, one per line">
              <Textarea
                value={secretForm.metadata}
                onChange={({ detail }) => setSecretForm(f => ({ ...f, metadata: detail.value }))}
                rows={2}
              />
            </FormField>
          </SpaceBetween>
        </Modal>
      )}

      {/* Modal: generate a key or a key pair (an order) */}
      {showOrder && (
        <Modal
          visible
          onDismiss={() => setShowOrder(false)}
          header="Generate a key"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setShowOrder(false)}>Cancel</Button>
                <Button variant="primary" loading={ordering} onClick={handleOrder}>Generate</Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {orderError && <Box color="text-status-error">{orderError}</Box>}
            <FormField label="What to generate">
              <Select
                selectedOption={orderForm.kind === 'key'
                  ? { value: 'key', label: 'Symmetric key (AES)' } : { value: 'asymmetric', label: 'RSA key pair' }}
                onChange={({ detail }) => setOrderForm(f => ({
                  ...f, kind: detail.selectedOption.value, bits: detail.selectedOption.value === 'key' ? '256' : '2048' }))}
                options={[{ value: 'key', label: 'Symmetric key (AES)' }, { value: 'asymmetric', label: 'RSA key pair' }]}
              />
            </FormField>
            <FormField label="Name" description={orderForm.kind === 'key' ? undefined : 'Makes NAME-public and NAME-private secrets and an RSA container'}>
              <Input value={orderForm.name} onChange={({ detail }) => setOrderForm(f => ({ ...f, name: detail.value }))} autoFocus />
            </FormField>
            <FormField label="Size">
              <Select
                selectedOption={(orderForm.kind === 'key' ? KEY_BITS : RSA_BITS).find(o => o.value === orderForm.bits)}
                onChange={({ detail }) => setOrderForm(f => ({ ...f, bits: detail.selectedOption.value }))}
                options={orderForm.kind === 'key' ? KEY_BITS : RSA_BITS}
              />
            </FormField>
            {orderForm.kind === 'asymmetric' && (
              <FormField label="Pass phrase (Optional)" description="Encrypts the private key; it is stored as a secret too">
                <Input type="password" value={orderForm.passphrase}
                  onChange={({ detail }) => setOrderForm(f => ({ ...f, passphrase: detail.value }))} />
              </FormField>
            )}
          </SpaceBetween>
        </Modal>
      )}

      {/* Details of a secret or a container */}
      {viewSecret && (
        <KeyManagerDetail kind="secret" item={viewSecret} onClose={() => setViewSecret(null)} onChanged={loadSecrets} />
      )}
      {viewContainer && (
        <KeyManagerDetail kind="container" item={viewContainer} onClose={() => setViewContainer(null)} onChanged={loadContainers} />
      )}

      {/* Modal: Create Container */}
      {showCreateContainer && (
        <Modal
          visible
          onDismiss={() => setShowCreateContainer(false)}
          header="Create Secret Container"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setShowCreateContainer(false)}>Cancel</Button>
                <Button variant="primary" loading={creatingContainer} onClick={handleCreateContainer}>
                  Create container
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {containerError && <Box color="text-status-error">{containerError}</Box>}
            <FormField label="Container Name">
              <Input
                value={containerForm.name}
                onChange={({ detail }) => setContainerForm(f => ({ ...f, name: detail.value }))}
                placeholder="tls-ssl-bundle"
                autoFocus
              />
            </FormField>
            <FormField label="Container Type">
              <Select
                selectedOption={containerForm.container_type}
                onChange={({ detail }) => setContainerForm(f => ({ ...f, container_type: detail.selectedOption, picks: {} }))}
                options={CONTAINER_TYPE_OPTIONS}
              />
            </FormField>
            {CONTAINER_ROLES[containerForm.container_type.value] ? (
              [...CONTAINER_ROLES[containerForm.container_type.value].required, ...CONTAINER_ROLES[containerForm.container_type.value].optional].map(role => {
                const required = CONTAINER_ROLES[containerForm.container_type.value].required.includes(role)
                return (
                  <FormField key={role} label={`${role}${required ? '' : ' (Optional)'}`}>
                    <Select
                      selectedOption={containerForm.picks[role] || null}
                      onChange={({ detail }) => setContainerForm(f => ({ ...f, picks: { ...f.picks, [role]: detail.selectedOption } }))}
                      options={secrets.map(s => ({ value: s.id, label: s.name, description: s.secret_type }))}
                      placeholder="Choose a secret"
                    />
                  </FormField>
                )
              })
            ) : (
              <FormField label="Select Secrets to Group">
                <Multiselect
                  selectedOptions={containerForm.selectedSecrets}
                  onChange={({ detail }) => setContainerForm(f => ({ ...f, selectedSecrets: detail.selectedOptions }))}
                  options={secrets.map(s => ({ value: s.id, label: s.name, description: s.secret_type }))}
                  placeholder="Choose secrets"
                />
              </FormField>
            )}
          </SpaceBetween>
        </Modal>
      )}

      {/* Delete Modals */}
      {deleteSecretModal && (
        <DeleteModal
          visible
          itemCount={selectedSecrets.length}
          itemName={selectedSecrets.length === 1 ? selectedSecrets[0].name : undefined}
          title="Delete Secret"
          loading={deletingSecret}
          onDismiss={() => setDeleteSecretModal(false)}
          onConfirm={handleDeleteSecrets}
        />
      )}

      {deleteContainerModal && (
        <DeleteModal
          visible
          itemCount={selectedContainers.length}
          itemName={selectedContainers.length === 1 ? selectedContainers[0].name : undefined}
          title="Delete Secret Container"
          loading={deletingContainer}
          onDismiss={() => setDeleteContainerModal(false)}
          onConfirm={handleDeleteContainers}
        />
      )}
    </ContentLayout>
  )
}
