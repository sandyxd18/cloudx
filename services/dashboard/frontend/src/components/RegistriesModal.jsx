import { useState } from 'react'
import Button from '@cloudscape-design/components/button'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { TableEmpty } from './common.jsx'

const EMPTY = { name: '', domain: '', username: '', password: '' }

/** The logins of the project at image registries. A password is never shown again. */
export default function RegistriesModal({ items, reload, onDismiss }) {
  const toast = useToast()
  const [form, setForm] = useState(EMPTY)
  const [edit, setEdit] = useState(null) // the login that gets another password
  const [busy, setBusy] = useState(false)
  const set = field => ({ detail }) => setForm(f => ({ ...f, [field]: detail.value }))

  const run = async fn => {
    setBusy(true)
    try {
      await fn()
      setForm(EMPTY)
      setEdit(null)
      await reload()
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setBusy(false)
    }
  }
  const save = () => run(() => (edit
    ? api.changeRegistryLogin(edit.id, { username: form.username, password: form.password })
    : api.createRegistry(form)))

  return (
    <Modal visible size="large" onDismiss={onDismiss} header="Registry logins">
      <SpaceBetween size="l">
        <Table
          variant="embedded"
          trackBy="id"
          items={items}
          columnDefinitions={[
            { id: 'name', header: 'Name', cell: r => r.name },
            { id: 'domain', header: 'Registry', cell: r => r.domain },
            { id: 'username', header: 'Username', cell: r => r.username },
            { id: 'actions', header: 'Actions', cell: r => (
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="inline-link" ariaLabel={`Change the login ${r.name}`} disabled={busy} onClick={() => { setEdit(r); setForm({ ...EMPTY, username: r.username }) }}>Change login</Button>
                <Button variant="inline-link" ariaLabel={`Delete ${r.name}`} disabled={busy} onClick={() => run(() => api.deleteRegistry(r.id))}>Delete</Button>
              </SpaceBetween>
            ) },
          ]}
          empty={<TableEmpty title="No registry logins" description="Add one to run images that need a login." />}
        />
        <Form
          header={<b>{edit ? `Change the login ${edit.name}` : 'Add a login'}</b>}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              {edit && <Button variant="link" onClick={() => { setEdit(null); setForm(EMPTY) }}>Cancel</Button>}
              <Button variant="primary" loading={busy} onClick={save}
                disabled={!form.username || !form.password || (!edit && (!form.name || !form.domain))}>{edit ? 'Save' : 'Add login'}</Button>
            </SpaceBetween>
          }
        >
          <SpaceBetween size="m">
            {!edit && <FormField label="Name"><Input value={form.name} onChange={set('name')} /></FormField>}
            {!edit && <FormField label="Registry" description="As in the name of the image, for example ghcr.io or registry.example.com:5000."><Input value={form.domain} onChange={set('domain')} /></FormField>}
            <FormField label="Username"><Input value={form.username} onChange={set('username')} autoComplete={false} /></FormField>
            <FormField label="Password or token"><Input type="password" value={form.password} onChange={set('password')} autoComplete={false} /></FormField>
          </SpaceBetween>
        </Form>
      </SpaceBetween>
    </Modal>
  )
}
