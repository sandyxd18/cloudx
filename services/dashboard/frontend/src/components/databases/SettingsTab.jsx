import { useCallback, useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { canManage, settingProblem, settingsChange, settingsForm } from '../../utils/databases.js'

const BUSY_REFRESH = 3000

export default function SettingsTab({ instance, onRestart }) {
  const toast = useToast()
  const [found, setFound] = useState(null)
  const [form, setForm] = useState({})
  const [busy, setBusy] = useState(false)
  const id = instance.id

  const load = useCallback(() => api.getDatabaseSettings(id).then(s => { setFound(s); setForm(settingsForm(s)) }).catch(e => toast(e.message, 'error')), [id, toast])
  useEffect(() => { load() }, [load, instance.health])   // a restart can take settings back
  useEffect(() => {
    if (found?.status !== 'updating') return undefined
    const timer = setInterval(load, BUSY_REFRESH)
    return () => clearInterval(timer)
  }, [found, load])

  if (!found) return <Box>Loading settings</Box>
  const change = settingsChange(found, form)
  const wrong = found.available.some(a => settingProblem(a, form[a.name]))
  const save = async () => {
    setBusy(true)
    try { const s = await api.changeDatabaseSettings(id, change); setFound(s); setForm(settingsForm(s)) } catch (e) { toast(e.message, 'error') } finally { setBusy(false) }
  }
  return (
    <SpaceBetween size="l">
      {found.status === 'error' && <Alert type="error" header="The settings were not taken">{found.error}</Alert>}
      {found.restart_needed && <Alert type="info" action={<Button disabled={!canManage(instance) || instance.health === 'restarting'} onClick={onRestart}>Restart database</Button>}>Some settings take effect when the database is restarted.</Alert>}
      <Container header={<Header variant="h2" description="An empty field is the default of the engine."
        actions={<Button variant="primary" loading={busy || found.status === 'updating'} disabled={!canManage(instance) || wrong || !Object.keys(change).length} onClick={save}>Save settings</Button>}>Settings</Header>}>
        <ColumnLayout columns={2}>
          {found.available.map(a => (
            <FormField key={a.name} label={a.unit ? `${a.name} (${a.unit})` : a.name} description={a.description} errorText={settingProblem(a, form[a.name] ?? '')}>
              <Input value={form[a.name] ?? ''} disabled={!canManage(instance)} inputMode="numeric" placeholder="Default"
                onChange={({ detail }) => setForm(f => ({ ...f, [a.name]: detail.value.trim() }))} />
            </FormField>
          ))}
        </ColumnLayout>
      </Container>
    </SpaceBetween>
  )
}
