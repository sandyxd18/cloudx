import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import FormField from '@cloudscape-design/components/form-field'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'
import { UNITS, priceBody, priceErrors, priceForm, priceScope } from '../../utils/billing.js'
import { Pick, Text, useProjects } from './fields.jsx'

export default function PriceModal({ price, currency, onDismiss, onDone }) {
  const { options } = useProjects()
  const [form, setForm] = useState(() => priceForm(price))
  const [tried, setTried] = useState(false)
  const put = (change) => setForm(f => ({ ...f, ...change }))
  const text = (key) => ({ value: form[key], onChange: v => put({ [key]: v }), controlId: `price-${key}` })
  const errors = priceErrors(form)
  const errorOf = (key) => (tried ? errors[key] : undefined)
  const unit = price?.unit || UNITS[form.resource_type]
  const setTier = (i, change) => put({ tiers: form.tiers.map((t, k) => (k === i ? { ...t, ...change } : t)) })

  const submit = async () => {
    setTried(true)
    if (Object.keys(errors).length) throw new Error('Something is missing or wrong, see below')
    const body = priceBody(form, price)
    if (!Object.keys(body).length) return onDismiss()
    onDone(price ? await api.updateRatingSheet(price.id, body) : await api.createRatingSheet(body))
  }

  return (
    <ActionModal title={price ? `Change the price of ${price.resource_type}` : 'Add price'} action={price ? 'Save' : 'Add'} size="large" submit={submit} onDismiss={onDismiss}>
      {price ? <Box>For: {priceScope(price)}</Box> : (
        <>
          <Alert type="info" statusIconAriaLabel="Info">The most specific price counts: for the project and volume type, for the project, for the volume type, for everyone.</Alert>
          <ColumnLayout columns={form.resource_type === 'volume' ? 3 : 2}>
            <FormField label="Type"><Pick value={form.resource_type} options={Object.keys(UNITS).map(value => ({ value, label: value }))} onChange={resource_type => put({ resource_type })} filteringType="auto" data-testid="price-type" /></FormField>
            <FormField label="Project"><Pick value={form.project_id} options={[{ value: '', label: 'Every project' }, ...options]} onChange={project_id => put({ project_id })} filteringType="auto" data-testid="price-project" /></FormField>
            {form.resource_type === 'volume' && <FormField label="Volume type" description="Empty for all"><Text {...text('volume_type')} /></FormField>}
          </ColumnLayout>
        </>
      )}
      <FormField label="Tiers" description="Prices of the first amounts of a project each month, as the average over the month: up to 100 is 100 GB for the whole month." errorText={errorOf('tiers')} stretch>
        <SpaceBetween size="xs">
          {form.tiers.map((t, i) => (
            <SpaceBetween key={i} direction="horizontal" size="xs" alignItems="center">
              <Box>Up to</Box><Text type="number" step="any" value={t.up_to} onChange={up_to => setTier(i, { up_to })} ariaLabel={`Tier ${i + 1}, up to`} />
              <Box>at</Box><Text type="number" step="any" value={t.rate} onChange={rate => setTier(i, { rate })} ariaLabel={`Tier ${i + 1}, rate`} />
              <Button onClick={() => put({ tiers: form.tiers.filter((_, k) => k !== i) })} ariaLabel={`Remove tier ${i + 1}`}>Remove</Button>
            </SpaceBetween>
          ))}
          <Button iconName="add-plus" onClick={() => put({ tiers: [...form.tiers, { up_to: '', rate: '' }] })} data-testid="price-add-tier">Add tier</Button>
        </SpaceBetween>
      </FormField>
      <ColumnLayout columns={2}>
        <FormField label={`${form.tiers.length ? 'Rate of the rest' : 'Rate'} (${currency} / ${unit})`} errorText={errorOf('rate_per_unit')}><Text type="number" step="any" {...text('rate_per_unit')} /></FormField>
        <FormField label="From" description="Empty: from now on. At the earliest the first day of this month (UTC)." errorText={errorOf('valid_from')}><Text {...text('valid_from')} placeholder="YYYY-MM-DD" /></FormField>
      </ColumnLayout>
      <FormField label="Description"><Text {...text('description')} /></FormField>
      <Checkbox checked={form.is_active} onChange={({ detail }) => put({ is_active: detail.checked })} description="Otherwise the usage is only measured.">Charge for it</Checkbox>
    </ActionModal>
  )
}
