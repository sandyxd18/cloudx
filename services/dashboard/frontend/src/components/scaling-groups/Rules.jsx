import { useCallback, useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { groupBody, scheduleFields, scheduleText, stepText, webhookFields } from '../../utils/scalingGroups.js'
import ActionModal from '../ActionModal.jsx'
import FieldsModal from '../Fields.jsx'
import SecretModal from '../SecretModal.jsx'
import { TableEmpty, fmtDate } from '../common.jsx'

const REFRESH = 15000

/** A table of what belongs to a group, with a form to add and a dialog to delete. */
function Rules({ title, one, description, load, columns, fields, add, remove, nameOf, warning, onChanged = () => {}, testid }) {
  const toast = useToast()
  const [items, setItems] = useState(null)
  const [modal, setModal] = useState(null)   // 'add' | 'delete'
  const [picked, setPicked] = useState([])
  const reload = useCallback(() => load().then(setItems), [load])
  useEffect(() => {
    reload().catch(e => { setItems([]); toast(e.message, 'error') })
    const timer = setInterval(() => reload().catch(() => {}), REFRESH)   // the next one shows it
    return () => clearInterval(timer)
  }, [reload, toast])
  const chosen = items?.find(i => i.id === picked[0]?.id)
  const done = async () => { setModal(null); await reload(); onChanged() }
  return (
    <>
      <Table variant="container" trackBy="id" items={items || []} loading={!items} loadingText="Loading" empty={<TableEmpty title={`No ${title.toLowerCase()}`} />} selectionType="single"
        selectedItems={chosen ? [chosen] : []} onSelectionChange={({ detail }) => setPicked(detail.selectedItems)}
        ariaLabels={{ selectionGroupLabel: title, itemSelectionLabel: (_, i) => nameOf(i) }} columnDefinitions={columns}
        header={<Header description={description} actions={<SpaceBetween direction="horizontal" size="xs">
          <Button disabled={!chosen} onClick={() => setModal('delete')} data-testid={`${testid}-delete`}>Delete</Button>
          <Button onClick={() => setModal('add')} data-testid={`${testid}-add`}>Add {one}</Button>
        </SpaceBetween>}>{title}</Header>} />
      {modal === 'add' && <FieldsModal title={`Add a ${one}`} fields={fields} onDismiss={() => setModal(null)} onSubmit={async values => { await add(groupBody(fields, values)); await done() }} />}
      {modal === 'delete' && chosen && (
        <ActionModal title={`Delete the ${one} ${nameOf(chosen)}`} action="Delete" submit={async () => { await remove(chosen); await done() }} onDismiss={() => setModal(null)}>
          <Box>{warning}</Box>
        </ActionModal>)}
    </>
  )
}

const schedules = scheduleFields()
const hooks = webhookFields()

export function Schedules({ group, onChanged }) {
  const load = useCallback(() => api.getGroupSchedules(group.id), [group.id])
  return (
    <Rules title="Schedules" one="schedule" testid="asg-schedule" description="Other limits at certain times. A second schedule takes them back." load={load} onChanged={onChanged}
      fields={schedules} add={b => api.createGroupSchedule(group.id, b)} remove={s => api.deleteGroupSchedule(group.id, s.id)} nameOf={s => s.cron}
      warning="The limits that it set last stay as they are." columns={[
        { id: 'cron', header: 'When', cell: s => <Box variant="code">{s.cron}</Box> },
        { id: 'zone', header: 'Time zone', cell: s => s.timezone },
        { id: 'sets', header: 'Sets', cell: scheduleText },
        { id: 'next', header: 'Next time', cell: s => fmtDate(s.next_at) },
        { id: 'last', header: 'Last time', cell: s => <>{s.last_at ? fmtDate(s.last_at) : '—'}{s.problem && <Box variant="small" display="block" color="text-status-error">{s.problem}</Box>}</> },
      ]} />
  )
}

export function Webhooks({ group }) {
  const [made, setMade] = useState(null)
  const load = useCallback(() => api.getGroupWebhooks(group.id), [group.id])
  return (
    <>
      <Rules title="Webhooks" one="webhook" testid="asg-webhook" description="Addresses that change the group when a program sends a POST to them, without a login. The limits and the cooldown of the group hold." load={load}
        fields={hooks} add={async b => setMade(await api.createGroupWebhook(group.id, b))} remove={w => api.deleteGroupWebhook(group.id, w.id)} nameOf={w => w.name || w.id}
        warning="Programs that use its address get an error from then on." columns={[
          { id: 'name', header: 'Name', cell: w => w.name || '—' },
          { id: 'does', header: 'A call', cell: stepText },
          { id: 'last', header: 'Last call', cell: w => (w.last_called_at ? fmtDate(w.last_called_at) : '—') },
          { id: 'result', header: 'Result', cell: w => w.last_result || '—' },
          { id: 'created', header: 'Created', cell: w => fmtDate(w.created_at) },
        ]} />
      {made && (
        <SecretModal secret={made.url} onDismiss={() => setMade(null)}>
          This address is the secret: whoever knows it can make this one change, so keep it like a password.
        </SecretModal>)}
    </>
  )
}
