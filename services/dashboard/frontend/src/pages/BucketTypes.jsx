import { useEffect, useState, useCallback } from 'react'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { BoolStatus, TableEmpty, TableNoMatch, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import BucketTypeModal from '../components/bucket/BucketTypeModal.jsx'

export default function BucketTypesPage() {
  const toast = useToast()
  const [types, setTypes]       = useState([])
  const [loading, setLoading]   = useState(true)
  const [filter, setFilter]     = useState('')
  const [selected, setSelected] = useState([])
  const [editing, setEditing]   = useState(undefined)   // null: a new one
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    api.getBucketTypes()
      .then(r => setTypes(r?.bucket_types || r?.items || []))
      .catch(e => toast(e.message, 'error'))
      .finally(() => setLoading(false))
  }, [toast])

  useEffect(() => { load() }, [load])

  const handleDelete = async () => {
    if (!selected.length) return
    setDeleting(true)
    let done = 0
    for (const t of selected) {
      try {
        await api.deleteBucketType(t.id)
        done++
      } catch (e) {
        toast(`${t.name}: ${e.message}`, 'error')
      }
    }
    setDeleting(false)
    setDeleteModal(false)
    setSelected([])
    if (done) toast(`${done} bucket type(s) deleted`, 'success')
    load()
  }

  const q = filter.trim().toLowerCase()
  const filtered = q ? types.filter(t => t.name?.toLowerCase().includes(q) || t.driver?.toLowerCase().includes(q)) : types

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(types.length, selected.length)}
          description="The storage behind the buckets"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh bucket types" />
              <Button disabled={selected.length !== 1} onClick={() => setEditing(selected[0])}>Edit</Button>
              <Button disabled={!selected.length} onClick={() => setDeleteModal(true)}>Delete</Button>
              <Button variant="primary" onClick={() => setEditing(null)} data-testid="bucket-type-create">Create type</Button>
            </SpaceBetween>
          }
        >
          Bucket Types
        </Header>
      }
    >
      <Table
        variant="full-page"
        stickyHeader
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy="id"
        columnDefinitions={[
          { id: 'name', header: 'Name', cell: item => item.name, sortingField: 'name' },
          { id: 'driver', header: 'Driver', cell: item => item.driver },
          { id: 'place', header: 'Place', cell: item => item.config.endpoint_url || item.config.root || '-' },
          { id: 'default', header: 'Default', cell: item => <BoolStatus value={item.is_default} /> },
          { id: 'description', header: 'Description', cell: item => item.description || '-' },
        ]}
        items={filtered}
        loading={loading}
        loadingText="Loading bucket types"
        filter={
          <TextFilter
            filteringText={filter}
            onChange={({ detail }) => setFilter(detail.filteringText)}
            filteringPlaceholder="Filter bucket types"
          />
        }
        empty={
          filter ? (
            <TableNoMatch onClear={() => setFilter('')} />
          ) : (
            <TableEmpty title="No bucket types" description="Create one so that projects can make buckets." />
          )
        }
      />

      {editing !== undefined && <BucketTypeModal type={editing} onDismiss={() => setEditing(undefined)} onDone={() => { setSelected([]); load() }} />}

      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete Bucket Type"
          loading={deleting}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={handleDelete}
        />
      )}
    </ContentLayout>
  )
}
