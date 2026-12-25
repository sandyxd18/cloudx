import { useState, useEffect, useCallback } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { TableEmpty, counterText, fmtDate } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

const kind = s => (s || '').endsWith('_COMPLETE') ? 'success' : (s || '').endsWith('_FAILED') ? 'error' : 'in-progress'
const list = (d, k) => (Array.isArray(d) ? d : d?.[k] || d?.items || [])

const ACTIONS = {
  keep: ['stopped', 'Unchanged'], update: ['info', 'Changed in place'], replace: ['warning', 'Replaced'], create: ['success', 'Created'], delete: ['error', 'Deleted'],
}
const DRIFT = { IN_SYNC: ['success', 'In sync'], MODIFIED: ['warning', 'Changed'], DELETED: ['error', 'Deleted'], UNKNOWN: ['pending', 'Unknown'] }

const said = v => (Array.isArray(v) && v.every(x => typeof x === 'string') ? v.join(', ') || 'none' : typeof v === 'string' ? v : JSON.stringify(v))

function Drift({ row }) {
  if (!row) return '-'
  const [type, text] = DRIFT[row.drift]
  return (
    <SpaceBetween size="xxs">
      <StatusIndicator type={type}>{text}</StatusIndicator>
      {row.differences.map(d => <Box key={d.property} variant="small">{d.property ? `${d.property}: ${said(d.expected)} → ${said(d.actual)}` : d.actual}</Box>)}
    </SpaceBetween>
  )
}

export default function StacksPage() {
  const toast = useToast()
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState([])
  const [detail, setDetail] = useState({ resources: [], events: [] })
  const [showAdd, setShowAdd] = useState(false)
  const [form, setForm] = useState({ name: '', template: '', parameters: '{}' })
  const [editId, setEditId] = useState(null)
  const [preview, setPreview] = useState(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [showDelete, setShowDelete] = useState(false)
  const [deleting, setDeleting] = useState(false)
  const [checking, setChecking] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    api.getStacks().then(d => setItems(list(d, 'stacks')))
      .catch(e => toast(e.message || 'Failed to load stacks', 'error'))
      .finally(() => setLoading(false))
  }, [toast])

  useEffect(() => { load() }, [load])

  const pick = sel => {
    setSelected(sel)
    setDetail({ resources: [], events: [] })
    if (sel.length !== 1) return
    const id = sel[0].id
    Promise.allSettled([api.getStackResources(id), api.getStackEvents(id)]).then(([r, e]) =>
      setDetail({
        resources: r.status === 'fulfilled' ? list(r.value, 'resources') : [],
        events: e.status === 'fulfilled' ? list(e.value, 'events') : [],
      }))
  }

  const close = () => { setShowAdd(false); setEditId(null); setPreview(null) }

  const openCreate = () => { setError(''); setEditId(null); setPreview(null); setForm({ name: '', template: '', parameters: '{}' }); setShowAdd(true) }

  const openUpdate = async () => {
    setError(''); setPreview(null)
    try {
      const s = selected[0]
      const tpl = await api.getStackTemplate(s.id)
      setForm({ name: s.stack_name, template: typeof tpl === 'string' ? tpl : JSON.stringify(tpl, null, 2), parameters: JSON.stringify(s.parameters || {}, null, 2) })
      setEditId(s.id); setShowAdd(true)
    } catch (e) { toast(e.message, 'error') }
  }

  const body = () => ({ name: form.name, template: form.template, parameters: JSON.parse(form.parameters || '{}') })

  const doPreview = async () => {
    setError('')
    setPreview(null)
    try {
      const b = body()
      setPreview(editId ? await api.previewStackUpdate(editId, { template: b.template, parameters: b.parameters }) : await api.previewStack(b))
    } catch (e) { setError(e.message) }
  }

  const create = async () => {
    setSaving(true); setError('')
    try {
      const b = body()
      if (editId) await api.updateStack(editId, { template: b.template, parameters: b.parameters })
      else await api.createStack(b)
      toast(editId ? 'Stack update started' : 'Stack creation started', 'success')
      close(); load()
    } catch (e) { setError(e.message) } finally { setSaving(false) }
  }

  const act = async action => {
    try { await api.stackAction(selected[0].id, action); toast(`Stack ${action} requested`, 'success'); load() }
    catch (e) { toast(e.message, 'error') }
  }

  const check = async () => {
    setChecking(true)
    try {
      const r = await api.checkStack(selected[0].id)
      const now = await api.getStackResources(selected[0].id)
      setDetail(d => ({ ...d, resources: list(now, 'resources'), drift: r.resources }))
      toast(r.in_sync ? 'Every resource is as the stack made it' : 'Some resources were changed outside of the stack', r.in_sync ? 'success' : 'warning')
    } catch (e) { toast(e.message, 'error') } finally { setChecking(false) }
  }

  const remove = async () => {
    setDeleting(true)
    for (const s of selected) {
      try { await api.deleteStack(s.id) } catch (e) { toast(e.message, 'error') }
    }
    setDeleting(false); setShowDelete(false); pick([]); load()
  }

  const one = selected.length === 1 ? selected[0] : null

  return (
    <ContentLayout header={<Header variant="h1" description="Heat-like templates that create networks, servers and more as one unit">Stacks</Header>}>
      <SpaceBetween size="l">
        <Table
          variant="full-page"
          stickyHeader
          selectionType="multi"
          selectedItems={selected}
          onSelectionChange={({ detail }) => pick(detail.selectedItems)}
          trackBy="id"
          header={
            <Header
              variant="h2"
              counter={counterText(items.length, selected.length)}
              actions={
                <SpaceBetween direction="horizontal" size="xs">
                  <Button iconName="refresh" onClick={load} ariaLabel="Refresh stacks" />
                  <Button disabled={!one || kind(one.stack_status) === 'in-progress'} loading={checking} onClick={check}>Check</Button>
                  <Button disabled={!one} onClick={() => act('suspend')}>Suspend</Button>
                  <Button disabled={!one} onClick={() => act('resume')}>Resume</Button>
                  <Button disabled={!one || !['CREATE_IN_PROGRESS', 'UPDATE_IN_PROGRESS'].includes(one.stack_status)} onClick={() => act('cancel')}>Cancel</Button>
                  <Button disabled={!selected.length} onClick={() => setShowDelete(true)}>Delete</Button>
                  <Button disabled={!one} onClick={openUpdate}>Update</Button>
                  <Button variant="primary" onClick={openCreate}>Create stack</Button>
                </SpaceBetween>
              }
            >
              Stacks
            </Header>
          }
          columnDefinitions={[
            { id: 'name', header: 'Name', cell: s => <Box fontWeight="bold">{s.stack_name}</Box> },
            { id: 'status', header: 'Status', cell: s => <StatusIndicator type={kind(s.stack_status)}>{s.stack_status}</StatusIndicator> },
            { id: 'reason', header: 'Reason', cell: s => s.stack_status_reason || '-' },
            { id: 'created', header: 'Created', cell: s => fmtDate(s.creation_time) },
          ]}
          items={items}
          loading={loading}
          loadingText="Loading stacks"
          empty={<TableEmpty title="No stacks" description="Create a stack from a template." />}
        />
        {one && (
          <Tabs
            tabs={[
              {
                id: 'resources', label: 'Resources',
                content: (
                  <Table
                    columnDefinitions={[
                      { id: 'n', header: 'Name', cell: r => r.resource_name || r.name },
                      { id: 't', header: 'Type', cell: r => r.resource_type || r.type },
                      { id: 's', header: 'Status', cell: r => r.resource_status || r.status },
                      ...(detail.drift ? [{ id: 'd', header: 'Drift', cell: r => <Drift row={detail.drift.find(d => d.resource_name === r.resource_name)} /> }] : []),
                      { id: 'p', header: 'Physical ID', cell: r => r.physical_resource_id || r.physical_id || '-' },
                    ]}
                    items={detail.resources}
                    empty={<TableEmpty title="No resources" />}
                  />
                ),
              },
              {
                id: 'events', label: 'Events',
                content: (
                  <Table
                    columnDefinitions={[
                      { id: 'at', header: 'Time', cell: e => fmtDate(e.event_time || e.created_at) },
                      { id: 'r', header: 'Resource', cell: e => e.resource_name || '-' },
                      { id: 's', header: 'Status', cell: e => e.resource_status || e.status },
                      { id: 'm', header: 'Reason', cell: e => e.resource_status_reason || e.reason || '-' },
                    ]}
                    items={detail.events}
                    empty={<TableEmpty title="No events" />}
                  />
                ),
              },
              {
                id: 'outputs', label: 'Outputs',
                content: <Box variant="code"><pre>{JSON.stringify(one.outputs || {}, null, 2)}</pre></Box>,
              },
            ]}
          />
        )}
      </SpaceBetween>

      {showAdd && (
        <Modal
          visible
          size="large"
          onDismiss={close}
          header={editId ? 'Update stack' : 'Create stack'}
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={close}>Cancel</Button>
                <Button disabled={!form.template} onClick={doPreview}>Preview</Button>
                <Button variant="primary" loading={saving} disabled={!form.name || !form.template} onClick={create}>{editId ? 'Update' : 'Create'}</Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {error && <Alert type="error">{error}</Alert>}
            <FormField label="Name"><Input disabled={!!editId} value={form.name} onChange={({ detail }) => setForm(f => ({ ...f, name: detail.value }))} /></FormField>
            <FormField label="Template" description="YAML or JSON"><Textarea rows={12} value={form.template} onChange={({ detail }) => setForm(f => ({ ...f, template: detail.value }))} /></FormField>
            <FormField label="Parameters (JSON)"><Textarea rows={3} value={form.parameters} onChange={({ detail }) => setForm(f => ({ ...f, parameters: detail.value }))} /></FormField>
            {preview?.changes && (
              <Table
                variant="embedded"
                header={<Header variant="h3">What this update does</Header>}
                columnDefinitions={[
                  { id: 'n', header: 'Resource', cell: c => c.resource_name, isRowHeader: true },
                  { id: 't', header: 'Type', cell: c => c.resource_type },
                  { id: 'a', header: 'Action', cell: c => <StatusIndicator type={ACTIONS[c.action][0]}>{ACTIONS[c.action][1]}</StatusIndicator> },
                  { id: 'p', header: 'Because of', cell: c => c.properties.join(', ') || '-' },
                ]}
                items={preview.changes}
              />
            )}
            {preview && !preview.changes && (
              <FormField label="Preview: resources this template creates">
                <Box variant="code"><pre>{JSON.stringify(preview.resources ?? preview, null, 2)}</pre></Box>
              </FormField>
            )}
          </SpaceBetween>
        </Modal>
      )}

      {showDelete && (
        <DeleteModal
          visible
          itemCount={selected.length}
          itemName={one ? one.stack_name : undefined}
          title="Delete stack"
          confirmButtonText="Delete"
          loading={deleting}
          onDismiss={() => setShowDelete(false)}
          onConfirm={remove}
        />
      )}
    </ContentLayout>
  )
}
