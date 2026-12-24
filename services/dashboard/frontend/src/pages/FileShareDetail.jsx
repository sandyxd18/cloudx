import { useEffect, useState, useCallback } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import Header from '@cloudscape-design/components/header'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useAuth, useToast } from '../context.jsx'
import { PageLoading, TableEmpty, fmtBytes, fmtDate } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import { AccessModal, NameModal, ResizeModal, ShareModal } from '../components/file-store/ShareModals.jsx'
import ShareStatus from '../components/file-store/ShareStatus.jsx'
import { busy, mountCommands } from '../utils/shares.js'

function MountCommands({ share, net, level }) {
  return (
    <SpaceBetween size="xs">
      {mountCommands(share, net, level).map(c => (
        <div key={c.label}>
          <Box variant="awsui-key-label">{c.label}{level === 'ro' ? ', read only' : ''}</Box>
          <CopyToClipboard variant="inline" textToCopy={c.command} copyButtonAriaLabel={`Copy the command for ${c.label}`} copySuccessText="Copied" copyErrorText="Could not copy" />
        </div>
      ))}
    </SpaceBetween>
  )
}

export default function FileShareDetailPage() {
  const { id } = useParams()
  const navigate = useNavigate()
  const toast = useToast()
  const { user } = useAuth()
  const [share, setShare] = useState(null)
  const [nets, setNets] = useState([])
  const [rules, setRules] = useState([])
  const [snaps, setSnaps] = useState([])
  const [modal, setModal] = useState(null)   // { kind, item }

  const load = useCallback(async () => {
    try {
      const [s, n, r, x] = await Promise.all([api.getShare(id), api.getShareNetworks(), api.getShareAccess(id), api.getShareSnapshots(id)])
      setShare(s)
      setNets(n.items || [])
      setRules(r.items || [])
      setSnaps(x.items || [])
    } catch (e) {
      toast(e.message, 'error')
      if (e.status === 404) navigate('/file-store')
    }
  }, [id, toast, navigate])

  useEffect(() => { load() }, [load])

  const pending = share && busy([share], snaps)
  useEffect(() => {
    if (!pending) return undefined
    const timer = setInterval(load, 3000)
    return () => clearInterval(timer)
  }, [pending, load])

  if (!share) return <PageLoading text="Loading share" />
  const net = nets.find(n => n.id === share.share_network_id)
  const ready = share.status === 'available'
  const close = () => setModal(null)
  const done = async () => { close(); await load() }
  const confirmed = (fn, after = done) => async () => { try { await fn(); await after() } catch (e) { toast(e.message, 'error'); close() } }
  const readers = share.protocol === 'SMB' && rules.some(r => r.level === 'ro')
  const writers = !readers || rules.some(r => r.level === 'rw')

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh" />
              <ButtonDropdown
                items={[
                  { id: 'resize', text: 'Resize', disabled: !ready },
                  { id: 'rename', text: 'Rename' },
                  { id: 'delete', text: 'Delete', disabled: snaps.length > 0 || share.status === 'deleting', disabledReason: 'Delete its snapshots first' },
                ]}
                onItemClick={({ detail }) => setModal({ kind: detail.id })}
              >
                Actions
              </ButtonDropdown>
            </SpaceBetween>
          }
        >
          {share.name}
        </Header>
      }
    >
      <SpaceBetween size="l">
        {share.status_reason && (
          <Alert type={share.status === 'error' ? 'error' : 'warning'} statusIconAriaLabel={share.status === 'error' ? 'Error' : 'Warning'}
            header={share.status === 'error' ? 'This share does not work' : 'The last change was not made'}>{share.status_reason}</Alert>
        )}
        <Container header={<Header variant="h2">Details</Header>}>
          <KeyValuePairs
            columns={4}
            items={[
              { label: 'Status', value: <ShareStatus of={{ status: share.status }} /> },
              { label: 'Size', value: `${share.size_gb} GB${share.used_bytes == null ? '' : `, ${fmtBytes(share.used_bytes)} used`}` },
              { label: 'Protocol', value: share.protocol },
              { label: 'Share network', value: net ? `${net.name} (${net.ip})` : '—' },
              { label: 'Storage type', value: net?.share_type || '—' },
              ...(user?.role === 'admin' ? [{ label: 'Node', value: net?.host || '—' }] : []),
              { label: 'Created', value: fmtDate(share.created_at) },
              { label: 'ID', value: <CopyToClipboard variant="inline" textToCopy={share.id} copyButtonAriaLabel="Copy ID" copySuccessText="Copied" copyErrorText="Could not copy" /> },
            ]}
          />
        </Container>

        <Container header={<Header variant="h2" description={net?.protocol === 'smb'
          ? 'The command asks for the password of the share network. Linux needs the package cifs-utils.'
          : 'Linux needs the package nfs-common.'}>Mount</Header>}>
          <SpaceBetween size="m">
            {!rules.length && <Alert type="info" statusIconAriaLabel="Info">Nobody can mount this share yet. Allow an address below.</Alert>}
            {writers && <MountCommands share={share} net={net} />}
            {readers && <MountCommands share={share} net={net} level="ro" />}
          </SpaceBetween>
        </Container>

        <Table
          trackBy="id"
          header={<Header variant="h2" counter={`(${rules.length})`} description="Who may mount the share. The firewall of its address follows these rules."
            actions={<Button onClick={() => setModal({ kind: 'access' })}>Allow access</Button>}>Access</Header>}
          columnDefinitions={[
            { id: 'to', header: 'Address', isRowHeader: true, cell: r => r.to },
            { id: 'level', header: 'Access', cell: r => (r.level === 'rw' ? 'Read and write' : 'Read only') },
            { id: 'actions', header: 'Actions', cell: r => <Button variant="inline-link" ariaLabel={`Remove ${r.to}`} onClick={() => setModal({ kind: 'rule', item: r })}>Remove</Button> },
          ]}
          items={rules}
          empty={<TableEmpty title="No access" description="Allow the address of a server, or a whole subnet." />}
        />

        <Table
          trackBy="id"
          header={<Header variant="h2" counter={`(${snaps.length})`} description="The files as they were at one moment"
            actions={<Button disabled={!ready} onClick={() => setModal({ kind: 'snapshot' })}>Create snapshot</Button>}>Snapshots</Header>}
          columnDefinitions={[
            { id: 'name', header: 'Name', isRowHeader: true, cell: s => s.name },
            { id: 'size', header: 'Size', cell: s => `${s.size_gb} GB` },
            { id: 'status', header: 'Status', cell: s => <ShareStatus of={s} /> },
            { id: 'created', header: 'Created', cell: s => fmtDate(s.created_at) },
            { id: 'actions', header: 'Actions', cell: s => (
              <ButtonDropdown variant="inline-icon" ariaLabel={`Actions for ${s.name}`} expandToViewport
                items={[
                  { id: 'copy', text: 'Create a share from it', disabled: s.status !== 'available' },
                  { id: 'revert', text: 'Go back to it', disabled: s.status !== 'available' || !ready },
                  { id: 'unsnap', text: 'Delete', disabled: s.status === 'deleting' },
                ]}
                onItemClick={({ detail }) => setModal({ kind: detail.id, item: s })} />
            ) },
          ]}
          items={snaps}
          empty={<TableEmpty title="No snapshots" description="A snapshot is made while the share is in use." />}
        />
      </SpaceBetween>

      {modal?.kind === 'resize' && <ResizeModal share={share} onDismiss={close} onDone={done} />}
      {modal?.kind === 'rename' && <NameModal title={`Rename ${share.name}`} action="Rename" name={share.name} onDismiss={close} submit={async name => { await api.renameShare(id, name); await done() }} />}
      {modal?.kind === 'access' && <AccessModal share={share} onDismiss={close} onDone={done} />}
      {modal?.kind === 'snapshot' && (
        <NameModal title={`Create a snapshot of ${share.name}`} action="Create snapshot" description="What a server has written and not sent yet is not in it. Run sync there first when that matters."
          onDismiss={close} submit={async name => { await api.createShareSnapshot({ share_id: id, name }); await done() }} />
      )}
      {modal?.kind === 'copy' && <ShareModal nets={nets} snapshot={modal.item} from={net} onDismiss={close} onDone={s => { close(); navigate(`/file-store/${s.id}`) }} />}
      {modal?.kind === 'revert' && (
        <DeleteModal title={`Go back to ${modal.item.name}`} confirmButtonText="Go back" itemName={`everything written to ${share.name} since ${fmtDate(modal.item.created_at)}`}
          description={`The share gets the files and the size (${modal.item.size_gb} GB) of the snapshot. Clients wait for some seconds.`} onDismiss={close} onConfirm={confirmed(() => api.revertShare(id, modal.item.id))} />
      )}
      {modal?.kind === 'rule' && (
        <DeleteModal title="Remove access" confirmButtonText="Remove" itemName={modal.item.to} description="Its servers lose the share at once, also when it is mounted." requireText={false}
          onDismiss={close} onConfirm={confirmed(() => api.deleteShareAccess(id, modal.item.id))} />
      )}
      {modal?.kind === 'unsnap' && <DeleteModal title="Delete snapshot" itemName={modal.item.name} requireText={false} onDismiss={close} onConfirm={confirmed(() => api.deleteShareSnapshot(modal.item.id))} />}
      {modal?.kind === 'delete' && (
        <DeleteModal title="Delete share" itemName={share.name} description="Its files are deleted with it." onDismiss={close}
          onConfirm={confirmed(() => api.deleteShare(id), async () => navigate('/file-store'))} />
      )}
    </ContentLayout>
  )
}
