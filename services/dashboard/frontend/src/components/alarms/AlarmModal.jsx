import { useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Multiselect from '@cloudscape-design/components/multiselect'
import SegmentedControl from '@cloudscape-design/components/segmented-control'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'
import { optionsOf } from '../telemetry/useResources.js'
import { UNITS } from '../../utils/scalingGroups.js'
import { MAX_ACTIONS, RESOURCES, STATES, STATISTICS, alarmBody, alarmErrors, alarmForm, newAction, ruleText } from '../../utils/alarms.js'

const entries = (o, label = (v) => v) => Object.entries(o).map(([value, v]) => ({ value, label: label(v) }))
const COMPARISONS = entries({ '>': 'above', '>=': 'at least', '<': 'below', '<=': 'at most' })
const ON = entries(STATES, v => v[1])
const DOES = entries({ webhook: 'Call a webhook', topic: 'Publish to a topic', scaling_group: 'Change a scaling group' })
const CHANGES = entries({ add: 'Add servers', remove: 'Remove servers' })

/** A Select over plain values. */
function Pick({ value, options, onChange, ...rest }) {
  return <Select selectedOption={options.find(o => o.value === value) || (value ? { value, label: value } : null)} options={options}
    onChange={({ detail }) => onChange(detail.selectedOption.value)} {...rest} />
}

function ActionRow({ action, index, found, set, remove }) {
  const label = `Action ${index + 1}`
  return (
    <Container header={<Header variant="h3" actions={<Button onClick={remove} ariaLabel={`Remove action ${index + 1}`}>Remove</Button>}>{label}</Header>}>
      <SpaceBetween size="s">
        <ColumnLayout columns={2}>
          <FormField label="When the state becomes"><Pick value={action.on} options={ON} onChange={on => set({ on })} /></FormField>
          <FormField label="Do"><Pick value={action.type} options={DOES} onChange={type => set({ type })} data-testid={`action-type-${index}`} /></FormField>
        </ColumnLayout>
        {action.type === 'webhook' && (
          <FormField label="URL" description="Gets a signed POST. It must have a public address, or one the operator of the cloud allows.">
            <Input value={action.url} onChange={({ detail }) => set({ url: detail.value })} placeholder="https://example.org/hook" type="url" controlId={`action-url-${index}`} />
          </FormField>
        )}
        {action.type === 'topic' && (
          <FormField label="Topic" description="Its queues and webhooks get a message.">
            <Pick value={action.topic} options={found.topic.map(t => ({ value: t.name, label: t.name }))} onChange={topic => set({ topic })} placeholder="Choose a topic" empty="The project has no topics"
              data-testid={`action-topic-${index}`} />
          </FormField>
        )}
        {action.type === 'scaling_group' && (
          <>
            <ColumnLayout columns={2}>
              <FormField label="Change"><Pick value={action.change} options={CHANGES} onChange={change => set({ change })} data-testid={`action-change-${index}`} /></FormField>
              <FormField label="Scaling group">
                <Pick value={action.group_id} options={optionsOf(found.group)} onChange={group_id => set({ group_id })} placeholder="Choose a group" empty="The project has no scaling groups"
                  data-testid={`action-group-${index}`} />
              </FormField>
              <FormField label="How many"><Input type="number" value={action.amount} onChange={({ detail }) => set({ amount: detail.value })} controlId={`action-amount-${index}`} /></FormField>
              <FormField label="Of what"><Pick value={action.unit} options={UNITS} onChange={unit => set({ unit })} data-testid={`action-unit-${index}`} /></FormField>
            </ColumnLayout>
            <Checkbox checked={action.repeat} onChange={({ detail }) => set({ repeat: detail.checked })} description="The limits and the cooldown of the group hold.">
              Again every period while the state lasts
            </Checkbox>
          </>
        )}
      </SpaceBetween>
    </Container>
  )
}

export default function AlarmModal({ alarm, alarms, types, found, name, onDismiss, onDone }) {
  const [form, setForm] = useState(() => alarmForm(alarm))
  const [tried, setTried] = useState(false)
  const put = (change) => setForm(f => ({ ...f, ...change }))
  const text = (key) => ({ value: form[key], onChange: ({ detail }) => put({ [key]: detail.value }), controlId: `alarm-${key}` })
  const errors = alarmErrors(form)
  const errorOf = (key) => (tried ? errors[key] : undefined)

  const meter = types[form.metric_type], kind = meter?.resource_type || 'server', [one, many] = RESOURCES[kind]
  const metrics = Object.entries(RESOURCES).map(([type, names]) => ({
    label: names[1][0].toUpperCase() + names[1].slice(1),
    options: Object.values(types).filter(t => t.resource_type === type).map(t => ({ value: t.name, label: t.name, description: t.description })),
  })).filter(g => g.options.length)
  const targets = [
    { value: 'each', label: `Any of the ${many}`, description: `Fires when one ${one} breaches the limit, and says which` },
    { value: 'resource', label: `One ${one}` },
    { value: 'project', label: `All ${many} together`, description: 'The statistic over all of them' },
    ...(kind === 'server' ? [{ value: 'group', label: 'A scaling group', description: 'The statistic over its servers' }] : []),
  ]
  const others = alarms.filter(a => !a.combine && a.id !== alarm?.id).map(a => ({ value: a.id, label: a.name, description: STATES[a.state]?.[1] }))
  const chooseMetric = (metric_type) => {
    const next = types[metric_type]?.resource_type
    put(next === kind ? { metric_type } : { metric_type, resource_id: '', group_id: '', target: form.target === 'group' ? 'each' : form.target })
  }
  const setAction = (i) => (change) => setForm(f => ({ ...f, actions: f.actions.map((a, n) => (n === i ? { ...a, ...change } : a)) }))

  const submit = async () => {
    setTried(true)
    if (Object.keys(errors).length) throw new Error('Something is missing or wrong, see below')
    const body = alarmBody(form, alarm)
    if (!Object.keys(body).length) return onDismiss()
    onDone(alarm ? await api.updateAlarm(alarm.id, body) : await api.createAlarm(body))
  }

  return (
    <ActionModal title={alarm ? 'Edit alarm' : 'Create alarm'} action={alarm ? 'Save' : 'Create'} size="large" submit={submit} onDismiss={onDismiss}>
      <FormField label="Name" errorText={errorOf('name')}><Input {...text('name')} /></FormField>
      {!alarm && (
        <SegmentedControl label="Kind of alarm" selectedId={form.combined ? 'combined' : 'metric'} onChange={({ detail }) => put({ combined: detail.selectedId === 'combined' })}
          options={[{ id: 'metric', text: 'On a metric' }, { id: 'combined', text: 'Combine alarms' }]} />
      )}
      {form.combined ? (
        <ColumnLayout columns={2}>
          <FormField label="Fires when"><Pick value={form.combine} options={entries({ and: 'all of them are in alarm', or: 'one of them is in alarm' })} onChange={combine => put({ combine })} /></FormField>
          <FormField label="Alarms" errorText={errorOf('alarms')}>
            <Multiselect selectedOptions={form.alarms.map(id => others.find(o => o.value === id) || { value: id, label: id })} options={others} placeholder="Choose alarms" empty="Create alarms on metrics first"
              onChange={({ detail }) => put({ alarms: detail.selectedOptions.map(o => o.value) })} deselectAriaLabel={o => `Remove ${o.label}`} data-testid="alarm-members" />
          </FormField>
        </ColumnLayout>
      ) : (
        <>
          <ColumnLayout columns={2}>
            <FormField label="Metric" description={meter?.description}>
              <Pick value={form.metric_type} options={metrics.flatMap(g => g.options)} onChange={chooseMetric} filteringType="auto" data-testid="alarm-metric" />
            </FormField>
            <FormField label="Of" description={targets.find(t => t.value === form.target)?.description}>
              <Pick value={form.target} options={targets} onChange={target => put({ target })} data-testid="alarm-target" />
            </FormField>
          </ColumnLayout>
          {form.target === 'resource' && (
            <FormField label={one[0].toUpperCase() + one.slice(1)} errorText={errorOf('resource_id')}>
              <Pick value={form.resource_id} options={optionsOf(found[kind])} onChange={resource_id => put({ resource_id })} filteringType="auto" placeholder={`Choose a ${one}`} empty={`The project has no ${many}`}
                data-testid="alarm-resource" />
            </FormField>
          )}
          {form.target === 'group' && (
            <FormField label="Scaling group" errorText={errorOf('group_id')}>
              <Pick value={form.group_id} options={optionsOf(found.group)} onChange={group_id => put({ group_id })} placeholder="Choose a group" empty="The project has no scaling groups" data-testid="alarm-group" />
            </FormField>
          )}
          <ColumnLayout columns={3}>
            <FormField label="Statistic"><Pick value={form.statistic} options={entries(STATISTICS)} onChange={statistic => put({ statistic })} /></FormField>
            <FormField label="Is"><Pick value={form.comparison} options={COMPARISONS} onChange={comparison => put({ comparison })} data-testid="alarm-comparison" /></FormField>
            <FormField label={`Threshold${meter && meter.unit !== 'count' && form.statistic !== 'count' ? ` (${meter.unit})` : ''}`} errorText={errorOf('threshold')}><Input type="number" step="any" {...text('threshold')} /></FormField>
          </ColumnLayout>
          <ColumnLayout columns={2}>
            <FormField label="Period (seconds)" description="The statistic is taken over this time." errorText={errorOf('period')}><Input type="number" {...text('period')} /></FormField>
            <FormField label="Periods in a row" description="It fires when all of them breach the limit." errorText={errorOf('evaluation_periods')}><Input type="number" {...text('evaluation_periods')} /></FormField>
          </ColumnLayout>
          {!Object.keys(errors).some(k => k !== 'name' && k !== 'actions') && (
            <Box color="text-body-secondary" data-testid="alarm-summary">{ruleText({ ...alarmBody({ ...form, actions: [] }), combine: null }, types, name)}</Box>
          )}
        </>
      )}
      <FormField label="Actions" description={`What happens when the state changes. At most ${MAX_ACTIONS}.`} errorText={errorOf('actions')} stretch>
        <SpaceBetween size="s">
          {form.actions.map((a, i) => <ActionRow key={a.id || i} action={a} index={i} found={found} set={setAction(i)} remove={() => put({ actions: form.actions.filter((_, n) => n !== i) })} />)}
          <Button iconName="add-plus" disabled={form.actions.length >= MAX_ACTIONS} onClick={() => put({ actions: [...form.actions, newAction()] })} data-testid="alarm-add-action">Add action</Button>
        </SpaceBetween>
      </FormField>
    </ActionModal>
  )
}
