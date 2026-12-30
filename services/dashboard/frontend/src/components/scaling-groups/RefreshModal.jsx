import { useState } from 'react'
import Box from '@cloudscape-design/components/box'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'

/** Renew the servers of a group from its newest template. */
export default function RefreshModal({ group, onDismiss, onDone }) {
  const [atOnce, setAtOnce] = useState('')
  const wrong = atOnce !== '' && !/^[1-9]\d{0,3}$/.test(atOnce)
  const submit = async () => { await api.refreshGroup(group.id, atOnce ? Number(atOnce) : null); onDone() }
  const room = group.max_instances > group.desired_instances
  return (
    <ActionModal title={`Renew the servers of ${group.name}`} action="Renew" disabled={wrong} submit={submit} onDismiss={onDismiss}>
      <SpaceBetween size="m">
        <Box>
          {group.outdated_count} server{group.outdated_count === 1 ? ' is' : 's are'} replaced by new ones from version {group.template_version} of the template. Their disks go with them.{' '}
          {room ? 'A new server has to work before an old one goes.' : 'The group has its maximum of servers, so an old server goes before its new one is made.'} Protected and locked servers stay.
        </Box>
        <FormField label="Servers at once" constraintText="Empty: a tenth of the group" errorText={wrong ? 'A whole number, 1 or more.' : ''}>
          <Input type="number" value={atOnce} onChange={({ detail }) => setAtOnce(detail.value)} data-testid="asg-at-once" autoFocus />
        </FormField>
      </SpaceBetween>
    </ActionModal>
  )
}
