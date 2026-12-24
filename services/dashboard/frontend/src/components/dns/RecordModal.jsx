import { useState } from 'react'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../../api.js'
import { RECORD_TYPES, recordBody, recordForm } from '../../utils/dns.js'
import ActionModal from '../ActionModal.jsx'

/** Add a record, or change `record`. */
export default function RecordModal({ zone, record, onDismiss, onDone }) {
  const [form, setForm] = useState(recordForm(record))
  const set = (k) => ({ detail }) => setForm(f => ({ ...f, [k]: detail.value }))
  const type = RECORD_TYPES.find(t => t.value === form.type)
  const submit = async () => {
    if (record) await api.updateRecordset(zone.id, record.id, recordBody(form))
    else await api.createRecordset(zone.id, { name: form.name, type: form.type, ...recordBody(form) })
    onDone()
  }
  return (
    <ActionModal title={record ? `Change ${record.name} ${record.type}` : 'Add record'} action={record ? 'Save' : 'Add record'}
      disabled={!form.name.trim() || !recordBody(form).records.length} submit={submit} onDismiss={onDismiss}>
      {!record && (
        <FormField label="Name" description={`Relative to ${zone.name}; @ is the zone itself`}>
          <Input value={form.name} onChange={set('name')} placeholder="www" />
        </FormField>
      )}
      {!record && (
        <FormField label="Type">
          <Select selectedOption={type} options={RECORD_TYPES} onChange={({ detail }) => setForm(f => ({ ...f, type: detail.selectedOption.value }))} />
        </FormField>
      )}
      <FormField label="Values" description="One per line" constraintText={`For example: ${type?.hint}`}>
        <Textarea value={form.values} onChange={set('values')} rows={4} />
      </FormField>
      <FormField label={<span>TTL <i>- optional</i></span>} constraintText={`60 to 604800 seconds; without one it is that of the zone (${zone.ttl})`}>
        <Input value={form.ttl} onChange={set('ttl')} inputMode="numeric" type="number" />
      </FormField>
      <FormField label={<span>Description <i>- optional</i></span>}>
        <Input value={form.description} onChange={set('description')} />
      </FormField>
    </ActionModal>
  )
}
