import { useEffect, useState, useCallback } from 'react'
import { useParams } from 'react-router-dom'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { PageLoading } from '../components/common.jsx'
import ObjectsTab from '../components/bucket/ObjectsTab.jsx'
import SettingsTab from '../components/bucket/SettingsTab.jsx'
import SharingTab from '../components/bucket/SharingTab.jsx'
import VersionsTab from '../components/bucket/VersionsTab.jsx'
import { sizeText } from '../utils/objects.js'

const ofLimit = (used, limit) => (limit === null || limit === undefined ? used : `${used} of ${limit}`)

function overview(b) {
  if (b.access) {   // shared by another project: this is all it shows of itself
    return [{ label: 'Owner project', value: b.project_id }, { label: 'You may', value: b.access.join(' and ') }, { label: 'Endpoint URL', value: b.endpoint_url || '-' }]
  }
  return [
    { label: 'Visibility', value: b.visibility },
    { label: 'Bucket type', value: b.bucket_type?.name || '-' },
    { label: 'Versioning', value: b.versioning },
    { label: 'Objects', value: ofLimit(b.object_count, b.max_objects) },
    { label: 'Size', value: ofLimit(sizeText(b.size_bytes + b.other_bytes), b.max_bytes === null ? null : sizeText(b.max_bytes)) },
    { label: 'Of that in old versions and unfinished uploads', value: sizeText(b.other_bytes) },
    { label: 'Id', value: b.id },
    { label: 'Endpoint URL', value: b.endpoint_url || '-' },
  ]
}

export default function BucketDetailPage() {
  const { name } = useParams()   // of a shared bucket: its id
  const toast = useToast()
  const [bucket, setBucket] = useState(null)
  const [loading, setLoading] = useState(true)
  const [tab, setTab] = useState('objects')

  const load = useCallback(() => api.getBucket(encodeURIComponent(name)).then(setBucket).catch(e => toast(e.message, 'error')).finally(() => setLoading(false)), [name, toast])
  useEffect(() => { load() }, [load])

  if (loading) return <PageLoading text="Loading bucket" />
  if (!bucket) return <Box variant="h2">Bucket not found</Box>

  const own = !bucket.access
  const canWrite = own || bucket.access.includes('write')
  const canRead = own || bucket.access.includes('read')
  const tabs = [
    canRead && { id: 'objects', label: 'Objects', content: <ObjectsTab bucket={bucket} own={own} canWrite={canWrite} onChange={load} /> },
    own && bucket.versioning !== 'off' && { id: 'versions', label: 'Versions', content: <VersionsTab bucket={bucket} onChange={load} /> },
    own && { id: 'sharing', label: 'Access', content: <SharingTab bucket={bucket} onChange={load} /> },
    own && { id: 'settings', label: 'Settings', content: <SettingsTab bucket={bucket} onChange={load} /> },
  ].filter(Boolean)

  return (
    <ContentLayout header={<Header variant="h1" actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh bucket" />}>{bucket.name}</Header>}>
      <SpaceBetween size="l">
        <Container header={<Header variant="h2">Overview</Header>}>
          <KeyValuePairs columns={4} items={overview(bucket)} />
        </Container>
        {tabs.length ? <Tabs tabs={tabs} activeTabId={tab} onChange={({ detail }) => setTab(detail.activeTabId)} />
          : <Box>This bucket is shared with you for writing only: upload with the CLI or the API, by the id of the bucket.</Box>}
      </SpaceBetween>
    </ContentLayout>
  )
}
