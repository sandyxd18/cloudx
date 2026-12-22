import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Checkbox from '@cloudscape-design/components/checkbox'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import FormPage from '../components/FormPage.jsx'

const VISIBILITY_OPTIONS = [
  { value: 'private', label: 'Private (the project, and those it shares the bucket with)' },
  { value: 'public-read', label: 'Public read (everybody can list and download objects)' },
]

export default function BucketCreatePage() {
  const navigate = useNavigate()
  const toast = useToast()
  const [form, setForm] = useState({ name: '', visibility: VISIBILITY_OPTIONS[0], type: null, versioning: false })
  const [types, setTypes] = useState([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    api.getBucketTypes().then(r => {
      const options = r.bucket_types.map(t => ({ value: t.id, label: t.name, description: t.description || undefined, tags: t.is_default ? ['default'] : undefined }))
      setTypes(options)
      setForm(f => ({ ...f, type: options.find(o => o.tags) || options[0] || null }))
    }).catch(() => {})   // the API then takes the default type
  }, [])

  const back = () => navigate('/object-store')

  const submit = async () => {
    if (!form.name.trim()) { setError('Bucket name is required.'); return }
    setLoading(true); setError('')
    try {
      const bucket = await api.createBucket({
        name: form.name.trim(),
        visibility: form.visibility.value,
        ...(form.type ? { bucket_type_id: form.type.value } : {}),
      })
      if (form.versioning) await api.updateBucket(bucket.id, { versioning: 'enabled' })
      toast('Bucket created successfully', 'success')
      back()
    } catch (e) {
      setError(e.message)
    } finally {
      setLoading(false)
    }
  }

  return (
    <FormPage
      title="Create bucket"
      description="Create an object storage bucket for files and binary objects."
      error={error}
      loading={loading}
      submitText="Create bucket"
      submitTestId="bucket-create-submit"
      onCancel={back}
      onSubmit={submit}
    >
      <Container>
        <SpaceBetween size="l">
          <FormField label="Bucket name" description="3 to 63 lowercase letters, digits and hyphens. Unique in the project.">
            <Input
              value={form.name}
              onChange={({ detail }) => setForm(f => ({ ...f, name: detail.value }))}
              placeholder="my-bucket"
              controlId="bucket-name"
              autoFocus
            />
          </FormField>
          <FormField label="Visibility" description="Access permissions for objects inside this bucket.">
            <Select
              selectedOption={form.visibility}
              onChange={({ detail }) => setForm(f => ({ ...f, visibility: detail.selectedOption }))}
              options={VISIBILITY_OPTIONS}
              controlId="bucket-visibility"
            />
          </FormField>
          <FormField label="Bucket type" description="Where the content is kept.">
            <Select
              selectedOption={form.type}
              onChange={({ detail }) => setForm(f => ({ ...f, type: detail.selectedOption }))}
              options={types}
              placeholder="Default type"
              controlId="bucket-type"
            />
          </FormField>
          <Checkbox checked={form.versioning} onChange={({ detail }) => setForm(f => ({ ...f, versioning: detail.checked }))}
            description="What is replaced or deleted stays as an old version, and uses space.">
            Keep old versions
          </Checkbox>
        </SpaceBetween>
      </Container>
    </FormPage>
  )
}
