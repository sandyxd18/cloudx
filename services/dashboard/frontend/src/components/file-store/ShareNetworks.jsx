import { useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Tiles from '@cloudscape-design/components/tiles'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty } from '../common.jsx'
import ActionModal from '../ActionModal.jsx'
import DeleteModal from '../DeleteModal.jsx'
import ShareStatus from './ShareStatus.jsx'
import { NameModal } from './ShareModals.jsx'
import { networkBody, networkForm, typeOptions } from '../../utils/shares.js'

const PROTOCOLS = [
  { value: 'nfs', label: 'NFS', description: 'For Linux. Who may mount a share is decided by its address.' },
  { value: 'smb', label: 'SMB', description: 'For Windows, also for Linux. Encrypted, with a password besides the address.' },
]

function NetworkModal({ onDismiss, onDone }) {
  const toast = useToast()
  const [f, setF] = useState(networkForm())
  const [networks, setNetworks] = useState([])
  const [subnets, setSubnets] = useState([])
  const [types, setTypes] = useState([])
  useEffect(() => {
    Promise.all([api.getNetworks(), api.getSubnets(), api.getShareTypes()]).then(([n, s, t]) => {
      setNetworks((n.networks || n.items || n || []).filter(x => !x.external))
      setSubnets(s.subnets || s.items || s || [])
      setTypes(t.items || [])
    }).catch(e => toast(e.message, 'error'))
  }, [toast])
  const set = (more) => setF({ ...f, ...more })
  const on = subnets.filter(s => s.network_id === f.network?.value)
  return (
    <ActionModal title="Create share network" action="Create share network" size="large" disabled={!f.name.trim() || !f.network} onDismiss={onDismiss}
      submit={async () => { await onDone(await api.createShareNetwork(networkBody(f))) }}>
      <FormField label="Name"><Input value={f.name} onChange={({ detail }) => set({ name: detail.value })} autoFocus /></FormField>
      <FormField label="Protocol" description="For all shares of this share network. It cannot be changed later." stretch>
        <Tiles value={f.protocol} onChange={({ detail }) => set({ protocol: detail.value, type: null })} items={PROTOCOLS} columns={2} />
      </FormField>
      <FormField label="Network" description="Servers on this network, or on one that is routed to it, can mount the shares.">
        <Select selectedOption={f.network} onChange={({ detail }) => set({ network: detail.selectedOption, subnet: null })}
          options={networks.map(n => ({ value: n.id, label: n.name }))} placeholder="Choose a network" filteringType="auto" empty="No networks" />
      </FormField>
      {on.length > 1 && (
        <FormField label={<span>Subnet <i>- optional</i></span>}>
          <Select selectedOption={f.subnet} onChange={({ detail }) => set({ subnet: detail.selectedOption })} options={on.map(s => ({ value: s.id, label: s.name, description: s.cidr }))} placeholder="Any" />
        </FormField>
      )}
      <FormField label={<span>Storage type <i>- optional</i></span>}>
        <Select selectedOption={f.type} onChange={({ detail }) => set({ type: detail.selectedOption })} options={typeOptions(types, f.protocol)} placeholder="Default" empty="No types" />
      </FormField>
    </ActionModal>
  )
}

/** The name and the password of a share network, once. */
function PasswordModal({ login, onDismiss }) {
  const value = (text, what) => <CopyToClipboard variant="inline" textToCopy={text} copyButtonAriaLabel={`Copy ${what}`} copySuccessText="Copied" copyErrorText="Could not copy" />
  return (
    <Modal visible onDismiss={onDismiss} header="Name and password for SMB" footer={<Box float="right"><Button variant="primary" onClick={onDismiss} data-testid="secret-done">Done</Button></Box>}>
      <SpaceBetween size="m">
        <Alert type="warning" statusIconAriaLabel="Warning">Copy the password now: it will not be shown again. You can make a new one at any time.</Alert>
        <KeyValuePairs items={[{ label: 'Name', value: value(login.username, 'name') }, { label: 'Password', value: value(login.password, 'password') }]} />
        <Box variant="p">They are for all shares of this share network. A client also needs an access rule for its address.</Box>
      </SpaceBetween>
    </Modal>
  )
}

function MoveModal({ net, nodes, onDismiss, onDone }) {
  const [host, setHost] = useState(null)
  const options = nodes.filter(n => n.host !== net.host && n.status === 'up' && n.enabled && 'ceph' in n.room_gb && n.protocols.includes(net.protocol))
  return (
    <ActionModal title={`Move ${net.name}`} action="Move" disabled={!options.length} onDismiss={onDismiss} submit={async () => { await api.moveShareNetwork(net.id, host?.value); await onDone() }}>
      <Box variant="p">It goes from {net.host} to another node with its shares and its address. Clients wait for some seconds and go on.</Box>
      <FormField label="Node">
        <Select selectedOption={host} onChange={({ detail }) => setHost(detail.selectedOption)} options={options.map(n => ({ value: n.host, label: n.host }))} placeholder="Any that can take it" empty="No other node can take it" />
      </FormField>
    </ActionModal>
  )
}

export default function ShareNetworks({ items, shares, nodes, isAdmin, reload }) {
  const toast = useToast()
  const [modal, setModal] = useState(null)   // { kind, net }
  const [login, setLogin] = useState(null)
  const close = () => setModal(null)
  const done = async () => { close(); await reload() }
  const used = (n) => shares.filter(s => s.share_network_id === n.id).length
  const actions = (n) => [
    { id: 'rename', text: 'Rename' },
    ...(n.protocol === 'smb' ? [{ id: 'password', text: 'New password' }] : []),
    ...(isAdmin ? [{ id: 'move', text: 'Move to another node', disabled: n.share_type !== 'ceph' || !['active', 'error'].includes(n.status), disabledReason: n.share_type !== 'ceph' ? 'The disks of its shares are on this node' : 'It has to be active' }] : []),
    { id: 'delete', text: 'Delete', disabled: used(n) > 0 || n.status === 'deleting', disabledReason: 'It still has shares' },
  ]
  return (
    <>
      <Table
        trackBy="id"
        header={<Header variant="h2" counter={`(${items.length})`} description="An address on one of your networks that shares are mounted from"
          actions={<Button onClick={() => setModal({ kind: 'create' })}>Create share network</Button>}>Share networks</Header>}
        columnDefinitions={[
          { id: 'name', header: 'Name', isRowHeader: true, cell: n => n.name },
          { id: 'protocol', header: 'Protocol', cell: n => n.protocol.toUpperCase() },
          { id: 'ip', header: 'Address', cell: n => n.ip },
          { id: 'type', header: 'Storage type', cell: n => n.share_type },
          { id: 'shares', header: 'Shares', cell: used },
          { id: 'status', header: 'Status', cell: n => <ShareStatus of={n} /> },
          ...(isAdmin ? [{ id: 'host', header: 'Node', cell: n => n.host }] : []),
          { id: 'actions', header: 'Actions', cell: n => <ButtonDropdown variant="inline-icon" ariaLabel={`Actions for ${n.name}`} expandToViewport items={actions(n)} onItemClick={({ detail }) => setModal({ kind: detail.id, net: n })} /> },
        ]}
        items={items}
        empty={<TableEmpty title="No share networks" description="Create one to give shares an address on your network." />}
      />
      {modal?.kind === 'create' && <NetworkModal onDismiss={close} onDone={async n => { if (n.password) setLogin(n); await done() }} />}
      {modal?.kind === 'rename' && <NameModal title={`Rename ${modal.net.name}`} action="Rename" name={modal.net.name} onDismiss={close} submit={async name => { await api.renameShareNetwork(modal.net.id, name); await done() }} />}
      {modal?.kind === 'password' && (
        <ActionModal title={`New password for ${modal.net.name}`} action="Make a new password" onDismiss={close} submit={async () => { setLogin(await api.newSharePassword(modal.net.id)); close() }}>
          <Alert type="warning" statusIconAriaLabel="Warning">The password of now stops working, and clients that are connected with it are cut off. They have to mount again with the new one.</Alert>
        </ActionModal>
      )}
      {modal?.kind === 'move' && <MoveModal net={modal.net} nodes={nodes} onDismiss={close} onDone={done} />}
      {modal?.kind === 'delete' && (
        <DeleteModal title="Delete share network" itemName={modal.net.name} requireText={false} onDismiss={close}
          onConfirm={async () => { try { await api.deleteShareNetwork(modal.net.id) } catch (e) { toast(e.message, 'error') } await done() }} />
      )}
      {login && <PasswordModal login={login} onDismiss={() => setLogin(null)} />}
    </>
  )
}
