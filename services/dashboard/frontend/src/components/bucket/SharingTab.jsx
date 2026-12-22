import { useCallback, useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { BoolStatus, TableEmpty } from '../common.jsx'
import { aclBody, aclRows } from '../../utils/objects.js'

const KINDS = [{ value: 'project', label: 'Project' }, { value: 'user', label: 'User' }]

function ShareModal({ rows, save, onDismiss }) {
  const [kind, setKind] = useState(KINDS[0])
  const [id, setId] = useState('')
  const [read, setRead] = useState(true)
  const [write, setWrite] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    if (!id.trim() || !(read || write)) { setError('Enter an id, and choose what it may do.'); return }
    setLoading(true); setError('')
    try {
      await save([...rows.filter(r => !(r.kind === kind.value && r.id === id.trim())), { kind: kind.value, id: id.trim(), read, write }])
      onDismiss()
    } catch (e) { setError(e.message); setLoading(false) }
  }

  return (
    <Modal visible onDismiss={onDismiss} header="Share bucket" footer={
      <Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={onDismiss}>Cancel</Button>
        <Button variant="primary" loading={loading} onClick={submit} data-testid="share-submit">Share</Button>
      </SpaceBetween></Box>
    }>
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <FormField label="Share with"><Select selectedOption={kind} options={KINDS} onChange={({ detail }) => setKind(detail.selectedOption)} controlId="share-kind" /></FormField>
        <FormField label={`${kind.label} id`} description="The id, not the name: names are not unique in the cloud."><Input value={id} onChange={({ detail }) => setId(detail.value)} controlId="share-id" /></FormField>
        <Checkbox checked={read} onChange={({ detail }) => setRead(detail.checked)}>Read: list and download objects</Checkbox>
        <Checkbox checked={write} onChange={({ detail }) => setWrite(detail.checked)}>Write: upload, replace and delete objects</Checkbox>
      </SpaceBetween>
    </Modal>
  )
}

export default function SharingTab({ bucket, onChange }) {
  const toast = useToast()
  const [rows, setRows] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState([])
  const [sharing, setSharing] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    api.getBucketAcl(bucket.id).then(a => setRows(aclRows(a))).catch(e => toast(e.message, 'error')).finally(() => setLoading(false))
  }, [bucket.id, toast])
  useEffect(() => { load() }, [load])

  const save = async (next) => { setRows(aclRows(await api.setBucketAcl(bucket.id, aclBody(next)))); setSelected([]) }
  const attempt = async (action, done) => { try { await action(); toast(done, 'success') } catch (e) { toast(e.message, 'error') } }
  const isPublic = bucket.visibility === 'public-read'

  return (
    <SpaceBetween size="l">
      <Table
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy={r => `${r.kind} ${r.id}`}
        ariaLabels={{ selectionGroupLabel: 'Select', allItemsSelectionLabel: () => 'Select all', itemSelectionLabel: (_, r) => `${r.kind} ${r.id}` }}
        columnDefinitions={[
          { id: 'kind', header: 'Kind', cell: r => (r.kind === 'project' ? 'Project' : 'User') },
          { id: 'id', header: 'Id', cell: r => r.id, isRowHeader: true },
          { id: 'read', header: 'Read', cell: r => <BoolStatus value={r.read} /> },
          { id: 'write', header: 'Write', cell: r => <BoolStatus value={r.write} /> },
        ]}
        items={rows}
        loading={loading}
        loadingText="Loading"
        empty={<TableEmpty title="Not shared" description="Only this project reaches the bucket." />}
        header={
          <Header
            variant="h2"
            description={`They find the bucket under "Shared with me", or by its id: ${bucket.id}`}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button disabled={!selected.length} onClick={() => attempt(() => save(rows.filter(r => !selected.includes(r))), 'Access removed')}>Remove</Button>
                <Button onClick={() => setSharing(true)} data-testid="share-open">Share</Button>
              </SpaceBetween>
            }
          >
            Projects and users
          </Header>
        }
      />
      <Container header={
        <Header variant="h2" actions={
          <Button onClick={() => attempt(async () => { await api.updateBucket(bucket.id, { visibility: isPublic ? 'private' : 'public-read' }); onChange() },
            isPublic ? 'The bucket is private' : 'The bucket is public')}>{isPublic ? 'Make private' : 'Make public'}</Button>
        }>Public access</Header>
      }>
        {isPublic ? 'Everybody can list and download the objects, without a login.' : 'Nobody can read the objects without a login or a signed URL.'}
      </Container>
      <Container header={
        <Header variant="h2" actions={
          <Button onClick={() => attempt(() => api.cancelSignedUrls(bucket.id), 'All signed URLs of the bucket are cancelled')}>Cancel all signed URLs</Button>
        }>Signed URLs</Header>
      }>
        A signed URL opens one object without a login, for at most 7 days. Create one from the list of objects. They can only be cancelled all together.
      </Container>
      {sharing && <ShareModal rows={rows} save={save} onDismiss={() => setSharing(false)} />}
    </SpaceBetween>
  )
}
