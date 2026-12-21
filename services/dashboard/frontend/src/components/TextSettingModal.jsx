import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { useToast } from '../context.jsx'

/** Set or clear one text setting of an object. `save(textOrNull)` makes the API call. */
export default function TextSettingModal({ title, label, current, description, placeholder, save, onDismiss, onDone }) {
  const toast = useToast()
  const [value, setValue] = useState(current || '')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    setLoading(true); setError('')
    try {
      await save(value.trim() || null)
      toast(value.trim() ? `${label} set` : `${label} removed`, 'success')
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
            <Button variant="primary" loading={loading} onClick={submit} data-testid="text-setting-submit">Apply</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label={label} description={description}>
            <Input value={value} onChange={({ detail }) => setValue(detail.value)} placeholder={placeholder} data-testid="text-setting-input" />
          </FormField>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}
