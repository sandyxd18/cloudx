import { useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty } from '../common.jsx'
import { parseLimit, sizeText } from '../../utils/objects.js'

const RULE_FIELDS = [
  { id: 'expire_days', label: 'Delete objects after (days)' },
  { id: 'old_version_days', label: 'Delete old versions after (days)' },
  { id: 'abort_upload_days', label: 'Drop unfinished uploads after (days)' },
]
const VERSIONING = {
  off: 'What is replaced or deleted is gone.',
  enabled: 'What is replaced or deleted stays as an old version, and uses space.',
  suspended: 'The old versions there are stay; no others are added.',
}

function RuleModal({ save, onDismiss }) {
  const [rule, setRule] = useState({ prefix: '' })
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const submit = async () => {
    const days = Object.fromEntries(RULE_FIELDS.filter(f => rule[f.id]).map(f => [f.id, Number(rule[f.id])]))
    if (!Object.keys(days).length) { setError('Enter a number of days in one of the fields.'); return }
    setLoading(true); setError('')
    try { await save({ prefix: rule.prefix, ...days }); onDismiss() } catch (e) { setError(e.message); setLoading(false) }
  }
  return (
    <Modal visible onDismiss={onDismiss} header="Add lifecycle rule" footer={
      <Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={onDismiss}>Cancel</Button>
        <Button variant="primary" loading={loading} onClick={submit} data-testid="rule-submit">Add rule</Button>
      </SpaceBetween></Box>
    }>
      <SpaceBetween size="m">
        {error && <Box color="text-status-error">{error}</Box>}
        <Box variant="p">A rule starts to work within a few minutes, also on objects that are old enough already.</Box>
        <FormField label="Key prefix" description="Empty for all objects."><Input value={rule.prefix} onChange={({ detail }) => setRule(r => ({ ...r, prefix: detail.value }))} placeholder="tmp/" controlId="rule-prefix" /></FormField>
        {RULE_FIELDS.map(f => (
          <FormField key={f.id} label={f.label}>
            <Input type="number" inputMode="numeric" value={rule[f.id] || ''} onChange={({ detail }) => setRule(r => ({ ...r, [f.id]: detail.value }))} controlId={`rule-${f.id}`} />
          </FormField>
        ))}
      </SpaceBetween>
    </Modal>
  )
}

export default function SettingsTab({ bucket, onChange }) {
  const toast = useToast()
  const [rules, setRules] = useState([])
  const [selected, setSelected] = useState([])
  const [adding, setAdding] = useState(false)
  const [maxBytes, setMaxBytes] = useState(bucket.max_bytes === null ? '' : sizeText(bucket.max_bytes))
  const [maxObjects, setMaxObjects] = useState(String(bucket.max_objects ?? ''))
  const [limitError, setLimitError] = useState('')

  useEffect(() => { api.getBucketLifecycle(bucket.id).then(r => setRules(r.rules)).catch(e => toast(e.message, 'error')) }, [bucket.id, toast])

  const update = async (body, done) => {
    try { await api.updateBucket(bucket.id, body); toast(done, 'success'); onChange() } catch (e) { toast(e.message, 'error') }
  }
  const saveLimits = () => {
    const body = { max_objects: maxObjects === '' ? null : Number(maxObjects) }
    // the text is rounded: send the size only when it was edited
    if (maxBytes !== (bucket.max_bytes === null ? '' : sizeText(bucket.max_bytes))) {
      try { body.max_bytes = parseLimit(maxBytes) } catch (e) { setLimitError(e.message); return }
    }
    setLimitError('')
    update(body, 'Limits saved')
  }
  const saveRules = async (next) => { setRules((await api.setBucketLifecycle(bucket.id, next)).rules); setSelected([]) }

  return (
    <SpaceBetween size="l">
      <Container header={
        <Header variant="h2" actions={
          bucket.versioning === 'enabled'
            ? <Button onClick={() => update({ versioning: 'suspended' }, 'Versioning is suspended')}>Suspend versioning</Button>
            : <Button onClick={() => update({ versioning: 'enabled' }, 'Versioning is enabled')} data-testid="versioning-enable">Enable versioning</Button>
        }>Versioning: {bucket.versioning}</Header>
      }>
        {VERSIONING[bucket.versioning]}
      </Container>
      <Container header={
        <Header variant="h2" description="Objects, old versions and unfinished uploads count. Lowering a limit deletes nothing."
          actions={<Button onClick={saveLimits} data-testid="limits-save">Save limits</Button>}>Limits</Header>
      }>
        <ColumnLayout columns={2}>
          <FormField label="Size" description="Such as 500M or 10G; empty for no limit." errorText={limitError}><Input value={maxBytes} onChange={({ detail }) => setMaxBytes(detail.value)} controlId="limit-bytes" /></FormField>
          <FormField label="Number of objects" description="Empty for no limit."><Input type="number" inputMode="numeric" value={maxObjects} onChange={({ detail }) => setMaxObjects(detail.value)} controlId="limit-objects" /></FormField>
        </ColumnLayout>
      </Container>
      <Table
        selectionType="multi"
        selectedItems={selected}
        onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        ariaLabels={{ selectionGroupLabel: 'Select rules', allItemsSelectionLabel: () => 'Select all', itemSelectionLabel: (_, r) => r.prefix || 'all objects' }}
        columnDefinitions={[
          { id: 'prefix', header: 'Key prefix', cell: r => r.prefix || '(all)', isRowHeader: true },
          ...RULE_FIELDS.map(f => ({ id: f.id, header: f.label, cell: r => r[f.id] ?? '-' })),
        ]}
        items={rules}
        empty={<TableEmpty title="No rules" description="Nothing is deleted by itself." />}
        header={
          <Header variant="h2" actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button disabled={!selected.length} onClick={() => saveRules(rules.filter(r => !selected.includes(r))).then(() => toast('Rules removed', 'success'), e => toast(e.message, 'error'))}>Remove</Button>
              <Button onClick={() => setAdding(true)} data-testid="rule-add">Add rule</Button>
            </SpaceBetween>
          }>Lifecycle rules</Header>
        }
      />
      {adding && <RuleModal save={rule => saveRules([...rules, rule])} onDismiss={() => setAdding(false)} />}
    </SpaceBetween>
  )
}
