import { useCallback, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Link from '@cloudscape-design/components/link'
import Pagination from '@cloudscape-design/components/pagination'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api, objectPath } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty, fmtDate } from '../common.jsx'
import DeleteModal from '../DeleteModal.jsx'
import { sizeText } from '../../utils/objects.js'
import usePages from './usePages.js'

const stateOf = (v) => (v.is_delete_marker ? 'Delete marker' : v.is_latest ? 'Current' : 'Old version')

export default function VersionsTab({ bucket, onChange }) {
  const toast = useToast()
  const [text, setText] = useState('')
  const [prefix, setPrefix] = useState('')
  const [selected, setSelected] = useState([])
  const [deleting, setDeleting] = useState(null)   // null | asked | running

  const fetchPage = useCallback(async (marker) => {
    const r = await api.getBucketVersions(bucket.id, { prefix, marker, limit: 100 })
    return { rows: r.versions, next: r.next_marker }
  }, [bucket.id, prefix])
  const { rows, loading, reload, pagination } = usePages(fetchPage)
  const one = selected.length === 1 ? selected[0] : null
  const changed = () => { setSelected([]); reload(); onChange() }

  const restore = async () => {
    try {
      await api.restoreVersion(bucket.id, one.version_id)
      toast(`${one.key} is back at the version of ${fmtDate(one.last_modified)}`, 'success')
      changed()
    } catch (e) { toast(e.message, 'error') }
  }

  const remove = async () => {
    setDeleting('running')
    let done = 0
    for (const v of selected) {
      try { await api.deleteObject(bucket.id, v.key, v.version_id); done++ } catch (e) { toast(`${v.key}: ${e.message}`, 'error') }
    }
    setDeleting(null)
    if (done) toast(`${done} version(s) deleted`, 'success')
    changed()
  }

  return (
    <>
      <Table
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy="version_id"
        ariaLabels={{ selectionGroupLabel: 'Select versions', allItemsSelectionLabel: () => 'Select all', itemSelectionLabel: (_, v) => `${v.key} ${v.version_id}` }}
        columnDefinitions={[
          {
            id: 'key', header: 'Key', isRowHeader: true,
            cell: v => (v.is_delete_marker ? v.key
              : <Link external href={`/storage/${bucket.id}/${objectPath(v.key)}?version_id=${encodeURIComponent(v.version_id)}`}>{v.key}</Link>),
          },
          { id: 'state', header: 'State', cell: stateOf },
          { id: 'size', header: 'Size', cell: v => (v.is_delete_marker ? '-' : sizeText(v.size)) },
          { id: 'modified', header: 'Stored', cell: v => fmtDate(v.last_modified) },
          { id: 'version', header: 'Version id', cell: v => <Box fontSize="body-s">{v.version_id}</Box> },
        ]}
        items={rows}
        loading={loading}
        loadingText="Loading versions"
        empty={<TableEmpty title="No versions" />}
        filter={
          <form onSubmit={e => { e.preventDefault(); setSelected([]); setPrefix(text) }}>
            <Input type="search" value={text} onChange={({ detail }) => { setText(detail.value); if (!detail.value) setPrefix('') }} placeholder="Keys that start with… (Enter)" ariaLabel="Key prefix" />
          </form>
        }
        pagination={<Pagination {...pagination} />}
        header={
          <Header
            variant="h2"
            description="Deleting a version is for good. Restoring makes it the object again, and what is the object now becomes an old version."
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button iconName="refresh" onClick={reload} ariaLabel="Refresh versions" />
                <Button disabled={!one || one.is_latest || one.is_delete_marker} onClick={restore} data-testid="version-restore">Restore</Button>
                <Button disabled={!selected.length} onClick={() => setDeleting('asked')}>Delete for good</Button>
              </SpaceBetween>
            }
          >
            Versions
          </Header>
        }
      />
      {deleting && (
        <DeleteModal title="Delete versions" itemCount={selected.length} itemName={one ? `${one.key} (${stateOf(one).toLowerCase()})` : undefined}
          loading={deleting === 'running'} onDismiss={() => setDeleting(null)} onConfirm={remove} />
      )}
    </>
  )
}
