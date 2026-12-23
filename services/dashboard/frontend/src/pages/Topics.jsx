import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Link from '@cloudscape-design/components/link'
import { api } from '../api.js'
import { fmtDate } from '../components/common.jsx'
import ActionModal from '../components/messaging/ActionModal.jsx'
import ListPage from '../components/messaging/ListPage.jsx'

function CreateTopic({ onDismiss, onDone }) {
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const submit = async () => { await api.createTopic(name, { description }); onDone() }
  return (
    <ActionModal title="Create topic" action="Create" disabled={!name} submit={submit} onDismiss={onDismiss}>
      <FormField label="Name" constraintText="1 to 64 letters, digits, _ or -"><Input value={name} onChange={({ detail }) => setName(detail.value)} controlId="topic-name" /></FormField>
      <FormField label="Description"><Input value={description} onChange={({ detail }) => setDescription(detail.value)} controlId="topic-description" /></FormField>
    </ActionModal>
  )
}

export default function TopicsPage() {
  const navigate = useNavigate()
  const open = (href) => (e) => { e.preventDefault(); navigate(href) }
  return (
    <ListPage
      noun="topic"
      title="Topics"
      description="A message that is published to a topic goes to all its subscriptions: queues of the project, and webhooks."
      emptyText="Create a topic, then subscribe queues or webhooks to it."
      deleteText="Its subscriptions go too, with what still waits for a webhook. Messages in queues stay."
      fetchItems={api.getTopics}
      remove={api.deleteTopic}
      CreateModal={CreateTopic}
      columns={[
        { id: 'name', header: 'Name', cell: t => <Link href={`/topics/${t.id}`} onFollow={open(`/topics/${t.id}`)}>{t.name}</Link>, isRowHeader: true },
        { id: 'subscriptions', header: 'Subscriptions', cell: t => t.subscriptions },
        { id: 'description', header: 'Description', cell: t => t.description || '-' },
        { id: 'created', header: 'Created', cell: t => fmtDate(t.created_at) },
      ]}
    />
  )
}
