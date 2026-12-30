import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Multiselect from '@cloudscape-design/components/multiselect'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Textarea from '@cloudscape-design/components/textarea'
import Toggle from '@cloudscape-design/components/toggle'
import { initial, missing } from '../utils/loadBalancers.js'

function Control({ field, value, onChange }) {
  const id = `field-${field.key}`
  const set = ({ detail }) => onChange(detail.value)
  if (field.kind === 'select') {
    return <Select controlId={id} selectedOption={field.options.find(o => o.value === value) || (value ? { value, label: value } : null)} options={field.options} filteringType={field.options.length > 20 ? 'auto' : 'none'} onChange={({ detail }) => onChange(detail.selectedOption.value)} />
  }
  if (field.kind === 'many') {
    return <Multiselect controlId={id} selectedOptions={value.map(v => field.options.find(o => o.value === v) || { value: v, label: v })} options={field.options}
      onChange={({ detail }) => onChange(detail.selectedOptions.map(o => o.value))} placeholder="None" empty="Nothing to choose from" />
  }
  if (['lines', 'pem', 'area'].includes(field.kind)) {
    return <Textarea controlId={id} value={value} onChange={set} rows={field.kind === 'lines' ? 3 : 5} placeholder={field.kind === 'pem' ? '-----BEGIN ...' : undefined} spellcheck={false} />
  }
  return <Input controlId={id} type={field.kind === 'number' ? 'number' : 'text'} value={value} onChange={set} />
}

/** The fields of a form as a list, see utils/loadBalancers.js. `row`: what is there already. */
export function FieldList({ fields, values, onChange, row }) {
  const all = { ...row, ...values }
  return (
    <SpaceBetween size="m">
      {fields.filter(f => !f.when || f.when(all)).map(f => {
        const set = v => onChange({ ...values, [f.key]: v })
        if (f.kind === 'bool') return <Toggle key={f.key} checked={!!values[f.key]} onChange={({ detail }) => set(detail.checked)} description={f.hint}>{f.label}</Toggle>
        return (
          <FormField key={f.key} label={f.label} description={f.hint} constraintText={f.kind === 'pem' && row ? 'Leave empty to keep the one that is there.' : f.constraint} controlId={`field-${f.key}`}>
            <Control field={f} value={values[f.key]} onChange={set} />
          </FormField>
        )
      })}
    </SpaceBetween>
  )
}

/** Make or change something in a dialog. `onSubmit(values)` does the request; what it throws is shown. */
export default function FieldsModal({ title, fields, row, submitText, onSubmit, onDismiss }) {
  const [values, setValues] = useState(() => initial(fields, row))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const lacks = missing(fields, { ...row, ...values })

  const submit = async () => {
    setBusy(true)
    setError('')
    try { await onSubmit(values) } catch (e) { setError(e.message); setBusy(false) }
  }

  return (
    <Modal visible size="medium" onDismiss={onDismiss} header={title}
      footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={onDismiss}>Cancel</Button>
        <Button variant="primary" loading={busy} disabled={lacks.length > 0} disabledReason={lacks.length ? `Fill in: ${lacks.join(', ')}` : undefined} onClick={submit} data-testid="fields-submit">
          {submitText || (row ? 'Save' : 'Create')}
        </Button>
      </SpaceBetween></Box>}>
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <FieldList fields={fields} values={values} onChange={setValues} row={row} />
      </SpaceBetween>
    </Modal>
  )
}
