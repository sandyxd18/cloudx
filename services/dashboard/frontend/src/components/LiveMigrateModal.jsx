import { useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../api.js'
import { useToast } from '../context.jsx'

const AUTOMATIC = { value: '', label: 'Automatic', description: 'The scheduler picks a node' }

// Moves a running server to another compute node without stopping it (POST /servers/{id}/live-migrate).
export default function LiveMigrateModal({ server, onDismiss, onDone }) {
  const toast = useToast()
  const [hosts, setHosts] = useState([])
  const [target, setTarget] = useState(AUTOMATIC)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    api.getComputeServices()
      .then(r => setHosts((r?.services || []).filter(s => s.host !== server.host && s.status === 'enabled' && !s.forced_down).map(s => s.host)))
      .catch(() => setHosts([]))  // the scheduler can still pick one
  }, [server.host])

  const submit = async () => {
    setLoading(true); setError('')
    try {
      const r = await api.liveMigrateServer(server.id, target.value)
      toast(`Live migration of ${server.name} to ${r?.to || 'another node'} started`, 'success')
      onDone(); onDismiss()
    } catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={`Live migrate ${server.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="live-migrate-submit">Migrate</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <Box>
            The server keeps running while it moves from <b>{server.host || 'its node'}</b>; the network pauses for about a second.
            A server with a local LVM volume on its node cannot be moved live.
          </Box>
          <FormField label="Target node">
            <Select
              selectedOption={target}
              onChange={({ detail }) => setTarget(detail.selectedOption)}
              options={[AUTOMATIC, ...hosts.map(h => ({ value: h, label: h }))]}
              controlId="live-migrate-target"
            />
          </FormField>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}
