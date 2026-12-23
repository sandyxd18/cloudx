import { useCallback, useEffect, useState } from 'react'
import Badge from '@cloudscape-design/components/badge'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Grid from '@cloudscape-design/components/grid'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Modal from '@cloudscape-design/components/modal'
import Multiselect from '@cloudscape-design/components/multiselect'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty, fmtDate } from '../common.jsx'
import { SINCE_OPTIONS, logQuery } from '../../utils/events.js'

const PAGE = 50
const SOURCES = [{ value: '', label: 'Any' }, { value: 'system', label: 'CloudX' }, { value: 'user', label: 'Users' }]

function EventModal({ event: e, onDismiss }) {
  return (
    <Modal visible size="large" onDismiss={onDismiss} header={e.event_type} footer={<Box float="right"><Button onClick={onDismiss}>Close</Button></Box>}>
      <SpaceBetween size="l">
        <KeyValuePairs columns={3} items={[
          { label: 'Time', value: fmtDate(e.timestamp) }, { label: 'Resource', value: e.resource_type }, { label: 'Resource id', value: e.resource_id || '-' },
          { label: 'Project (owner)', value: e.project_id || '-' }, { label: 'User', value: e.user_id || '-' }, { label: 'Project of the user', value: e.actor_project_id || '-' },
          { label: 'Sent by', value: e.source === 'user' ? 'A user' : 'CloudX' }, { label: 'Id', value: e.id },
        ]} />
        <div>
          <Box variant="awsui-key-label">Payload</Box>
          <pre data-testid="event-payload" style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', margin: 0 }}>{JSON.stringify(e.payload, null, 2)}</pre>
        </div>
      </SpaceBetween>
    </Modal>
  )
}

/** The event log. The filters work on the whole log, not only on the page that is shown. */
export default function EventLog({ options }) {
  const toast = useToast()
  const [types, setTypes] = useState([])
  const [resourceId, setResourceId] = useState('')
  const [typed, setTyped] = useState('')         // becomes resourceId a moment after the last key
  const [source, setSource] = useState(SOURCES[0])
  const [since, setSince] = useState(SINCE_OPTIONS[0])
  const [items, setItems] = useState([])
  const [more, setMore] = useState(false)
  const [loading, setLoading] = useState(true)
  const [shown, setShown] = useState(null)

  useEffect(() => { const t = setTimeout(() => setResourceId(typed), 400); return () => clearTimeout(t) }, [typed])

  const load = useCallback(async (marker) => {
    setLoading(true)
    try {
      const page = await api.getEventLogs({ ...logQuery({ types: types.map(o => o.value), resourceId, source: source.value, since: since.value }), limit: PAGE, marker })
      setItems(old => (marker ? [...old, ...page] : page))
      setMore(page.length === PAGE)
    } catch (e) { toast(e.message, 'error') } finally { setLoading(false) }
  }, [types, resourceId, source, since, toast])
  useEffect(() => { load() }, [load])

  const filtered = types.length || resourceId || source.value || since.value
  const clear = () => { setTypes([]); setTyped(''); setSource(SOURCES[0]); setSince(SINCE_OPTIONS[0]) }

  return (
    <>
      <Table
        variant="full-page" stickyHeader trackBy="id"
        columnDefinitions={[
          { id: 'time', header: 'Time', cell: e => fmtDate(e.timestamp) },
          { id: 'type', header: 'Event', isRowHeader: true, cell: e => <Button variant="inline-link" onClick={() => setShown(e)}>{e.event_type}</Button> },
          { id: 'resource', header: 'Resource', cell: e => (e.resource_id ? `${e.resource_type} ${e.resource_id}` : e.resource_type) },
          { id: 'user', header: 'User', cell: e => e.user_id || '-' },
          { id: 'source', header: 'Sent by', cell: e => (e.source === 'user' ? <Badge>User</Badge> : 'CloudX') },
        ]}
        items={items}
        loading={loading && !items.length}
        loadingText="Loading events"
        header={<Header variant="h2" actions={<Button iconName="refresh" onClick={() => load()} ariaLabel="Refresh events" />}
          description="What happened to the resources of the project, and events that users sent.">Events</Header>}
        filter={
          <Grid gridDefinition={[{ colspan: { default: 12, m: 5 } }, { colspan: { default: 12, m: 3 } }, { colspan: { default: 6, m: 2 } }, { colspan: { default: 6, m: 2 } }]}>
            <FormField label="Events">
              <Multiselect selectedOptions={types} options={options} placeholder="All events" filteringType="auto" tokenLimit={2} data-testid="filter-types"
                onChange={({ detail }) => setTypes(detail.selectedOptions)} deselectAriaLabel={o => `Remove ${o.label}`} />
            </FormField>
            <FormField label="Resource id"><Input type="search" value={typed} onChange={({ detail }) => setTyped(detail.value)} clearAriaLabel="Clear" controlId="filter-resource" /></FormField>
            <FormField label="Sent by"><Select selectedOption={source} options={SOURCES} onChange={({ detail }) => setSource(detail.selectedOption)} data-testid="filter-source" /></FormField>
            <FormField label="Time"><Select selectedOption={since} options={SINCE_OPTIONS} onChange={({ detail }) => setSince(detail.selectedOption)} data-testid="filter-since" /></FormField>
          </Grid>
        }
        footer={more && <Box textAlign="center"><Button loading={loading} onClick={() => load(items[items.length - 1].id)} data-testid="events-more">Load more</Button></Box>}
        empty={filtered ? <TableEmpty title="No events match" action={<Button onClick={clear}>Clear filters</Button>} />
          : <TableEmpty title="No events" description="Events appear when resources change." />}
      />
      {shown && <EventModal event={shown} onDismiss={() => setShown(null)} />}
    </>
  )
}
