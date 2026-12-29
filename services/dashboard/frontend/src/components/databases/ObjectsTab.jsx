import { useCallback, useEffect, useState } from 'react'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Multiselect from '@cloudscape-design/components/multiselect'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { canManage, objectNameProblem } from '../../utils/databases.js'
import ActionModal from '../ActionModal.jsx'
import DeleteModal from '../DeleteModal.jsx'
import { TableEmpty } from '../common.jsx'
import PasswordModal from './PasswordModal.jsx'

const BUSY_REFRESH = 3000
const options = names => names.map(value => ({ value, label: value }))
const status = o => <StatusIndicator type={o.status === 'active' ? 'success' : o.status === 'error' ? 'error' : 'in-progress'}>{o.error || o.status}</StatusIndicator>

function NameField({ value, onChange }) {
  return (
    <FormField label="Name" constraintText="Lower case letters, digits and _, a letter first, at most 32." errorText={value && objectNameProblem(value)}>
      <Input value={value} onChange={({ detail }) => onChange(detail.value)} controlId="object-name" />
    </FormField>
  )
}

function CreateDatabase({ instance, onDismiss, onDone }) {
  const [name, setName] = useState('')
  const submit = async () => { await api.createDatabaseSchema(instance.id, name); onDone() }
  return <ActionModal title="Create database" action="Create" disabled={Boolean(objectNameProblem(name))} submit={submit} onDismiss={onDismiss}><NameField value={name} onChange={setName} /></ActionModal>
}

function CreateUser({ instance, databases, onDismiss, onDone }) {
  const [name, setName] = useState('')
  const [may, setMay] = useState([])
  const submit = async () => { const u = await api.createDatabaseUser(instance.id, { name, databases: may.map(o => o.value) }); onDone([u.name, u.password]) }
  return (
    <ActionModal title="Create user" action="Create" disabled={Boolean(objectNameProblem(name))} submit={submit} onDismiss={onDismiss}>
      <NameField value={name} onChange={setName} />
      <FormField label="Databases" description="The user can read and change everything in these.">
        <Multiselect selectedOptions={may} onChange={({ detail }) => setMay(detail.selectedOptions)} options={options(databases)} placeholder="Choose databases" empty="No databases" />
      </FormField>
    </ActionModal>
  )
}

function Access({ instance, user, databases, onDismiss, onDone }) {
  const [may, setMay] = useState(options(user.databases))
  const now = may.map(o => o.value)
  const submit = async () => {
    for (const d of now.filter(d => !user.databases.includes(d))) await api.grantDatabase(instance.id, user.name, d)
    for (const d of user.databases.filter(d => !now.includes(d))) await api.revokeDatabase(instance.id, user.name, d)
    onDone()
  }
  return (
    <ActionModal title={`Databases of ${user.name}`} action="Save" submit={submit} onDismiss={onDismiss}>
      <FormField label="Databases">
        <Multiselect selectedOptions={may} onChange={({ detail }) => setMay(detail.selectedOptions)} options={options(databases)} placeholder="Choose databases" empty="No databases" />
      </FormField>
    </ActionModal>
  )
}

/** The databases in an instance and its users. The agent does what is asked within some seconds. */
export default function ObjectsTab({ instance }) {
  const toast = useToast()
  const [databases, setDatabases] = useState(null)
  const [users, setUsers] = useState([])
  const [db, setDb] = useState([])
  const [user, setUser] = useState([])
  const [modal, setModal] = useState(null)
  const [secret, setSecret] = useState(null)
  const [deleting, setDeleting] = useState(false)
  const id = instance.id

  const load = useCallback(() => Promise.all([api.getDatabaseSchemas(id), api.getDatabaseUsers(id)])
    .then(([d, u]) => { setDatabases(d.items); setUsers(u.items) }).catch(e => { setDatabases(d => d || []); toast(e.message, 'error') }), [id, toast])
  useEffect(() => { load() }, [load])
  const busy = [...(databases || []), ...users].some(o => !['active', 'error'].includes(o.status))
  useEffect(() => {
    if (!busy) return undefined
    const timer = setInterval(load, BUSY_REFRESH)
    return () => clearInterval(timer)
  }, [busy, load])

  const can = canManage(instance)
  const names = (databases || []).filter(d => d.status !== 'deleting').map(d => d.name)
  const chosen = { db: (databases || []).find(d => d.name === db[0]?.name), user: users.find(u => u.name === user[0]?.name) }
  const done = (password) => { setModal(null); if (password) setSecret(password); load() }
  const newPassword = async () => {
    try { const r = await api.setDatabaseUserPassword(id, chosen.user.name); done([chosen.user.name, r.password]) } catch (e) { toast(e.message, 'error') }
  }
  const remove = async () => {
    setDeleting(true)
    try {
      if (modal === 'delete-db') await api.deleteDatabaseSchema(id, chosen.db.name)
      else await api.deleteDatabaseUser(id, chosen.user.name)
      done()
    } catch (e) { toast(e.message, 'error') } finally { setDeleting(false) }
  }

  return (
    <SpaceBetween size="l">
      <Table
        variant="container" trackBy="name" selectionType="single" loading={!databases} loadingText="Loading databases" items={databases || []}
        ariaLabels={{ selectionGroupLabel: 'Databases', itemSelectionLabel: (_, d) => d.name }}
        selectedItems={chosen.db ? [chosen.db] : []} onSelectionChange={({ detail }) => setDb(detail.selectedItems)}
        header={<Header variant="h2" counter={`(${(databases || []).length})`} actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Button disabled={!can || !chosen.db} onClick={() => setModal('delete-db')}>Delete</Button>
            <Button disabled={!can} onClick={() => setModal('db')}>Create database</Button>
          </SpaceBetween>}>Databases</Header>}
        columnDefinitions={[
          { id: 'name', header: 'Name', cell: d => d.name, isRowHeader: true },
          { id: 'status', header: 'Status', cell: status },
        ]}
        empty={<TableEmpty title="No databases" description="Create one, then a user that may use it." />}
      />
      <Table
        variant="container" trackBy="name" selectionType="single" loading={!databases} loadingText="Loading users" items={users}
        ariaLabels={{ selectionGroupLabel: 'Users', itemSelectionLabel: (_, u) => u.name }}
        selectedItems={chosen.user ? [chosen.user] : []} onSelectionChange={({ detail }) => setUser(detail.selectedItems)}
        header={<Header variant="h2" counter={`(${users.length})`} actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Button disabled={!can || !chosen.user} onClick={() => setModal('access')}>Edit databases</Button>
            <Button disabled={!can || !chosen.user} onClick={newPassword}>New password</Button>
            <Button disabled={!can || !chosen.user} onClick={() => setModal('delete-user')}>Delete</Button>
            <Button disabled={!can} onClick={() => setModal('user')}>Create user</Button>
          </SpaceBetween>}>Users</Header>}
        columnDefinitions={[
          { id: 'name', header: 'Name', cell: u => u.name, isRowHeader: true },
          { id: 'databases', header: 'Databases', cell: u => u.databases.join(', ') || '-' },
          { id: 'status', header: 'Status', cell: status },
        ]}
        empty={<TableEmpty title="No users" description="The administrator is not listed here." />}
      />
      {modal === 'db' && <CreateDatabase instance={instance} onDismiss={() => setModal(null)} onDone={done} />}
      {modal === 'user' && <CreateUser instance={instance} databases={names} onDismiss={() => setModal(null)} onDone={done} />}
      {modal === 'access' && chosen.user && <Access instance={instance} user={chosen.user} databases={names} onDismiss={() => setModal(null)} onDone={done} />}
      {(modal === 'delete-db' || modal === 'delete-user') && (
        <DeleteModal visible itemName={(modal === 'delete-db' ? chosen.db : chosen.user)?.name} title={modal === 'delete-db' ? 'Delete database' : 'Delete user'}
          loading={deleting} onDismiss={() => setModal(null)} onConfirm={remove} />
      )}
      {secret && <PasswordModal user={secret[0]} password={secret[1]} onDismiss={() => setSecret(null)} />}
    </SpaceBetween>
  )
}
