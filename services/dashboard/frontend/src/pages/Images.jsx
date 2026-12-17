import { useEffect, useState, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import FormField from '@cloudscape-design/components/form-field'
import Link from '@cloudscape-design/components/link'
import Modal from '@cloudscape-design/components/modal'
import Pagination from '@cloudscape-design/components/pagination'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import { CONVERT_FORMATS, convertBlocker, isEncrypted } from '../utils/images.js'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { ResourceStatus, BoolStatus, TableEmpty, TableNoMatch, fmtBytes, shortId, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

const PAGE_SIZE = 15

const VISIBILITIES = [
  { value: 'public',  label: 'Public' },
  { value: 'private', label: 'Private' },
]

// ── Convert modal ────────────────────────────────────────────────────────────
function ConvertModal({ image, onDismiss, onDone }) {
  const toast = useToast()
  const choices = CONVERT_FORMATS.filter(f => f.value !== image.disk_format)
  const [format, setFormat] = useState(choices[0])
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    setBusy(true)
    try {
      await api.convertImage(image.id, format.value)
      toast(`Converting ${image.name} to ${format.label}; it stays usable in its old format until then`, 'success')
      onDone()
    } catch (e) {
      toast(e.message, 'error')
      setBusy(false)
    }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header={`Convert ${image.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={busy} onClick={submit} data-testid="image-convert-submit">Convert</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        <Box>
          The image is now <b>{(image.disk_format || '').toUpperCase()}</b>. The conversion runs in the background; the
          image shows <i>converting</i> until it ends, and keeps its format with the reason if it fails.
        </Box>
        <FormField label="Convert to">
          <Select selectedOption={format} onChange={({ detail }) => setFormat(detail.selectedOption)} options={choices}
                  ariaLabel="Target disk format" />
        </FormField>
      </SpaceBetween>
    </Modal>
  )
}

// ── Page ─────────────────────────────────────────────────────────────────────
export default function ImagesPage() {
  const navigate = useNavigate()
  const toast = useToast()
  const [images, setImages]   = useState([])
  const [loading, setLoading] = useState(true)
  const [filter, setFilter]   = useState('')
  const [visFilter, setVisFilter] = useState({ value: '', label: 'All visibility' })
  const [page, setPage]       = useState(1)
  const [selected, setSelected] = useState([])
  const [deleteModal, setDeleteModal] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [converting, setConverting] = useState(null)

  const load = useCallback(() => {
    setLoading(true)
    api.getImages()
      .then(r => setImages(r?.items || []))
      .catch(e => toast(e.message, 'error'))
      .finally(() => setLoading(false))
  }, [toast])

  useEffect(() => { load() }, [load])

  // a conversion ends in the background: look again while one runs
  const anyConverting = images.some(i => String(i.status).toLowerCase() === 'converting')
  useEffect(() => {
    if (!anyConverting) return undefined
    const timer = setInterval(() => {
      api.getImages().then(r => setImages(r?.items || [])).catch(() => {})
    }, 5000)
    return () => clearInterval(timer)
  }, [anyConverting])

  // the selected row as last loaded: its status changes while a conversion runs
  const one = selected.length === 1 ? (images.find(i => i.id === selected[0].id) || selected[0]) : null
  const blocker = convertBlocker(one)

  const deleteSelected = async () => {
    if (!selected.length) return
    setDeleting(true)
    for (const img of selected) {
      try { await api.deleteImage(img.id) } catch { /* continue */ }
    }
    setDeleting(false)
    setDeleteModal(false)
    setSelected([])
    toast(`${selected.length} image(s) deleted`, 'success')
    load()
  }

  const toggleActive = async (img) => {
    try {
      if (String(img.status).toUpperCase() === 'ACTIVE') {
        await api.deactivateImage(img.id); toast('Image deactivated', 'success')
      } else {
        await api.reactivateImage(img.id); toast('Image reactivated', 'success')
      }
      load()
    } catch (e) { toast(e.message, 'error') }
  }

  const toggleVisibility = async (img) => {
    const next = img.visibility === 'public' ? 'private' : 'public'
    try {
      await api.updateImage(img.id, { visibility: next })
      toast(`Visibility set to ${next}`, 'success')
      load()
    } catch (e) { toast(e.message, 'error') }
  }

  const q = filter.trim().toLowerCase()
  const filtered = images.filter(i => {
    const matchText = !q || i.name?.toLowerCase().includes(q) || i.disk_format?.toLowerCase().includes(q)
    const matchVis  = !visFilter.value || i.visibility === visFilter.value
    return matchText && matchVis
  })
  const pageItems = filtered.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          counter={counterText(images.length, selected.length)}
          description="Boot images available to launch instances from"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} data-testid="refresh-images" ariaLabel="Refresh images" />
              <ButtonDropdown
                disabled={!selected.length}
                items={[
                  { id: 'launch',     text: 'Launch instance from image', disabled: !one },
                  { id: 'visibility', text: one?.visibility === 'public' ? 'Make private' : 'Make public', disabled: !one },
                  { id: 'active',     text: String(one?.status).toUpperCase() === 'ACTIVE' ? 'Deactivate' : 'Reactivate', disabled: !one },
                  { id: 'convert',    text: 'Convert disk format', disabled: Boolean(blocker), disabledReason: blocker || undefined },
                  { id: 'delete',     text: 'Delete' },
                ]}
                onItemClick={({ detail }) => {
                  if (detail.id === 'delete') setDeleteModal(true)
                  else if (detail.id === 'visibility' && one) toggleVisibility(one)
                  else if (detail.id === 'active' && one) toggleActive(one)
                  else if (detail.id === 'convert' && one) setConverting(one)
                  else if (detail.id === 'launch') navigate('/servers')
                }}
              >
                Actions
              </ButtonDropdown>
              <Button variant="primary" onClick={() => navigate('/images/create')} data-testid="upload-image-btn">
                Upload image
              </Button>
            </SpaceBetween>
          }
        >
          Images
        </Header>
      }
    >
      <Table
        variant="full-page"
        stickyHeader
        loading={loading}
        loadingText="Loading images"
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        items={pageItems}
        trackBy="id"
        columnDefinitions={[
          {
            id: 'name',
            header: 'Image name',
            cell: item => (
              <SpaceBetween size="xxxs">
                <Link href={`/images/${item.id}`} onFollow={(e) => { e.preventDefault(); navigate(`/images/${item.id}`) }}>
                  {item.name}
                </Link>
                <Box variant="small" color="text-body-secondary">{shortId(item.id, 16)}</Box>
              </SpaceBetween>
            ),
            isRowHeader: true,
            sortingField: 'name',
          },
          {
            id: 'status',
            header: 'Status',
            cell: item => (
              <SpaceBetween size="xxxs">
                <ResourceStatus status={item.status} />
                {item.properties?.conversion_error && (
                  <Box variant="small" color="text-status-error">Conversion failed: {item.properties.conversion_error}</Box>
                )}
              </SpaceBetween>
            ),
            sortingField: 'status',
          },
          { id: 'visibility', header: 'Visibility', cell: item => <BoolStatus value={item.visibility === 'public'} trueText="Public" falseText="Private" /> },
          { id: 'disk_format', header: 'Disk format', cell: item => item.disk_format || '—' },
          { id: 'encrypted', header: 'Encryption', cell: item => (isEncrypted(item) ? <StatusIndicator type="success">Encrypted</StatusIndicator> : '—') },
          { id: 'container', header: 'Container format', cell: item => item.container_format || '—' },
          { id: 'size', header: 'Size', cell: item => fmtBytes(item.size) },
          { id: 'owner', header: 'Owner', cell: item => item.owner || item.project_id || '—' },
        ]}
        filter={
          <SpaceBetween direction="horizontal" size="xs">
            <TextFilter
              filteringText={filter}
              filteringPlaceholder="Find images"
              filteringAriaLabel="Filter images"
              countText={`${filtered.length} matches`}
              onChange={({ detail }) => { setFilter(detail.filteringText); setPage(1) }}
            />
            <Select
              selectedOption={visFilter}
              onChange={({ detail }) => { setVisFilter(detail.selectedOption); setPage(1) }}
              options={[{ value: '', label: 'All visibility' }, ...VISIBILITIES]}
              ariaLabel="Filter by visibility"
            />
          </SpaceBetween>
        }
        pagination={
          <Pagination
            currentPageIndex={page}
            pagesCount={Math.max(1, Math.ceil(filtered.length / PAGE_SIZE))}
            onChange={({ detail }) => setPage(detail.currentPageIndex)}
          />
        }
        empty={
          filter || visFilter.value
            ? <TableNoMatch onClear={() => { setFilter(''); setVisFilter({ value: '', label: 'All visibility' }) }} />
            : <TableEmpty
                title="No images"
                description="Upload an image, or import one with: cloudx image upload --name NAME --file FILE"
                action={<Button variant="primary" onClick={() => navigate('/images/create')}>Upload image</Button>}
              />
        }
      />
      {converting && (
        <ConvertModal
          image={converting}
          onDismiss={() => setConverting(null)}
          onDone={() => { setConverting(null); load() }}
        />
      )}
      {deleteModal && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].name : undefined}
          title="Delete Image"
          loading={deleting}
          onDismiss={() => setDeleteModal(false)}
          onConfirm={deleteSelected}
        />
      )}
    </ContentLayout>
  )
}
