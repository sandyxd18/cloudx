import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../../api.js'
import { fmtDate } from '../common.jsx'

const METHODS = [{ value: 'GET', label: 'Download this object' }, { value: 'PUT', label: 'Upload this object' }]
const TIMES = [{ value: '3600', label: '1 hour' }, { value: '86400', label: '1 day' }, { value: '604800', label: '7 days' }]

/** A URL for one object that works without a login. */
export default function SignedUrlModal({ bucket, objectKey, onDismiss }) {
  const [key, setKey] = useState(objectKey)
  const [method, setMethod] = useState(METHODS[0])
  const [time, setTime] = useState(TIMES[0])
  const [signed, setSigned] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const change = (set) => (value) => { setSigned(null); set(value) }
  const submit = async () => {
    if (!key) { setError('Enter the key of the object.'); return }
    setLoading(true); setError('')
    try {
      setSigned(await api.createSignedUrl(bucket.id, { key, method: method.value, expires_in: Number(time.value) }))
    } catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header="Create signed URL"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Close</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="sign-submit">Create URL</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <Box variant="p">Everybody who has the URL can use it, without a login, until it ends.</Box>
        <FormField label="Object key"><Input value={key} onChange={({ detail }) => change(setKey)(detail.value)} controlId="sign-key" /></FormField>
        <FormField label="What it allows">
          <Select selectedOption={method} options={METHODS} onChange={({ detail }) => change(setMethod)(detail.selectedOption)} controlId="sign-method" />
        </FormField>
        <FormField label="Valid for">
          <Select selectedOption={time} options={TIMES} onChange={({ detail }) => change(setTime)(detail.selectedOption)} controlId="sign-time" />
        </FormField>
        {signed && (
          <FormField label="Signed URL" description={`Ends ${fmtDate(signed.expires_at)}. ${signed.method === 'PUT' ? 'Send the content with PUT, for example: curl -T file "<URL>"' : ''}`}>
            <Textarea value={signed.url} readOnly rows={4} ariaLabel="Signed URL" />
          </FormField>
        )}
      </SpaceBetween>
    </Modal>
  )
}
