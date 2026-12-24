import { useEffect, useState, useCallback } from 'react'
import { useParams } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Badge from '@cloudscape-design/components/badge'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import { api } from '../api.js'
import { useAuth, useToast } from '../context.jsx'
import { PageLoading, TableEmpty, TableNoMatch } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import { downloadTextFile } from '../components/FormPage.jsx'
import RecordModal from '../components/dns/RecordModal.jsx'
import { ImportModal, TransferModal, ZoneModal } from '../components/dns/ZoneModals.jsx'
import ZoneStatus from '../components/dns/ZoneStatus.jsx'
import { withText } from '../utils/dns.js'

export default function DnsZoneDetailPage() {
  const { id } = useParams()
  const toast = useToast()
  const { user } = useAuth()
  const [zone, setZone] = useState(null)
  const [records, setRecords] = useState([])
  const [secondaries, setSecondaries] = useState([])
  const [filter, setFilter] = useState('')
  const [modal, setModal] = useState(null)   // 'record', 'zone', 'import', 'transfer', or the record to change
  const [deleting, setDeleting] = useState(null)
  const [address, setAddress] = useState('')

  const load = useCallback(async () => {
    try {
      const z = await api.getZone(id)
      setZone(z)
      setRecords((await api.getRecordsets(id)).recordsets || [])
      if (z.kind === 'user' && z.scope === 'public') setSecondaries((await api.getSecondaries(id)).secondaries || [])
    } catch (e) {
      toast(e.message, 'error')
    }
  }, [id, toast])

  useEffect(() => { load() }, [load])

  const act = async (fn) => {
    try { await fn(); load() } catch (e) { toast(e.message, 'error') }
  }

  if (!zone) return <PageLoading text="Loading zone" />
  const editable = zone.kind === 'user'
  const proof = zone.verification
  const isAdmin = user?.role === 'admin'

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          description={zone.description}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh" />
              <ButtonDropdown
                items={[
                  { id: 'export', text: 'Export zone file' },
                  { id: 'import', text: 'Import zone file', disabled: !editable },
                  { id: 'zone', text: 'Change settings', disabled: !editable },
                  { id: 'transfer', text: 'Hand over to another project', disabled: !editable },
                ]}
                onItemClick={({ detail }) => (detail.id === 'export' ? act(async () => downloadTextFile(`${zone.name}.zone`, await api.exportZone(id))) : setModal(detail.id))}
              >
                Actions
              </ButtonDropdown>
            </SpaceBetween>
          }
        >
          {zone.name}
        </Header>
      }
    >
      <SpaceBetween size="l">
        {proof && (
          <Alert
            type={zone.proof ? 'info' : 'warning'}
            header={zone.proof ? 'This zone is from before names were checked' : 'VMs do not get this zone from the resolver yet'}
            action={
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => act(async () => { await api.verifyZone(id); toast('The proof is looked for within a minute', 'info') })}>Check now</Button>
                {isAdmin && <Button onClick={() => act(() => api.trustZone(id, true))}>Trust this zone</Button>}
                {isAdmin && zone.proof && <Button onClick={() => act(() => api.trustZone(id, false))}>Do not trust it</Button>}
              </SpaceBetween>
            }
          >
            To prove that the name is yours, {proof.name_server && <>point the domain to <b>{proof.name_server}</b> at your registrar, or </>}
            add this TXT record to the domain where it is now: <b>{proof.txt_name}</b> with the text <b>{proof.txt_value}</b>. An admin can also trust the zone.
          </Alert>
        )}
        <Container header={<Header variant="h2">Details</Header>}>
          <ColumnLayout columns={4} variant="text-grid">
            <div><Header variant="h3">Scope</Header>{zone.scope}</div>
            <div><Header variant="h3">TTL</Header>{zone.ttl}</div>
            <div><Header variant="h3">{zone.name_servers?.length ? 'Name servers' : 'Version'}</Header>{zone.name_servers?.length ? zone.name_servers.join(', ') : zone.serial}</div>
            <div>
              <Header variant="h3">Status</Header>
              <ZoneStatus zone={zone} />
            </div>
          </ColumnLayout>
        </Container>

        <Table
          trackBy="id"
          header={
            <Header variant="h2" counter={`(${records.length})`} actions={editable && <Button variant="primary" onClick={() => setModal('record')}>Add record</Button>}>Records</Header>
          }
          filter={<TextFilter filteringText={filter} filteringPlaceholder="Find records" filteringAriaLabel="Find records" onChange={({ detail }) => setFilter(detail.filteringText)} />}
          items={withText(records, filter, ['name', 'type', 'records', 'description'])}
          empty={filter ? <TableNoMatch onClear={() => setFilter('')} /> : <TableEmpty title="No records" description={editable ? 'Add a record, or import a zone file.' : 'There are none of your projects.'} />}
          columnDefinitions={[
            { id: 'name', header: 'Name', isRowHeader: true, cell: r => r.name },
            { id: 'type', header: 'Type', cell: r => r.type },
            { id: 'records', header: 'Values', cell: r => r.records.map(v => <div key={v}>{v}</div>) },
            { id: 'ttl', header: 'TTL', cell: r => r.ttl || `${zone.ttl} (zone)` },
            { id: 'description', header: 'Description', cell: r => r.description || '—' },
            {
              id: 'actions',
              header: 'Actions',
              cell: r => (r.managed_by
                ? <Badge color="grey">automatic: {r.managed_by.split(':')[0].replaceAll('_', ' ')}</Badge>
                : editable && (
                  <SpaceBetween direction="horizontal" size="s">
                    <Button variant="inline-link" ariaLabel={`Change ${r.name} ${r.type}`} onClick={() => setModal(r)}>Change</Button>
                    <Button variant="inline-link" ariaLabel={`Delete ${r.name} ${r.type}`} onClick={() => setDeleting(r)}>Delete</Button>
                  </SpaceBetween>
                )),
            },
          ]}
        />

        {editable && zone.scope === 'public' && (
          <Table
            trackBy="id"
            header={
              <Header
                variant="h2"
                description="Servers that may copy (AXFR) this zone. So that others ask them too, add them as NS records named @."
                actions={
                  <SpaceBetween direction="horizontal" size="xs">
                    <Input value={address} onChange={({ detail }) => setAddress(detail.value)} placeholder="203.0.113.5" />
                    <Button disabled={!address} onClick={() => act(async () => { await api.addSecondary(id, { address }); setAddress('') })}>Add secondary</Button>
                  </SpaceBetween>
                }
              >
                Secondary servers
              </Header>
            }
            items={secondaries}
            empty={<TableEmpty title="No secondaries" description="Copies of the zone are refused until you add one." />}
            columnDefinitions={[
              { id: 'address', header: 'Address', cell: s => s.address },
              { id: 'actions', header: '', cell: s => <Button variant="inline-link" onClick={() => act(() => api.deleteSecondary(id, s.id))}>Remove</Button> },
            ]}
          />
        )}
        {(modal === 'record' || modal?.id) && <RecordModal zone={zone} record={modal.id ? modal : null} onDismiss={() => setModal(null)} onDone={() => { setModal(null); load() }} />}
        {modal === 'zone' && <ZoneModal zone={zone} onDismiss={() => setModal(null)} onDone={() => { setModal(null); load() }} />}
        {modal === 'import' && <ImportModal zone={zone} onDismiss={() => setModal(null)} onDone={load} />}
        {modal === 'transfer' && <TransferModal zone={zone} onDismiss={() => setModal(null)} />}
        {deleting && (
          <DeleteModal
            visible
            title="Delete record"
            itemCount={1}
            itemName={`${deleting.name} ${deleting.type}`}
            requireText={false}
            onDismiss={() => setDeleting(null)}
            onConfirm={() => { setDeleting(null); act(() => api.deleteRecordset(id, deleting.id)) }}
          />
        )}
      </SpaceBetween>
    </ContentLayout>
  )
}