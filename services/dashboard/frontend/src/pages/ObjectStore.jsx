import { useEffect, useState, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Link from '@cloudscape-design/components/link'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { sizeText } from '../utils/objects.js'
import { PageLoading, TableEmpty, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

const holds = (b) => b.object_count > 0 || b.other_bytes > 0

export default function ObjectStorePage() {
  const navigate = useNavigate()
  const toast = useToast()
  const [loading, setLoading] = useState(true)
  const [buckets, setBuckets] = useState([])
  const [types, setTypes] = useState([])
  const [shared, setShared] = useState([])
  const [usage, setUsage] = useState(null)
  const [selected, setSelected] = useState([])
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [b, t, s, u] = await Promise.allSettled([
        api.getBuckets(),
        api.getBucketTypes(),
        api.getSharedBuckets(),
        api.getObjectUsage(),
      ])
      setBuckets(b.status === 'fulfilled' ? (b.value.buckets || []) : [])
      setTypes(t.status === 'fulfilled' ? (t.value.bucket_types || []) : [])
      setShared(s.status === 'fulfilled' ? s.value.buckets : [])
      setUsage(u.status === 'fulfilled' ? u.value : null)   // a domain token has none
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setLoading(false)
    }
  }, [toast])

  useEffect(() => { load() }, [load])

  const one = selected.length === 1 ? selected[0] : null

  const toggleVisibility = async (b) => {
    const next = b.visibility === 'public-read' ? 'private' : 'public-read'
    try {
      await api.updateBucket(b.id, { visibility: next })
      toast(`Visibility set to ${next}`, 'success')
      load()
    } catch (e) {
      toast(e.message, 'error')
    }
  }

  const deleteSelected = async () => {
    if (!selected.length) return
    setDeleting(true)
    let deletedCount = 0
    let lastError = null
    for (const b of selected) {
      try {
        await api.deleteBucket(b.id, holds(b))   // the dialog asked for its objects
        deletedCount++
      } catch (e) {
        lastError = e
      }
    }
    setDeleting(false)
    setDeleteModal(false)
    setSelected([])
    if (lastError && deletedCount === 0) {
      toast(lastError.message || 'Failed to delete bucket', 'error')
    } else {
      toast(`${deletedCount} bucket(s) deleted`, 'success')
    }
    load()
  }

  if (loading && !buckets.length && !types.length) return <PageLoading text="Loading object store" />

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(buckets.length, selected.length)}
          description={usage ? `The project uses ${sizeText(usage.bytes)}${usage.max_bytes === null ? '' : ` of ${sizeText(usage.max_bytes)}`} in ${usage.buckets}${usage.max_buckets === null ? '' : ` of ${usage.max_buckets}`} buckets` : 'Buckets of files: private to the project, or readable by everybody'}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh object store" />
              <ButtonDropdown
                disabled={!selected.length}
                items={[
                  { id: 'visibility', text: one?.visibility === 'public-read' ? 'Make private' : 'Make public', disabled: !one },
                  { id: 'delete', text: 'Delete bucket' },
                ]}
                onItemClick={({ detail }) => {
                  if (detail.id === 'delete') setDeleteModal(true)
                  else if (detail.id === 'visibility' && one) toggleVisibility(one)
                }}
              >
                Actions
              </ButtonDropdown>
              <Button variant="primary" onClick={() => navigate('/object-store/create')}>
                Create bucket
              </Button>
            </SpaceBetween>
          }
        >
          Object Store
        </Header>
      }
    >
      <SpaceBetween size="l">
      <Table
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy="name"
        columnDefinitions={[
          {
            id: 'name',
            header: 'Name',
            cell: item => (
              <Link href={`/object-store/buckets/${item.name}`} onFollow={(e) => { e.preventDefault(); navigate(`/object-store/buckets/${item.name}`) }}>
                {item.name}
              </Link>
            ),
            sortingField: 'name',
          },
          {
            id: 'type',
            header: 'Bucket Type',
            cell: item => item.bucket_type?.name || types.find(t => t.id === item.bucket_type_id)?.name || item.bucket_type_id || 'default',
          },
          { id: 'visibility', header: 'Visibility', cell: item => item.visibility },
          { id: 'objects', header: 'Objects', cell: item => item.object_count ?? 0 },
          { id: 'versioning', header: 'Versioning', cell: item => item.versioning },
          { id: 'size', header: 'Size', cell: item => sizeText(item.size_bytes + item.other_bytes) },
          { id: 'status', header: 'Status', cell: item => item.status || 'active' },
        ]}
        items={buckets}
        loading={loading}
        loadingText="Loading buckets"
        empty={<TableEmpty title="No buckets" description="Create a bucket to get started." />}
        header={<Header variant="h2">Buckets</Header>}
      />
      {shared.length > 0 && (
        <Table
          trackBy="id"
          columnDefinitions={[
            {
              id: 'name',
              header: 'Name',
              isRowHeader: true,
              cell: item => (
                <Link href={`/object-store/buckets/${item.id}`} onFollow={(e) => { e.preventDefault(); navigate(`/object-store/buckets/${item.id}`) }}>
                  {item.name}
                </Link>
              ),
            },
            { id: 'project', header: 'Owner project', cell: item => item.project_id },
            { id: 'access', header: 'You may', cell: item => item.access.join(' and ') },
            { id: 'id', header: 'Id', cell: item => item.id },
          ]}
          items={shared}
          header={<Header variant="h2" counter={`(${shared.length})`} description="Buckets of other projects">Shared with me</Header>}
        />
      )}
      </SpaceBetween>
      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete Bucket"
          requireCheckbox={selected.some(holds)}
          checkboxLabel="Delete all objects, old versions and unfinished uploads in them too, for good."
          loading={deleting}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
