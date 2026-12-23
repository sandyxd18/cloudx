import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Link from '@cloudscape-design/components/link'
import { api } from '../api.js'
import { useAuth } from '../context.jsx'
import ActionModal from '../components/messaging/ActionModal.jsx'
import ListPage from '../components/messaging/ListPage.jsx'
import QueueFields from '../components/messaging/QueueFields.jsx'
import { duration, queueBody, queueForm } from '../utils/messages.js'
import { sizeText } from '../utils/objects.js'

function CreateQueue({ items, onDismiss, onDone }) {
  const { user } = useAuth()
  const [name, setName] = useState('')
  const [form, setForm] = useState(() => queueForm({}))
  const submit = async () => { await api.createQueue(name, queueBody(form)); onDone() }
  return (
    <ActionModal title="Create queue" action="Create" size="large" disabled={!name} submit={submit} onDismiss={onDismiss}>
      <FormField label="Name" constraintText="1 to 64 letters, digits, _ or -"><Input value={name} onChange={({ detail }) => setName(detail.value)} controlId="queue-name" /></FormField>
      <QueueFields form={form} setForm={setForm} queues={items.filter(q => q.project_id === user?.project_id).map(q => q.name)} />
    </ActionModal>
  )
}

export default function QueuesPage() {
  const navigate = useNavigate()
  const open = (href) => (e) => { e.preventDefault(); navigate(href) }
  return (
    <ListPage
      noun="queue"
      title="Queues"
      description="Message queues for your applications. Producers post, consumers claim and delete; unacknowledged messages come back."
      emptyText="Create a queue, then post to it with the API or `cloudx queue post`."
      deleteText="Its messages are deleted too. This cannot be undone."
      fetchItems={api.getQueues}
      remove={api.deleteQueue}
      CreateModal={CreateQueue}
      columns={[
        { id: 'name', header: 'Name', cell: q => <Link href={`/queues/${q.id}`} onFollow={open(`/queues/${q.id}`)}>{q.name}</Link>, isRowHeader: true },
        { id: 'messages', header: 'Messages', cell: q => q.messages },
        { id: 'bytes', header: 'Size', cell: q => sizeText(q.bytes) },
        { id: 'ttl', header: 'Kept for', cell: q => duration(q.default_ttl) },
        { id: 'dead', header: 'Dead-letter queue', cell: q => q.dead_letter_queue || '-' },
        { id: 'description', header: 'Description', cell: q => q.description || '-' },
      ]}
    />
  )
}
