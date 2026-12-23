import { useCallback, useEffect, useState } from 'react'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { useToast } from '../../context.jsx'
import { PageLoading, TableEmpty, counterText } from '../common.jsx'
import DeleteModal from '../DeleteModal.jsx'

/** The list of queues or of topics. `noun` is "queue" or "topic"; `CreateModal` gets the items, onDismiss and onDone. */
export default function ListPage({ noun, title, description, emptyText, columns, fetchItems, remove, deleteText, CreateModal }) {
  const toast = useToast()
  const [loading, setLoading] = useState(true)
  const [items, setItems] = useState([])
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null)   // 'create' | 'delete'
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try { setItems((await fetchItems()).items); setSelected([]) } catch (e) { toast(e.message, 'error') } finally { setLoading(false) }
  }, [fetchItems, toast])
  useEffect(() => { load() }, [load])

  const removeSelected = async () => {
    setBusy(true)
    try { for (const s of selected) await remove(s.id) } catch (e) { toast(e.message, 'error') } finally { setBusy(false); setModal(null); load() }
  }

  if (loading && !items.length) return <PageLoading text={`Loading ${noun}s`} />
  return (
    <ContentLayout header={
      <Header variant="h1" counter={counterText(items.length, selected.length)} description={description} actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button iconName="refresh" onClick={load} ariaLabel="Refresh" />
          <Button disabled={!selected.length} onClick={() => setModal('delete')}>Delete</Button>
          <Button variant="primary" onClick={() => setModal('create')} data-testid={`${noun}-create`}>Create {noun}</Button>
        </SpaceBetween>
      }>{title}</Header>
    }>
      <Table
        variant="container"
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy="id"
        ariaLabels={{ selectionGroupLabel: `Select ${noun}s`, allItemsSelectionLabel: () => 'Select all', itemSelectionLabel: (_, i) => i.name }}
        columnDefinitions={columns}
        items={items}
        loading={loading}
        loadingText={`Loading ${noun}s`}
        empty={<TableEmpty title={`No ${noun}s`} description={emptyText} />}
      />
      {modal === 'create' && <CreateModal items={items} onDismiss={() => setModal(null)} onDone={() => { setModal(null); load() }} />}
      {modal === 'delete' && <DeleteModal itemCount={selected.length} itemName={selected.length === 1 ? selected[0].name : undefined} title={`Delete ${noun}`}
        description={deleteText} loading={busy} onDismiss={() => setModal(null)} onConfirm={removeSelected} />}
    </ContentLayout>
  )
}
