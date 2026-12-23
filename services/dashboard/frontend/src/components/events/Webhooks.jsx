import { useCallback, useEffect, useState } from 'react'
import Badge from '@cloudscape-design/components/badge'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Multiselect from '@cloudscape-design/components/multiselect'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import Toggle from '@cloudscape-design/components/toggle'
import { api } from '../../api.js'
import { useAuth, useToast } from '../../context.jsx'
import { TableEmpty, counterText, fmtDate } from '../common.jsx'
import ActionModal from '../ActionModal.jsx'
import DeleteModal from '../DeleteModal.jsx'
import SecretModal from '../SecretModal.jsx'
import { webhookBody, webhookForm } from '../../utils/events.js'

const STATES = { pending: ['pending', 'Waiting'], success: ['success', 'Delivered'], failed: ['error', 'Failed'] }
const FILTERS = [{ value: '', label: 'All' }, ...Object.entries(STATES).map(([value, [, label]]) => ({ value, label }))]
const PAGE = 50

function WebhookModal({ webhook, options, admin, onDismiss, onDone }) {
  const [form, setForm] = useState(() => webhookForm(webhook))
  const set = (key) => ({ detail }) => setForm(f => ({ ...f, [key]: detail.value }))
  const known = options.flatMap(g => g.options)
  const chosen = form.event_types.map(v => known.find(o => o.value === v) || { value: v, label: v })
  const body = webhookBody(form, webhook)
  const submit = async () => { onDone(webhook ? await api.updateEventSubscription(webhook.id, body) : await api.createEventSubscription(body)) }
  return (
    <ActionModal title={webhook ? 'Edit webhook' : 'Create webhook'} action={webhook ? 'Save' : 'Create'} submit={submit} onDismiss={onDismiss}
      disabled={!form.name.trim() || !form.endpoint_url.trim() || !Object.keys(body).length}>
      <FormField label="Name"><Input value={form.name} onChange={set('name')} controlId="webhook-name" /></FormField>
      <FormField label="URL" description="Gets every event with POST. It must have a public address, or one the operator of the cloud allows.">
        <Input value={form.endpoint_url} onChange={set('endpoint_url')} placeholder="https://example.org/hook" type="url" controlId="webhook-url" />
      </FormField>
      <FormField label="Events" description="None chosen: all events.">
        <Multiselect selectedOptions={chosen} options={options} placeholder="All events" filteringType="auto" data-testid="webhook-types"
          onChange={({ detail }) => setForm(f => ({ ...f, event_types: detail.selectedOptions.map(o => o.value) }))} deselectAriaLabel={o => `Remove ${o.label}`} />
      </FormField>
      <FormField label="Events of your own" description="Names that you send with the API, separated by commas, such as app.deployed or app.*">
        <Input value={form.other} onChange={set('other')} controlId="webhook-other" />
      </FormField>
      {webhook && <Toggle checked={form.is_active} onChange={({ detail }) => setForm(f => ({ ...f, is_active: detail.checked }))}
        description="Turned off, what waits is kept, but new events are not sent later." data-testid="webhook-active">Active</Toggle>}
      {!webhook && admin && <Checkbox checked={form.all_projects} onChange={({ detail }) => setForm(f => ({ ...f, all_projects: detail.checked }))}
        description="Only system admins can see and change it." data-testid="webhook-all">Events of all projects</Checkbox>}
    </ActionModal>
  )
}

function Deliveries({ webhook }) {
  const toast = useToast()
  const [items, setItems] = useState([])
  const [more, setMore] = useState(false)
  const [state, setState] = useState(FILTERS[0])
  const [loading, setLoading] = useState(true)
  const load = useCallback(async (marker) => {
    setLoading(true)
    try {
      const page = await api.getEventDeliveries({ subscription_id: webhook.id, status: state.value, limit: PAGE, marker })
      setItems(old => (marker ? [...old, ...page] : page))
      setMore(page.length === PAGE)
    } catch (e) { toast(e.message, 'error') } finally { setLoading(false) }
  }, [webhook.id, state, toast])
  useEffect(() => { load() }, [load])
  const retry = async (d) => {
    try { await api.retryEventDelivery(d.id); toast('It is sent again', 'success'); load() } catch (e) { toast(e.message, 'error') }
  }
  return (
    <Table
      trackBy="id"
      columnDefinitions={[
        { id: 'created', header: 'Created', cell: d => fmtDate(d.created_at) },
        { id: 'event', header: 'Event', cell: d => d.event_type, isRowHeader: true },
        { id: 'resource', header: 'Resource', cell: d => (d.resource_id ? `${d.resource_type} ${d.resource_id}` : d.resource_type) },
        { id: 'state', header: 'State', cell: d => <StatusIndicator type={STATES[d.status][0]}>{STATES[d.status][1]}</StatusIndicator> },
        { id: 'attempts', header: 'Attempts', cell: d => d.attempts },
        { id: 'answer', header: 'Last answer', cell: d => d.last_error || (d.response_code ? `HTTP ${d.response_code}` : '-') },
        { id: 'next', header: 'Next attempt', cell: d => (d.next_retry_at ? fmtDate(d.next_retry_at) : '-') },
        { id: 'retry', header: 'Actions', cell: d => <Button variant="inline-link" onClick={() => retry(d)} ariaLabel={`Send delivery ${d.id} again`}>Send again</Button> },
      ]}
      items={items}
      loading={loading && !items.length}
      loadingText="Loading deliveries"
      empty={<TableEmpty title="No deliveries" description="They appear here when an event matches the webhook." />}
      footer={more && <Box textAlign="center"><Button loading={loading} onClick={() => load(items[items.length - 1].id)}>Load more</Button></Box>}
      header={
        <Header variant="h2" description={`${webhook.endpoint_url}. Results are kept for 7 days.`} actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Select selectedOption={state} options={FILTERS} onChange={({ detail }) => setState(detail.selectedOption)} ariaLabel="State" />
            <Button iconName="refresh" onClick={() => load()} ariaLabel="Refresh deliveries" />
          </SpaceBetween>
        }>Deliveries</Header>
      }
    />
  )
}

export default function Webhooks({ options }) {
  const toast = useToast()
  const { user } = useAuth()
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState(null)   // id of a webhook
  const [modal, setModal] = useState(null)         // 'create' | 'edit' | 'secret' | 'delete'
  const [secret, setSecret] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => api.getEventSubscriptions({ limit: 1000 }).then(setItems).catch(e => toast(e.message, 'error')).finally(() => setLoading(false)), [toast])
  useEffect(() => { load() }, [load])

  const chosen = items.find(w => w.id === selected)
  const done = (w) => { setModal(null); setSecret(w.secret || null); setSelected(w.id); load() }
  const remove = async () => {
    setBusy(true)
    try { await api.deleteEventSubscription(chosen.id); setModal(null); load() } catch (e) { toast(e.message, 'error') } finally { setBusy(false) }
  }

  return (
    <SpaceBetween size="l">
      <Table
        selectionType="single" trackBy="id"
        selectedItems={chosen ? [chosen] : []}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems[0]?.id ?? null)}
        ariaLabels={{ selectionGroupLabel: 'Select a webhook', itemSelectionLabel: (_, w) => w.name }}
        columnDefinitions={[
          { id: 'name', header: 'Name', isRowHeader: true, cell: w => <>{w.name} {w.all_projects && <Badge color="blue">All projects</Badge>}</> },
          { id: 'url', header: 'URL', cell: w => w.endpoint_url },
          { id: 'events', header: 'Events', cell: w => (w.event_types.includes('*') ? 'All' : w.event_types.join(', ')) },
          { id: 'active', header: 'State', cell: w => <StatusIndicator type={w.is_active ? 'success' : 'stopped'}>{w.is_active ? 'Active' : 'Off'}</StatusIndicator> },
          { id: 'signed', header: 'Signed', cell: w => (w.has_secret ? 'Yes' : <StatusIndicator type="warning">No</StatusIndicator>) },
          { id: 'created', header: 'Created', cell: w => fmtDate(w.created_at) },
        ]}
        items={items}
        loading={loading}
        loadingText="Loading webhooks"
        empty={<TableEmpty title="No webhooks" description="Create one to get events over HTTP." />}
        header={
          <Header variant="h2" counter={counterText(items.length)} description="Select a webhook to see its deliveries." actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh webhooks" />
              <Button disabled={!chosen} onClick={() => setModal('edit')} data-testid="webhook-edit">Edit</Button>
              <Button disabled={!chosen} onClick={() => setModal('secret')} data-testid="webhook-new-secret">New secret</Button>
              <Button disabled={!chosen} onClick={() => setModal('delete')} data-testid="webhook-delete">Delete</Button>
              <Button variant="primary" onClick={() => setModal('create')} data-testid="webhook-create">Create webhook</Button>
            </SpaceBetween>
          }>Webhooks</Header>
        }
      />
      {chosen && <Deliveries key={chosen.id} webhook={chosen} />}
      {(modal === 'create' || modal === 'edit') && <WebhookModal webhook={modal === 'edit' ? chosen : null} options={options} admin={user?.role === 'admin'}
        onDismiss={() => setModal(null)} onDone={done} />}
      {modal === 'secret' && (
        <ActionModal title="New secret" action="Make a new secret" submit={async () => done(await api.updateEventSubscription(chosen.id, { secret: null }))} onDismiss={() => setModal(null)}>
          <Box variant="p">From now on every request of {chosen.name} is signed with the new secret. The endpoint refuses them until you give it the new one.</Box>
        </ActionModal>
      )}
      {modal === 'delete' && <DeleteModal title="Delete webhook" itemName={chosen.name} requireText={false} loading={busy}
        description="Events that still wait are not sent, and its deliveries are removed." onDismiss={() => setModal(null)} onConfirm={remove} />}
      {secret && <SecretModal secret={secret} onDismiss={() => setSecret(null)}>
        Every request is signed with it. The endpoint checks the header X-CloudX-Signature to know that the event comes from CloudX.
      </SecretModal>}
    </SpaceBetween>
  )
}
