import { useCallback, useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import FormField from '@cloudscape-design/components/form-field'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { aclBody, metadataText, parseMetadata } from '../utils/secrets.js'

const Field = ({ label, children }) => (
  <div>
    <Box variant="awsui-key-label">{label}</Box>
    <Box>{children ?? '—'}</Box>
  </div>
)

// Details of one secret or one container: its fields, who may read it (ACL) and what uses it (consumers).
export default function KeyManagerDetail({ kind, item, onClose, onChanged }) {
  const toast = useToast()
  const isSecret = kind === 'secret'
  const [detail, setDetail] = useState(isSecret ? null : item)
  const [aclDenied, setAclDenied] = useState(false)
  const [usersText, setUsersText] = useState('')
  const [projectAccess, setProjectAccess] = useState(true)
  const [consumers, setConsumers] = useState([])
  const [metaText, setMetaText] = useState('')
  const [newPayload, setNewPayload] = useState('')
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      if (isSecret) {
        const d = await api.getSecret(item.id)
        setDetail(d)
        setMetaText(metadataText(d.metadata))
      }
      setConsumers(await (isSecret ? api.getSecretConsumers(item.id) : api.getContainerConsumers(item.id)))
      try {
        const acl = await (isSecret ? api.getSecretAcl(item.id) : api.getContainerAcl(item.id))
        setUsersText((acl.read.users || []).join('\n'))
        setProjectAccess(acl.read['project-access'] !== false)
        setAclDenied(false)
      } catch {
        setAclDenied(true)   // only the creator or an admin sees and sets it
      }
    } catch (e) {
      toast(e.message, 'error')
    }
  }, [isSecret, item.id, toast])

  useEffect(() => { load() }, [load])

  const run = async (work, done) => {
    setBusy(true)
    try { await work(); toast(done, 'success'); await load(); onChanged?.() } catch (e) { toast(e.message, 'error') } finally { setBusy(false) }
  }

  const saveAcl = () => run(
    () => (isSecret ? api.setSecretAcl : api.setContainerAcl)(item.id, aclBody(usersText, projectAccess)), 'ACL saved')
  const removeAcl = () => run(
    () => (isSecret ? api.deleteSecretAcl : api.deleteContainerAcl)(item.id), 'ACL removed: the whole project reads it again')
  const saveMetadata = () => run(() => api.setSecretMetadata(item.id, parseMetadata(metaText)), 'Metadata saved')
  const savePayload = () => run(async () => { await api.setSecretPayload(item.id, { payload: newPayload }); setNewPayload('') }, 'Payload stored')

  const d = detail || item
  return (
    <Modal
      visible
      size="large"
      onDismiss={onClose}
      header={`${isSecret ? 'Secret' : 'Container'}: ${item.name}`}
      footer={<Box float="right"><Button onClick={onClose}>Close</Button></Box>}
    >
      <SpaceBetween size="l">
        <SpaceBetween direction="horizontal" size="xl">
          <Field label="ID">{d.id}</Field>
          <Field label="Type">{isSecret ? d.secret_type : d.container_type}</Field>
          <Field label="Creator">{d.creator_id}</Field>
          {isSecret && <Field label="Expires">{d.expiration}</Field>}
        </SpaceBetween>

        {isSecret && (
          <>
            <div>
              <Box variant="awsui-key-label">Payload</Box>
              {d.payload ? (
                <SpaceBetween direction="horizontal" size="xs">
                  <Textarea value={d.payload} readOnly rows={4} />
                  <CopyToClipboard textToCopy={d.payload} copyButtonAriaLabel="Copy secret payload"
                    copySuccessText="Payload copied" copyErrorText="Failed to copy" />
                </SpaceBetween>
              ) : detail && (
                <SpaceBetween size="xs">
                  <Box color="text-status-inactive">
                    {d.has_payload ? 'The policy does not let you read the payload.' : 'No payload yet: it can be given once.'}
                  </Box>
                  {!d.has_payload && (
                    <SpaceBetween direction="horizontal" size="xs">
                      <Textarea value={newPayload} onChange={({ detail: x }) => setNewPayload(x.value)} rows={3} placeholder="Payload" />
                      <Button disabled={!newPayload || busy} onClick={savePayload}>Store payload</Button>
                    </SpaceBetween>
                  )}
                </SpaceBetween>
              )}
            </div>
            <FormField label="Metadata (KEY=VALUE per line)">
              <SpaceBetween direction="horizontal" size="xs">
                <Textarea value={metaText} onChange={({ detail: x }) => setMetaText(x.value)} rows={3} />
                <Button disabled={busy} onClick={saveMetadata}>Save metadata</Button>
              </SpaceBetween>
            </FormField>
          </>
        )}

        {!isSecret && (
          <Table
            variant="embedded"
            trackBy="secret_id"
            items={(d.secret_refs || []).map(r => (typeof r === 'string' ? { name: '', secret_id: r } : r))}
            columnDefinitions={[
              { id: 'name', header: 'Role', cell: r => r.name || '—' },
              { id: 'secret', header: 'Secret', cell: r => r.secret_id },
            ]}
            empty={<Box color="text-status-inactive">No secrets</Box>}
          />
        )}

        <SpaceBetween size="xs">
          <Box variant="h4">Who may read it</Box>
          {aclDenied ? (
            <Alert type="info">Only the creator, an admin or a domain admin can see and change the ACL.</Alert>
          ) : (
            <>
              <Checkbox checked={projectAccess} onChange={({ detail: x }) => setProjectAccess(x.checked)}>
                Every member of the project
              </Checkbox>
              <FormField label="User ids that may read it, from any project (one per line)"
                description="Without project access only the creator, these users and admins read it.">
                <Textarea value={usersText} onChange={({ detail: x }) => setUsersText(x.value)} rows={3} />
              </FormField>
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="primary" disabled={busy} onClick={saveAcl}>Save ACL</Button>
                <Button disabled={busy} onClick={removeAcl}>Remove ACL</Button>
              </SpaceBetween>
            </>
          )}
        </SpaceBetween>

        <Table
          variant="embedded"
          trackBy="id"
          header={<Box variant="h4">Consumers</Box>}
          items={consumers}
          columnDefinitions={[
            { id: 'service', header: 'Service', cell: c => c.service },
            { id: 'type', header: 'Resource', cell: c => `${c.resource_type} ${c.resource_id}` },
            { id: 'url', header: 'URL', cell: c => c.resource_url || '—' },
          ]}
          empty={<Box color="text-status-inactive">Nothing uses it: it can be deleted.</Box>}
        />
      </SpaceBetween>
    </Modal>
  )
}
