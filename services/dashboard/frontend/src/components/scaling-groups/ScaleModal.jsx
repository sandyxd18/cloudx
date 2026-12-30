import { useState } from 'react'
import Box from '@cloudscape-design/components/box'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import { api } from '../../api.js'
import { numberProblem } from '../../utils/scalingGroups.js'
import ActionModal from '../ActionModal.jsx'

/** Another number of servers for a group. */
export default function ScaleModal({ group, onDismiss, onDone }) {
  const [number, setNumber] = useState(String(group.desired_instances))
  const problem = numberProblem(group, number)
  const submit = async () => { await api.scaleGroup(group.id, Number(number)); onDone() }
  return (
    <ActionModal title={`Scale ${group.name}`} action="Scale" disabled={Boolean(problem)} submit={submit} onDismiss={onDismiss}>
      <FormField label="Servers" constraintText={`From ${group.min_instances} to ${group.max_instances}`} errorText={/whole number/.test(problem) ? problem : ''}>
        <Input type="number" value={number} onChange={({ detail }) => setNumber(detail.value)} data-testid="asg-number" autoFocus />
      </FormField>
      {!problem && Number(number) < group.desired_instances && <Box>Servers are deleted: broken ones first, then the newest one of the zone and node with most of them.</Box>}
    </ActionModal>
  )
}
