import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'

const DRIVERS = [
  { value: 's3', label: 'S3 (MinIO, Ceph RGW or another S3 store)' },
  { value: 'filesystem', label: 'Filesystem (a directory of the controllers)' },
]
const FIELDS = {
  s3: [
    { id: 'endpoint_url', label: 'Endpoint URL', placeholder: 'http://10.0.0.5:9000', required: true },
    { id: 'access_key', label: 'Access key', required: true },
    { id: 'secret_key', label: 'Secret key', required: true, secret: true },
    { id: 'region', label: 'Region (optional)', placeholder: 'us-east-1' },
  ],
  filesystem: [
    { id: 'root', label: 'Directory (optional)', placeholder: '/var/lib/cloudx/object-store', description: 'With several controllers it must be shared storage.' },
  ],
}

/** Create a bucket type, or change the settings of `type`. */
export default function BucketTypeModal({ type, onDismiss, onDone }) {
  const toast = useToast()
  const [name, setName] = useState(type?.name || '')
  const [driver, setDriver] = useState(DRIVERS.find(d => d.value === type?.driver) || DRIVERS[0])
  // the API answers the secret as stars, and takes stars for "unchanged"; an empty field says the same
  const [config, setConfig] = useState(type ? { ...type.config, secret_key: '' } : {})
  const [description, setDescription] = useState(type?.description || '')
  const [isDefault, setIsDefault] = useState(!!type?.is_default)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const fields = FIELDS[driver.value]

  const submit = async () => {
    const missing = fields.find(f => f.required && !config[f.id] && !(type && f.secret))
    if (!name.trim() || missing) { setError(`${missing ? missing.label : 'Name'} is required.`); return }
    // an emptied setting is taken out of a type that has it (null)
    const settings = Object.fromEntries(fields.filter(f => config[f.id] || (type?.config[f.id] && !f.secret)).map(f => [f.id, config[f.id] || null]))
    setLoading(true); setError('')
    try {
      if (type) {
        await api.updateBucketType(type.id, { config: settings, description, ...(isDefault && !type.is_default ? { is_default: true } : {}) })
      } else {
        await api.createBucketType({ name: name.trim(), driver: driver.value, config: settings, description: description.trim() || null, is_default: isDefault })
      }
      toast(`Bucket type ${name.trim()} saved`, 'success')
      onDone(); onDismiss()
    } catch (e) { setError(e.message); setLoading(false) }
  }

  return (
    <Modal visible onDismiss={onDismiss} header={type ? `Edit ${type.name}` : 'Create bucket type'} footer={
      <Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={onDismiss}>Cancel</Button>
        <Button variant="primary" loading={loading} onClick={submit} data-testid="bucket-type-submit">{type ? 'Save' : 'Create type'}</Button>
      </SpaceBetween></Box>
    }>
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <FormField label="Name"><Input value={name} disabled={!!type} onChange={({ detail }) => setName(detail.value)} placeholder="minio" controlId="bucket-type-name" /></FormField>
        <FormField label="Driver">
          <Select selectedOption={driver} options={DRIVERS} disabled={!!type} onChange={({ detail }) => setDriver(detail.selectedOption)} controlId="bucket-type-driver" />
        </FormField>
        {fields.map(f => (
          <FormField key={f.id} label={f.label} description={type && f.secret ? 'Leave it empty to keep the present one.' : f.description}>
            <Input value={config[f.id] || ''} type={f.secret ? 'password' : 'text'} autoComplete={false} placeholder={f.placeholder}
              onChange={({ detail }) => setConfig(c => ({ ...c, [f.id]: detail.value }))} controlId={`bucket-type-${f.id}`} />
          </FormField>
        ))}
        <FormField label="Description (optional)"><Input value={description} onChange={({ detail }) => setDescription(detail.value)} controlId="bucket-type-description" /></FormField>
        <Checkbox checked={isDefault} disabled={!!type?.is_default} onChange={({ detail }) => setIsDefault(detail.checked)} description="For buckets that name no type.">Default type</Checkbox>
      </SpaceBetween>
    </Modal>
  )
}
