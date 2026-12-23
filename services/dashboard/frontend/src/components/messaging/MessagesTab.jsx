import { useCallback, useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty } from '../common.jsx'
import DeleteModal from '../DeleteModal.jsx'
import ActionModal from '../ActionModal.jsx'
import { bodyOf, bodyText, duration, originText } from '../../utils/messages.js'

const STATES = { free: ['pending', 'Waiting'], claimed: ['in-progress', 'Claimed'], delayed: ['stopped', 'Delayed'] }

function SendModal({ queue, onDismiss, onDone }) {
  const [text, setText] = useState('')
  const [ttl, setTtl] = useState('')
  const [delay, setDelay] = useState('')
  const submit = async () => {
    await api.postMessage(queue.id, { body: bodyOf(text), ...(ttl === '' ? {} : { ttl: Number(ttl) }), ...(delay === '' ? {} : { delay: Number(delay) }) })
    onDone()
  }
  return (
    <ActionModal title="Send message" action="Send" disabled={!text} submit={submit} onDismiss={onDismiss}>
      <FormField label="Body" description="JSON, or plain text when it is not valid JSON.">
        <Textarea value={text} onChange={({ detail }) => setText(detail.value)} rows={6} spellcheck={false} controlId="message-body" />
      </FormField>
      <ColumnLayout columns={2}>
        <FormField label="Keep for (seconds)"><Input type="number" inputMode="numeric" value={ttl} placeholder={String(queue.default_ttl)} onChange={({ detail }) => setTtl(detail.value)} controlId="message-ttl" /></FormField>
        <FormField label="Hide for (seconds)"><Input type="number" inputMode="numeric" value={delay} placeholder={String(queue.default_delay)} onChange={({ detail }) => setDelay(detail.value)} controlId="message-delay" /></FormField>
      </ColumnLayout>
    </ActionModal>
  )
}

export default function MessagesTab({ queue, onChange }) {
  const toast = useToast()
  const [items, setItems] = useState([])
  const [next, setNext] = useState(null)
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null)   // 'send' | 'purge'
  const [busy, setBusy] = useState(false)

  const load = useCallback(async (marker) => {
    setLoading(true)
    try {
      const page = await api.getMessages(queue.id, { limit: 50, marker })
      setItems(old => (marker ? [...old, ...page.items] : page.items))
      setNext(page.next)
      if (!marker) setSelected([])
    } catch (e) { toast(e.message, 'error') } finally { setLoading(false) }
  }, [queue.id, toast])
  useEffect(() => { load() }, [load])

  const changed = () => { setModal(null); load(); onChange() }
  const remove = async () => {
    setBusy(true)
    try {
      const claimed = []
      for (let i = 0; i < selected.length; i += 20) claimed.push(...(await api.deleteMessages(queue.id, selected.slice(i, i + 20).map(m => m.id))).claimed)
      if (claimed.length) toast(`${claimed.length} not deleted: a consumer has claimed them`, 'warning')
      changed()
    } catch (e) { toast(e.message, 'error') } finally { setBusy(false) }
  }
  const purge = async () => {
    setBusy(true)
    try { toast(`${(await api.purgeQueue(queue.id)).deleted} messages deleted`, 'success'); changed() } catch (e) { toast(e.message, 'error') } finally { setBusy(false) }
  }

  return (
    <>
      <Table
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        trackBy="id"
        ariaLabels={{ selectionGroupLabel: 'Select messages', allItemsSelectionLabel: () => 'Select all', itemSelectionLabel: (_, m) => `Message ${m.id}` }}
        columnDefinitions={[
          { id: 'id', header: 'Id', cell: m => m.id, isRowHeader: true },
          { id: 'body', header: 'Body', cell: m => <Box variant="code">{bodyText(m.body)}</Box> },
          { id: 'state', header: 'State', cell: m => <StatusIndicator type={STATES[m.state][0]}>{STATES[m.state][1]}</StatusIndicator> },
          { id: 'ttl', header: 'Kept for', cell: m => duration(m.ttl) },
          { id: 'deliveries', header: 'Claimed', cell: m => `${m.deliveries} times` },
          { id: 'origin', header: 'From', cell: m => originText(m.origin) },
        ]}
        items={items}
        loading={loading && !items.length}
        loadingText="Loading messages"
        empty={<TableEmpty title="No messages" description="Producers post messages with the API, the CLI or the button above." />}
        footer={next && <Box textAlign="center"><Button loading={loading} onClick={() => load(next)}>Load more</Button></Box>}
        header={
          <Header variant="h2" description="Looking at messages does not claim them." actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={() => { load(); onChange() }} ariaLabel="Refresh messages" />
              <Button disabled={!selected.length} loading={busy && !modal} onClick={remove} data-testid="messages-delete">Delete</Button>
              <Button disabled={!queue.messages} onClick={() => setModal('purge')} data-testid="queue-purge">Purge queue</Button>
              <Button variant="primary" onClick={() => setModal('send')} data-testid="message-send">Send message</Button>
            </SpaceBetween>
          }>Messages</Header>
        }
      />
      {modal === 'send' && <SendModal queue={queue} onDismiss={() => setModal(null)} onDone={() => { toast('Message sent', 'success'); changed() }} />}
      {modal === 'purge' && <DeleteModal title="Purge queue" confirmButtonText="Delete all messages" itemName={`all messages of ${queue.name}`}
        description="Also those that a consumer has claimed. This cannot be undone." loading={busy} onDismiss={() => setModal(null)} onConfirm={purge} />}
    </>
  )
}
