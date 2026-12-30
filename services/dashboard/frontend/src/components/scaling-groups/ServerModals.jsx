import { useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Checkbox from '@cloudscape-design/components/checkbox'
import FormField from '@cloudscape-design/components/form-field'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'

/** A server that is there already becomes one of the group. */
export function AttachModal({ group, members, onDismiss, onDone }) {
  const [servers, setServers] = useState(null)
  const [server, setServer] = useState(null)
  const [mayDelete, setMayDelete] = useState(false)
  useEffect(() => { api.getServers().then(r => setServers(r.items), () => setServers([])) }, [])
  const here = new Set(members.map(m => m.server_id))
  const options = (servers || []).filter(s => s.status === 'ACTIVE' && !here.has(s.id)).map(s => ({ value: s.id, label: s.name, description: s.ip_address }))
  const submit = async () => { await api.attachToGroup(group.id, server.value, !mayDelete); onDone() }
  return (
    <ActionModal title={`Bring a server into ${group.name}`} action="Bring in" disabled={!server} submit={submit} onDismiss={onDismiss}>
      <SpaceBetween size="m">
        <FormField label="Server" description={`The group then has ${group.desired_instances + 1} servers.${group.load_balancer_pool_id ? ' It goes into the pool of the group.' : ''}`}>
          <Select selectedOption={server} options={options} onChange={({ detail }) => setServer(detail.selectedOption)} filteringType="auto" placeholder="Choose a server"
            statusType={servers ? 'finished' : 'loading'} empty="No other server that is ACTIVE" data-testid="asg-attach-server" />
        </FormField>
        <Checkbox checked={mayDelete} onChange={({ detail }) => setMayDelete(detail.checked)} description="Otherwise it is protected: the group never deletes it.">The group may delete it like its other servers</Checkbox>
      </SpaceBetween>
    </ActionModal>
  )
}

/** A server leaves the group and is not deleted. */
export function DetachModal({ group, member, onDismiss, onDone }) {
  const atMinimum = group.desired_instances <= group.min_instances
  const [replace, setReplace] = useState(atMinimum)
  const submit = async () => { await api.detachFromGroup(group.id, member.server_id, replace); onDone() }
  return (
    <ActionModal title={`Take ${member.server_name} out of ${group.name}`} action="Take out" submit={submit} onDismiss={onDismiss}>
      <SpaceBetween size="m">
        <Box>The server is not deleted.{group.load_balancer_pool_id ? ' It leaves the pool of the group.' : ''}</Box>
        <Checkbox checked={replace} disabled={atMinimum} onChange={({ detail }) => setReplace(detail.checked)}
          description={atMinimum ? 'The group has its minimum of servers.' : undefined}>Make another server in its place</Checkbox>
      </SpaceBetween>
    </ActionModal>
  )
}
