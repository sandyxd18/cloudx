import { useState } from 'react'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'
import { copyTargets, shareBody, shareForm } from '../../utils/shares.js'

/** A new share. `snapshot`: with its files; `from`: the share network of the share that it is of. */
export function ShareModal({ nets, snapshot, from, onDismiss, onDone }) {
  const [f, setF] = useState(shareForm(snapshot))
  const set = (k) => (v) => setF({ ...f, [k]: v })
  const options = copyTargets(nets, from).map(n => ({ value: n.id, label: n.name, description: `${n.ip}, ${n.protocol.toUpperCase()}, ${n.share_type}` }))
  const small = Number(f.size) < (snapshot?.size_gb || 1)
  return (
    <ActionModal title={snapshot ? `Create a share from ${snapshot.name}` : 'Create share'} action="Create share" disabled={!f.name.trim() || !f.network || small}
      submit={async () => { await onDone(await api.createShare(shareBody(f))) }} onDismiss={onDismiss}>
      <FormField label="Name"><Input value={f.name} onChange={({ detail }) => set('name')(detail.value)} autoFocus /></FormField>
      <FormField label="Size (GB)" constraintText={snapshot ? `${snapshot.size_gb} to 1000` : '1 to 1000'}>
        <Input type="number" value={f.size} onChange={({ detail }) => set('size')(detail.value)} />
      </FormField>
      <FormField label="Share network" description={from?.share_type === 'lvm' ? 'A copy stays on the storage node of its snapshot.' : 'The address that the share is mounted from.'}>
        <Select selectedOption={f.network} onChange={({ detail }) => set('network')(detail.selectedOption)} options={options} placeholder="Choose a share network" empty="No active share network fits" />
      </FormField>
    </ActionModal>
  )
}

export function ResizeModal({ share, onDismiss, onDone }) {
  const [size, setSize] = useState(String(share.size_gb))
  const gb = Number(size)
  const smaller = gb < share.size_gb
  return (
    <ActionModal title={`Resize ${share.name}`} action={smaller ? 'Make smaller' : 'Make larger'} disabled={!Number.isInteger(gb) || gb < 1 || gb > 1000 || gb === share.size_gb}
      submit={async () => { await (smaller ? api.shrinkShare : api.extendShare)(share.id, gb); await onDone() }} onDismiss={onDismiss}>
      <FormField label="New size (GB)" constraintText="1 to 1000"
        description={smaller ? 'Clients wait while the file system is made smaller. When the files do not fit, the share stays as it is.' : 'The share stays in use while it grows.'}>
        <Input type="number" value={size} onChange={({ detail }) => setSize(detail.value)} autoFocus />
      </FormField>
    </ActionModal>
  )
}

export function NameModal({ title, action, name: before = '', description, submit, onDismiss }) {
  const [name, setName] = useState(before)
  return (
    <ActionModal title={title} action={action} disabled={!name.trim() || name === before} submit={() => submit(name.trim())} onDismiss={onDismiss}>
      <FormField label="Name" description={description}><Input value={name} onChange={({ detail }) => setName(detail.value)} autoFocus /></FormField>
    </ActionModal>
  )
}

const LEVELS = [{ value: 'rw', label: 'Read and write' }, { value: 'ro', label: 'Read only' }]

export function AccessModal({ share, onDismiss, onDone }) {
  const [to, setTo] = useState('')
  const [level, setLevel] = useState(LEVELS[0])
  return (
    <ActionModal title={`Allow access to ${share.name}`} action="Allow" disabled={!to.trim()} onDismiss={onDismiss}
      submit={async () => { await api.addShareAccess(share.id, { to: to.trim(), level: level.value }); await onDone() }}>
      <FormField label="Address or CIDR" constraintText="For example 10.0.0.5 or 10.0.0.0/24, not wider than /8.">
        <Input value={to} onChange={({ detail }) => setTo(detail.value)} autoFocus />
      </FormField>
      <FormField label="Access" description="When several rules fit an address, the narrowest one counts.">
        <Select selectedOption={level} onChange={({ detail }) => setLevel(detail.selectedOption)} options={LEVELS} />
      </FormField>
    </ActionModal>
  )
}
