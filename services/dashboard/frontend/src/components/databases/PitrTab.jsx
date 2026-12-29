import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import { canManage, daysProblem } from '../../utils/databases.js'
import ActionModal from '../ActionModal.jsx'
import RestoreToTime from './RestoreToTime.jsx'

const local = utc => (utc ? new Date(utc).toLocaleString() : '-')

export default function PitrTab({ instance, onChange, onRestored }) {
  const [modal, setModal] = useState(null) // 'enable' | 'disable' | 'restore'
  const [days, setDays] = useState('7')
  const { id, pitr } = instance
  const close = () => setModal(null)
  const done = async () => { close(); await onChange() }
  return (
    <SpaceBetween size="l">
      {pitr?.error && <Alert type="warning" header="The logs do not arrive">{pitr.error}</Alert>}
      <Container header={
        <Header variant="h2" description="The changes between two backups are kept in a bucket of the project." actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={() => setModal('restore')}>Restore to a time</Button>
            {pitr && <Button onClick={() => setModal('disable')}>Disable</Button>}
            <Button variant={pitr ? 'normal' : 'primary'} disabled={!canManage(instance) || instance.health !== 'up'}
              onClick={() => { setDays(String(pitr?.keep_days || 7)); setModal('enable') }}>{pitr ? 'Change days' : 'Enable'}</Button>
          </SpaceBetween>}>Point-in-time recovery</Header>}>
        {pitr ? (
          <KeyValuePairs columns={4} items={[
            { label: 'Can be restored from', value: pitr.from ? local(pitr.from) : 'After the first backup' },
            { label: 'Until', value: local(pitr.until) },
            { label: 'Kept for', value: pitr.keep_days === 1 ? '1 day' : `${pitr.keep_days} days` },
            { label: 'Backups', value: `Every ${instance.backup_every_hours} hours` },
          ]} />
        ) : <Box>It is off: only backups can be restored.</Box>}
      </Container>
      {modal === 'enable' && (
        <ActionModal title={pitr ? 'Change how long it is kept' : 'Enable point-in-time recovery'} action={pitr ? 'Change' : 'Enable'} disabled={Boolean(daysProblem(days))}
          submit={async () => { await api.enableDatabasePitr(id, Number(days)); await done() }} onDismiss={close}>
          {!pitr && <Alert type="warning">The database restarts once, which takes some seconds. Its logs count in the storage of the project.</Alert>}
          {!pitr && !instance.backup_every_hours && <Box>A backup every 24 hours is scheduled with it.</Box>}
          <FormField label="Days" description="How far back it has to be possible, 1 to 35." errorText={daysProblem(days)}>
            <Input inputMode="numeric" value={days} onChange={({ detail }) => setDays(detail.value.trim())} />
          </FormField>
        </ActionModal>
      )}
      {modal === 'disable' && (
        <ActionModal title="Disable point-in-time recovery" action="Disable" submit={async () => { await api.disableDatabasePitr(id); await done() }} onDismiss={close}>
          <Box>New changes are not kept any more. What can be restored now stays so for as long as its backups are there.</Box>
          {instance.engine === 'mariadb' && <Box>MariaDB restarts once for it.</Box>}
        </ActionModal>
      )}
      {modal === 'restore' && <RestoreToTime id={id} onDismiss={close} onDone={r => { close(); onRestored(r) }} />}
    </SpaceBetween>
  )
}
