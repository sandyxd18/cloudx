import { useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Checkbox from '@cloudscape-design/components/checkbox'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import DeleteModal from '../DeleteModal.jsx'

export default function DeleteGroups({ groups, onDismiss, onDone }) {
  const toast = useToast()
  const [keep, setKeep] = useState(false)
  const [busy, setBusy] = useState(false)
  const run = async () => {
    setBusy(true)
    let done = 0
    for (const g of groups) {
      try { await api.deleteScalingGroup(g.id, keep); done++ } catch (e) { toast(e.message, 'error') }
    }
    if (done) toast(`${done} scaling group(s) deleted`, 'success')
    onDone(done)
  }
  return (
    <DeleteModal visible itemCount={groups.length} itemName={groups.length === 1 ? groups[0].name : undefined} title="Delete scaling group" loading={busy} onDismiss={onDismiss} onConfirm={run}>
      <SpaceBetween size="s">
        <Box>{keep ? 'The servers stay, and are ordinary servers from then on.' : 'All servers of the group are deleted with it.'}</Box>
        <Checkbox checked={keep} onChange={({ detail }) => setKeep(detail.checked)} data-testid="asg-keep-servers">Keep the servers</Checkbox>
      </SpaceBetween>
    </DeleteModal>
  )
}
