import { useCallback, useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { PageLoading } from '../components/common.jsx'
import MessagesTab from '../components/messaging/MessagesTab.jsx'
import QueueFields from '../components/messaging/QueueFields.jsx'
import { duration, queueBody, queueForm } from '../utils/messages.js'
import { sizeText } from '../utils/objects.js'

function SettingsTab({ queue, onChange }) {
  const toast = useToast()
  const [form, setForm] = useState(() => queueForm(queue))
  const [queues, setQueues] = useState([])
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    api.getQueues().then(r => setQueues(r.items.filter(q => q.project_id === queue.project_id && q.id !== queue.id).map(q => q.name)))
      .catch(e => toast(e.message, 'error'))
  }, [queue.id, queue.project_id, toast])
  const save = async () => {
    setBusy(true)
    try { await api.updateQueue(queue.id, queueBody(form)); toast('Settings saved', 'success'); onChange() } catch (e) { toast(e.message, 'error') } finally { setBusy(false) }
  }
  return (
    <Container header={<Header variant="h2" description="Times apply to messages that are posted from now on."
      actions={<Button loading={busy} onClick={save} data-testid="queue-save">Save settings</Button>}>Settings</Header>}>
      <QueueFields form={form} setForm={setForm} queues={queues} />
    </Container>
  )
}

export default function QueueDetailPage() {
  const { id } = useParams()
  const toast = useToast()
  const [queue, setQueue] = useState(null)
  const [stats, setStats] = useState({})
  const [loading, setLoading] = useState(true)
  const [tab, setTab] = useState('messages')

  const load = useCallback(() => Promise.all([api.getQueue(id), api.getQueueStats(id)]).then(([q, s]) => { setQueue(q); setStats(s) })
    .catch(e => toast(e.message, 'error')).finally(() => setLoading(false)), [id, toast])
  useEffect(() => { load() }, [load])

  if (loading) return <PageLoading text="Loading queue" />
  if (!queue) return <Box variant="h2">Queue not found</Box>

  return (
    <ContentLayout header={<Header variant="h1" description={queue.description} actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh queue" />}>{queue.name}</Header>}>
      <SpaceBetween size="l">
        <Container header={<Header variant="h2">Overview</Header>}>
          <KeyValuePairs columns={4} items={[
            { label: 'Waiting', value: stats.free },
            { label: 'Claimed', value: stats.claimed },
            { label: 'Delayed', value: stats.delayed },
            { label: 'Size', value: sizeText(stats.bytes) },
            { label: 'Oldest message', value: duration(stats.oldest_age) },
            { label: 'Dead-letter queue', value: queue.dead_letter_queue ? `${queue.dead_letter_queue}, after ${queue.max_claims} claims` : '-' },
            { label: 'Id', value: queue.id },
            { label: 'Project', value: queue.project_id },
          ]} />
        </Container>
        <Tabs activeTabId={tab} onChange={({ detail }) => setTab(detail.activeTabId)} tabs={[
          { id: 'messages', label: 'Messages', content: <MessagesTab queue={queue} onChange={load} /> },
          { id: 'settings', label: 'Settings', content: <SettingsTab queue={queue} onChange={load} /> },
        ]} />
      </SpaceBetween>
    </ContentLayout>
  )
}
