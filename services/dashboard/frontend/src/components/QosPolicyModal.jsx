import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { useToast } from '../context.jsx'

/**
 * Pick the QoS policy of a port, network, floating IP or router.
 * `save(policyIdOrNull)` makes the API call; `description` says what the policy does to this kind of object.
 */
export default function QosPolicyModal({ title, current, policies, description, save, onDismiss, onDone }) {
  const toast = useToast()
  const options = [{ value: '', label: 'No policy' }, ...policies.map(p => ({ value: p.id, label: p.name, description: `${p.rules?.length || 0} rule(s)` }))]
  const [policy, setPolicy] = useState(options.find(o => o.value === current) || options[0])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    setLoading(true); setError('')
    try {
      await save(policy.value || null)
      toast(policy.value ? `QoS policy ${policy.label} applied` : 'QoS policy removed', 'success')
      onDone(); onDismiss()
    } catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={title}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="qos-policy-submit">Apply</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label="QoS policy" description={description}>
            <Select selectedOption={policy} onChange={({ detail }) => setPolicy(detail.selectedOption)} options={options} controlId="qos-policy-select" />
          </FormField>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}
