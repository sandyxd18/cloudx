import { useCallback, useState } from 'react'
import BreadcrumbGroup from '@cloudscape-design/components/breadcrumb-group'
import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import Link from '@cloudscape-design/components/link'
import Pagination from '@cloudscape-design/components/pagination'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api, objectPath } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty, fmtDate } from '../common.jsx'
import DeleteModal from '../DeleteModal.jsx'
import { sizeText } from '../../utils/objects.js'
import SignedUrlModal from './SignedUrlModal.jsx'
import UploadModal from './UploadModal.jsx'
import usePages from './usePages.js'

/** The objects of a bucket, one folder at a time. `own`: the bucket belongs to the project; `canWrite`: also for a bucket shared for writing. */
export default function ObjectsTab({ bucket, own, canWrite, onChange }) {
  const toast = useToast()
  const [prefix, setPrefix] = useState('')
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null)   // upload | sign | delete
  const [deleting, setDeleting] = useState(false)

  const fetchPage = useCallback(async (marker) => {
    const r = await api.getBucketObjects(bucket.id, { prefix, delimiter: '/', marker, limit: 100 })
    const rows = [...r.prefixes.map(key => ({ key, folder: true })), ...r.objects].sort((a, b) => (a.key < b.key ? -1 : 1))
    return { rows, next: r.next_marker }
  }, [bucket.id, prefix])
  const { rows, loading, reload, pagination } = usePages(fetchPage)

  const goTo = (p) => { setSelected([]); setPrefix(p) }
  const changed = () => { setSelected([]); reload(); onChange() }

  const remove = async () => {
    setDeleting(true)
    let done = 0
    for (const o of selected) {
      try { await api.deleteObject(bucket.id, o.key); done++ } catch (e) { toast(`${o.key}: ${e.message}`, 'error') }
    }
    setDeleting(false); setModal(null)
    if (done) toast(`${done} object(s) deleted`, 'success')
    changed()
  }

  const folders = prefix.split('/').slice(0, -1)
  const crumbs = [{ text: bucket.name, href: '' }, ...folders.map((text, i) => ({ text: text || '/', href: folders.slice(0, i + 1).join('/') + '/' }))]

  return (
    <SpaceBetween size="s">
      {prefix && <BreadcrumbGroup items={crumbs.map(c => ({ ...c, href: `#${c.href}` }))} ariaLabel="Folders"
        onFollow={e => { e.preventDefault(); goTo(e.detail.href.slice(1)) }} />}
      <Table
        selectionType={canWrite || own ? 'multi' : undefined}
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        isItemDisabled={item => !!item.folder}
        trackBy="key"
        ariaLabels={{ selectionGroupLabel: 'Select objects', allItemsSelectionLabel: () => 'Select all', itemSelectionLabel: (_, item) => item.key }}
        columnDefinitions={[
          {
            id: 'key', header: 'Key', isRowHeader: true,
            cell: item => {
              const name = item.key.slice(prefix.length)
              return item.folder
                ? <Link href={`#${item.key}`} onFollow={e => { e.preventDefault(); goTo(item.key) }}>{name}</Link>
                : <Link href={`/storage/${bucket.id}/${objectPath(item.key)}`} external>{name || item.key}</Link>
            },
          },
          { id: 'size', header: 'Size', cell: item => (item.folder ? '-' : sizeText(item.size)) },
          { id: 'type', header: 'Content type', cell: item => (item.folder ? 'folder' : item.content_type) },
          { id: 'modified', header: 'Last modified', cell: item => (item.folder ? '-' : fmtDate(item.last_modified)) },
          { id: 'expires', header: 'Expires', cell: item => (item.expires_at ? fmtDate(item.expires_at) : '-') },
        ]}
        items={rows}
        loading={loading}
        loadingText="Loading objects"
        empty={<TableEmpty title="No objects" description={prefix ? 'This folder is empty.' : 'Upload a file to begin.'} />}
        pagination={<Pagination {...pagination} />}
        header={
          <Header
            variant="h2"
            counter={selected.length ? `(${selected.length} selected)` : undefined}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button iconName="refresh" onClick={reload} ariaLabel="Refresh objects" />
                {canWrite && <Button disabled={!selected.length} onClick={() => setModal('delete')}>Delete</Button>}
                {own && <Button disabled={selected.length > 1} onClick={() => setModal('sign')} data-testid="sign-open">Create signed URL</Button>}
                {canWrite && <Button variant="primary" onClick={() => setModal('upload')} data-testid="object-upload">Upload object</Button>}
              </SpaceBetween>
            }
          >
            Objects
          </Header>
        }
      />
      {modal === 'upload' && <UploadModal bucket={bucket} prefix={prefix} onDismiss={() => setModal(null)} onDone={changed} />}
      {modal === 'sign' && <SignedUrlModal bucket={bucket} objectKey={selected[0]?.key || prefix} onDismiss={() => setModal(null)} />}
      {modal === 'delete' && (
        <DeleteModal
          title="Delete objects"
          itemCount={selected.length}
          itemName={selected.length === 1 ? selected[0].key : undefined}
          description={bucket.versioning === 'enabled' ? 'The content is kept as an old version.' : undefined}
          loading={deleting}
          onDismiss={() => setModal(null)}
          onConfirm={remove}
        />
      )}
    </SpaceBetween>
  )
}
