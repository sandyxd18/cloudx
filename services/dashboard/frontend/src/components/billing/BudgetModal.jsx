import { useState } from 'react'
import Button from '@cloudscape-design/components/button'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'
import { BASES, MAX_NOTIFICATIONS, budgetBody, budgetErrors, budgetForm, newNotification } from '../../utils/billing.js'
import { Pick, Text, useProjects } from './fields.jsx'

const entries = (o) => Object.entries(o).map(([value, label]) => ({ value, label }))
const DOES = entries({ webhook: 'Call a webhook', topic: 'Publish to a topic' })

export default function BudgetModal({ budget, currency, topics, onDismiss, onDone }) {
  const { many, options, domain } = useProjects()
  const [form, setForm] = useState(() => budgetForm(budget))
  const [tried, setTried] = useState(false)
  const put = (change) => setForm(f => ({ ...f, ...change }))
  const text = (key) => ({ value: form[key], onChange: v => put({ [key]: v }), controlId: `budget-${key}` })
  const errors = budgetErrors(form)
  const errorOf = (key) => (tried ? errors[key] : undefined)
  const setOne = (i, change) => put({ notifications: form.notifications.map((n, k) => (k === i ? { ...n, ...change } : n)) })

  const submit = async () => {
    setTried(true)
    if (Object.keys(errors).length) throw new Error('Something is missing or wrong, see below')
    const body = budgetBody(form, budget)
    if (!Object.keys(body).length) return onDismiss()
    onDone(budget ? await api.updateBudget(budget.id, body) : await api.createBudget(body))
  }

  return (
    <ActionModal title={budget ? 'Edit budget' : 'Create budget'} action={budget ? 'Save' : 'Create'} size="large" submit={submit} onDismiss={onDismiss}>
      <ColumnLayout columns={2}>
        <FormField label="Name" errorText={errorOf('name')}><Text {...text('name')} /></FormField>
        <FormField label={`Amount per month (${currency || 'currency of the cloud'})`} description="Without tax" errorText={errorOf('amount')}><Text type="number" step="any" {...text('amount')} /></FormField>
        <FormField label="Compare" description={form.basis === 'forecast' ? 'Warns early, when the month will cost that much if everything stays as it is.' : 'Warns when that much was spent.'}>
          <Pick value={form.basis} options={entries(BASES)} onChange={basis => put({ basis })} data-testid="budget-basis" />
        </FormField>
        <FormField label="Warn at (percent)" description="Each one warns once a month." errorText={errorOf('thresholds')}><Text {...text('thresholds')} /></FormField>
      </ColumnLayout>
      {!budget && many && (
        <FormField label="For">
          <Pick value={form.project_id} options={[{ value: '', label: 'The project in use' }, ...(domain ? [{ value: `domain:${domain}`, label: 'All projects of the domain together' }] : []), ...options]} onChange={project_id => put({ project_id })} filteringType="auto" data-testid="budget-project" />
        </FormField>
      )}
      <FormField label="Notifications" description={`Who gets the warnings. At most ${MAX_NOTIFICATIONS}. A budget only warns; it stops nothing.`} errorText={errorOf('notifications')} stretch>
        <SpaceBetween size="s">
          {form.notifications.map((n, i) => (
            <Container key={n.id || i} header={<Header variant="h3" actions={<Button ariaLabel={`Remove notification ${i + 1}`} onClick={() => put({ notifications: form.notifications.filter((_, k) => k !== i) })}>Remove</Button>}>{`Notification ${i + 1}`}</Header>}>
              <ColumnLayout columns={2}>
                <FormField label="Do"><Pick value={n.type} options={DOES} onChange={type => setOne(i, { type })} data-testid={`notification-type-${i}`} /></FormField>
                {n.type === 'webhook'
                  ? <FormField label="URL" description="Gets a signed POST. It must have a public address, or one the operator of the cloud allows."><Text type="url" value={n.url} onChange={url => setOne(i, { url })} placeholder="https://example.org/hook" controlId={`notification-url-${i}`} /></FormField>
                  : <FormField label="Topic" description="Its queues and webhooks get a message."><Pick value={n.topic} options={topics.map(t => ({ value: t.name, label: t.name }))} onChange={topic => setOne(i, { topic })} placeholder="Choose a topic" empty="The project has no topics" data-testid={`notification-topic-${i}`} /></FormField>}
              </ColumnLayout>
            </Container>
          ))}
          <Button iconName="add-plus" disabled={form.notifications.length >= MAX_NOTIFICATIONS} onClick={() => put({ notifications: [...form.notifications, newNotification()] })} data-testid="budget-add-notification">Add notification</Button>
        </SpaceBetween>
      </FormField>
    </ActionModal>
  )
}
