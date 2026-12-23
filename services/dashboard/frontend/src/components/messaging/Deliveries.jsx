import { useCallback, useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty, fmtDate } from '../common.jsx'
import { duration } from '../../utils/messages.js'

const STATES = { pending: ['pending', 'Waiting'], delivered: ['success', 'Delivered'], failed: ['error', 'Failed'] }
const FILTERS = [{ value: '', label: 'All' }, ...Object.entries(STATES).map(([value, [, label]]) => ({ value, label }))]

/** What came of the messages to one webhook. */
export default function Deliveries({ topic, subscription }) {
  const toast = useToast()
  const [items, setItems] = useState([])
  const [next, setNext] = useState(null)
  const [state, setState] = useState(FILTERS[0])
  const [loading, setLoading] = useState(true)

  const load = useCallback(async (marker) => {
    setLoading(true)
    try {
      const page = await api.getDeliveries(topic.id, subscription.id, { limit: 50, state: state.value, marker })
      setItems(old => (marker ? [...old, ...page.items] : page.items))
      setNext(page.next)
    } catch (e) { toast(e.message, 'error') } finally { setLoading(false) }
  }, [topic.id, subscription.id, state, toast])
  useEffect(() => { load() }, [load])

  return (
    <Table
      trackBy="id"
      columnDefinitions={[
        { id: 'published', header: 'Published', cell: d => fmtDate(d.published_at) },
        { id: 'message', header: 'Message id', cell: d => d.message_id, isRowHeader: true },
        { id: 'state', header: 'State', cell: d => <StatusIndicator type={STATES[d.state][0]}>{STATES[d.state][1]}</StatusIndicator> },
        { id: 'attempts', header: 'Attempts', cell: d => d.attempts },
        { id: 'error', header: 'Last answer', cell: d => d.error || (d.response_code ? `HTTP ${d.response_code}` : '-') },
        { id: 'next', header: 'Next attempt in', cell: d => duration(d.next_try_in) },
      ]}
      items={items}
      loading={loading && !items.length}
      loadingText="Loading deliveries"
      empty={<TableEmpty title="No deliveries" description="They appear here when something is published." />}
      footer={next && <Box textAlign="center"><Button loading={loading} onClick={() => load(next)}>Load more</Button></Box>}
      header={
        <Header variant="h2" description={`${subscription.url}. Results are kept for 7 days at most.`} actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Select selectedOption={state} options={FILTERS} onChange={({ detail }) => setState(detail.selectedOption)} ariaLabel="State" />
            <Button iconName="refresh" onClick={() => load()} ariaLabel="Refresh deliveries" />
          </SpaceBetween>
        }>Deliveries</Header>
      }
    />
  )
}
