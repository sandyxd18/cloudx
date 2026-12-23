import ColumnLayout from '@cloudscape-design/components/column-layout'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'

const NONE = { value: '', label: 'None' }

/** One of the queues of the project, or none. `queues` are names. */
export function QueueSelect({ value, queues, onChange, controlId }) {
  const options = [NONE, ...queues.map(name => ({ value: name, label: name }))]
  return <Select selectedOption={options.find(o => o.value === value) || { value, label: value }} options={options} filteringType="auto"
    onChange={({ detail }) => onChange(detail.selectedOption.value)} controlId={controlId} />
}

/** The settings of a queue, for creating and changing one. */
export default function QueueFields({ form, setForm, queues }) {
  const set = (field, value) => setForm(f => ({ ...f, [field]: value }))
  const number = (field) => (
    <Input type="number" inputMode="numeric" value={form[field]} onChange={({ detail }) => set(field, detail.value)} controlId={`queue-${field}`} />
  )
  return (
    <SpaceBetween size="m">
      <FormField label="Description"><Input value={form.description} onChange={({ detail }) => set('description', detail.value)} controlId="queue-description" /></FormField>
      <ColumnLayout columns={3}>
        <FormField label="Keep messages for (seconds)" constraintText="60 to 1209600 (14 days)">{number('default_ttl')}</FormField>
        <FormField label="Hide new messages for (seconds)" constraintText="0 to 900">{number('default_delay')}</FormField>
        <FormField label="Largest message (bytes)" constraintText="Up to 65536">{number('max_message_bytes')}</FormField>
      </ColumnLayout>
      <ColumnLayout columns={2}>
        <FormField label="Dead-letter queue" description="Messages that were claimed too often go there.">
          <QueueSelect value={form.dead_letter_queue} queues={queues} onChange={v => set('dead_letter_queue', v)} controlId="queue-dead-letter" />
        </FormField>
        {form.dead_letter_queue && <FormField label="Claims before that" description="Without an acknowledgement." constraintText="1 to 100">{number('max_claims')}</FormField>}
      </ColumnLayout>
    </SpaceBetween>
  )
}
