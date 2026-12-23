import { useCallback, useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Modal from '@cloudscape-design/components/modal'
import SegmentedControl from '@cloudscape-design/components/segmented-control'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { PageLoading, TableEmpty, fmtDate } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import ActionModal from '../components/messaging/ActionModal.jsx'
import Deliveries from '../components/messaging/Deliveries.jsx'
import { QueueSelect } from '../components/messaging/QueueFields.jsx'
import { bodyOf } from '../utils/messages.js'

const targetOf = (s) => (s.type === 'queue' ? s.queue : s.url)

function PublishModal({ topic, onDismiss, onDone }) {
  const [text, setText] = useState('')
  const submit = async () => { onDone(await api.publish(topic.id, bodyOf(text))) }
  return (
    <ActionModal title="Publish message" action="Publish" disabled={!text} submit={submit} onDismiss={onDismiss}>
      <FormField label="Body" description="JSON, or plain text when it is not valid JSON.">
        <Textarea value={text} onChange={({ detail }) => setText(detail.value)} rows={6} spellcheck={false} controlId="publish-body" />
      </FormField>
    </ActionModal>
  )
}

function SubscribeModal({ topic, onDismiss, onDone }) {
  const toast = useToast()
  const [kind, setKind] = useState('queue')
  const [queues, setQueues] = useState([])
  const [queue, setQueue] = useState('')
  const [url, setUrl] = useState('')
  const [dead, setDead] = useState('')
  const [ttl, setTtl] = useState('')
  useEffect(() => {
    api.getQueues().then(r => setQueues(r.items.filter(q => q.project_id === topic.project_id).map(q => q.name))).catch(e => toast(e.message, 'error'))
  }, [topic.project_id, toast])
  const submit = async () => {
    onDone(await api.subscribe(topic.id, {
      ...(kind === 'queue' ? { queue } : { url: url.trim(), ...(dead ? { dead_letter_queue: dead } : {}) }), ...(ttl === '' ? {} : { ttl: Number(ttl) }),
    }))
  }
  return (
    <ActionModal title="Add subscription" action="Subscribe" disabled={!(kind === 'queue' ? queue : url.trim())} submit={submit} onDismiss={onDismiss}>
      <FormField label="Send messages to">
        <SegmentedControl selectedId={kind} onChange={({ detail }) => setKind(detail.selectedId)} label="Send messages to"
          options={[{ id: 'queue', text: 'Queue' }, { id: 'webhook', text: 'Webhook' }]} />
      </FormField>
      {kind === 'queue' ? (
        <FormField label="Queue"><QueueSelect value={queue} queues={queues} onChange={setQueue} controlId="subscribe-queue" /></FormField>
      ) : (
        <>
          <FormField label="URL" description="Gets every message with POST. It must have a public address, or one the operator of the cloud allows.">
            <Input value={url} onChange={({ detail }) => setUrl(detail.value)} placeholder="https://example.org/hook" type="url" controlId="subscribe-url" />
          </FormField>
          <FormField label="Dead-letter queue" description="For messages that did not arrive after five attempts.">
            <QueueSelect value={dead} queues={queues} onChange={setDead} controlId="subscribe-dead-letter" />
          </FormField>
        </>
      )}
      <FormField label="Ends after (seconds)" description="Empty: it does not end."><Input type="number" inputMode="numeric" value={ttl} onChange={({ detail }) => setTtl(detail.value)} controlId="subscribe-ttl" /></FormField>
    </ActionModal>
  )
}

function SecretModal({ secret, onDismiss }) {
  return (
    <Modal visible onDismiss={onDismiss} header="Secret of the webhook" footer={<Box float="right"><Button variant="primary" onClick={onDismiss} data-testid="secret-done">Done</Button></Box>}>
      <SpaceBetween size="m">
        <Alert type="warning" statusIconAriaLabel="Warning">Copy it now: it will not be shown again.</Alert>
        <CopyToClipboard variant="inline" textToCopy={secret} copyButtonAriaLabel="Copy secret" copySuccessText="Copied" copyErrorText="Could not copy" />
        <Box variant="p">Every request is signed with it. The endpoint checks the header X-CloudX-Signature to know that the message comes from this topic.</Box>
      </SpaceBetween>
    </Modal>
  )
}

export default function TopicDetailPage() {
  const { id } = useParams()
  const toast = useToast()
  const [topic, setTopic] = useState(null)
  const [subs, setSubs] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState(null)   // id of a subscription
  const [modal, setModal] = useState(null)         // 'publish' | 'subscribe' | 'delete'
  const [secret, setSecret] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => Promise.all([api.getTopic(id), api.getSubscriptions(id)]).then(([t, s]) => { setTopic(t); setSubs(s.items) })
    .catch(e => toast(e.message, 'error')).finally(() => setLoading(false)), [id, toast])
  useEffect(() => { load() }, [load])

  if (loading) return <PageLoading text="Loading topic" />
  if (!topic) return <Box variant="h2">Topic not found</Box>

  const chosen = subs.find(s => s.id === selected)
  const unsubscribe = async () => {
    setBusy(true)
    try { await api.unsubscribe(topic.id, chosen.id); setModal(null); load() } catch (e) { toast(e.message, 'error') } finally { setBusy(false) }
  }

  return (
    <ContentLayout header={
      <Header variant="h1" description={topic.description} actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button iconName="refresh" onClick={load} ariaLabel="Refresh topic" />
          <Button variant="primary" onClick={() => setModal('publish')} data-testid="topic-publish">Publish message</Button>
        </SpaceBetween>
      }>{topic.name}</Header>
    }>
      <SpaceBetween size="l">
        <Container header={<Header variant="h2">Overview</Header>}>
          <KeyValuePairs columns={4} items={[
            { label: 'Subscriptions', value: subs.length }, { label: 'Created', value: fmtDate(topic.created_at) },
            { label: 'Id', value: topic.id }, { label: 'Project', value: topic.project_id },
          ]} />
        </Container>
        <Table
          selectionType="single"
          selectedItems={chosen ? [chosen] : []}
          onSelectionChange={({ detail }) => setSelected(detail.selectedItems[0]?.id || null)}
          trackBy="id"
          ariaLabels={{ selectionGroupLabel: 'Select a subscription', itemSelectionLabel: (_, s) => targetOf(s) }}
          columnDefinitions={[
            { id: 'type', header: 'Type', cell: s => (s.type === 'queue' ? 'Queue' : 'Webhook') },
            { id: 'target', header: 'Goes to', cell: targetOf, isRowHeader: true },
            { id: 'waiting', header: 'Waiting', cell: s => (s.type === 'queue' ? '-' : s.waiting) },
            { id: 'dead', header: 'Dead-letter queue', cell: s => s.dead_letter_queue || '-' },
            { id: 'ends', header: 'Ends', cell: s => (s.expires_at ? fmtDate(s.expires_at) : 'Never') },
          ]}
          items={subs}
          empty={<TableEmpty title="No subscriptions" description="What is published now goes nowhere." />}
          header={
            <Header variant="h2" counter={`(${subs.length})`} description="Select a webhook to see its deliveries." actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button disabled={!chosen} onClick={() => setModal('delete')} data-testid="unsubscribe">Delete</Button>
                <Button onClick={() => setModal('subscribe')} data-testid="subscribe">Add subscription</Button>
              </SpaceBetween>
            }>Subscriptions</Header>
          }
        />
        {chosen?.type === 'webhook' && <Deliveries key={chosen.id} topic={topic} subscription={chosen} />}
      </SpaceBetween>
      {modal === 'publish' && <PublishModal topic={topic} onDismiss={() => setModal(null)} onDone={r => {
        setModal(null); load()
        toast(r.subscriptions ? `Published to ${r.subscriptions} subscription${r.subscriptions === 1 ? '' : 's'}` : 'Published, but the topic has no subscriptions', r.subscriptions ? 'success' : 'warning')
      }} />}
      {modal === 'subscribe' && <SubscribeModal topic={topic} onDismiss={() => setModal(null)} onDone={s => { setModal(null); setSecret(s.secret || null); load() }} />}
      {modal === 'delete' && <DeleteModal title="Delete subscription" itemName={targetOf(chosen)} requireText={false} loading={busy}
        description={chosen.waiting ? `${chosen.waiting} messages that still wait are dropped.` : undefined} onDismiss={() => setModal(null)} onConfirm={unsubscribe} />}
      {secret && <SecretModal secret={secret} onDismiss={() => setSecret(null)} />}
    </ContentLayout>
  )
}
