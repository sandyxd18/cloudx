import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Link from '@cloudscape-design/components/link'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import { api } from '../../api.js'
import { useAuth, useToast } from '../../context.jsx'
import { fullName, withText } from '../../utils/dns.js'
import ActionModal from '../ActionModal.jsx'
import DeleteModal from '../DeleteModal.jsx'
import { TableEmpty, TableNoMatch } from '../common.jsx'

const day = (t) => new Date(`${t}Z`).toLocaleString()

/** Records of all zones by name, value or description. */
export function RecordSearch() {
  const navigate = useNavigate()
  const toast = useToast()
  const [text, setText] = useState('')
  const [found, setFound] = useState({ recordsets: [] })
  const [loading, setLoading] = useState(false)
  useEffect(() => {
    if (!text.trim()) { setFound({ recordsets: [] }); return undefined }
    let old = false
    const wait = setTimeout(async () => {
      setLoading(true)
      try { const r = await api.searchRecords(text.trim()); if (!old) setFound(r) } catch (e) { toast(e.message, 'error') } finally { if (!old) setLoading(false) }
    }, 300)
    return () => { old = true; clearTimeout(wait) }
  }, [text, toast])
  return (
    <Table
      header={<Header variant="h2" counter={text.trim() ? `(${found.recordsets.length}${found.truncated ? '+' : ''})` : ''}>Records of all zones</Header>}
      filter={<TextFilter filteringText={text} filteringPlaceholder="Find by name, value or description" filteringAriaLabel="Find records" onChange={({ detail }) => setText(detail.filteringText)} />}
      loading={loading} loadingText="Looking for records" items={found.recordsets} trackBy="id"
      empty={text.trim() ? <TableNoMatch onClear={() => setText('')} /> : <TableEmpty title="Find a record" description="Type a part of its name, value or description." />}
      columnDefinitions={[
        { id: 'name', header: 'Name', isRowHeader: true, cell: r => <Link href={`/dns/${r.zone_id}`} onFollow={e => { e.preventDefault(); navigate(`/dns/${r.zone_id}`) }}>{fullName(r)}</Link> },
        { id: 'type', header: 'Type', cell: r => r.type },
        { id: 'values', header: 'Values', cell: r => r.records.join(', ') },
        { id: 'description', header: 'Description', cell: r => r.description || '—' },
      ]}
    />
  )
}

/** Zones that are offered, by the own project or to it. */
export function Transfers({ onTaken }) {
  const { user } = useAuth()
  const toast = useToast()
  const [items, setItems] = useState([])
  const [form, setForm] = useState(null)
  const [ending, setEnding] = useState(null)
  const load = useCallback(() => api.getTransfers().then(r => setItems(r.transfers)).catch(e => toast(e.message, 'error')), [toast])
  useEffect(() => { load() }, [load])
  const field = (k) => <Input value={form[k]} onChange={({ detail }) => setForm(f => ({ ...f, [k]: detail.value }))} />
  return (
    <>
      <Table
        header={<Header variant="h2" counter={`(${items.length})`} description="Zones on their way from one project to another. Offer one on its page."
          actions={<SpaceBetween direction="horizontal" size="xs"><Button iconName="refresh" ariaLabel="Refresh transfers" onClick={load} /><Button onClick={() => setForm({ id: '', key: '' })}>Take over a zone</Button></SpaceBetween>}>Transfers</Header>}
        items={items} trackBy="id" empty={<TableEmpty title="No transfers" description="Nothing is offered by or to this project." />}
        columnDefinitions={[
          { id: 'zone', header: 'Zone', isRowHeader: true, cell: t => t.zone_name },
          { id: 'from', header: 'Direction', cell: t => (t.project_id === user?.project_id ? 'Offered by this project' : 'Offered to this project') },
          { id: 'to', header: 'For project', cell: t => t.target_project_id || 'Everybody with the key' },
          { id: 'until', header: 'Ends', cell: t => day(t.expires_at) },
          { id: 'actions', header: 'Actions', cell: t => (
            <SpaceBetween direction="horizontal" size="s">
              {t.project_id !== user?.project_id && <Button variant="inline-link" ariaLabel={`Take over ${t.zone_name}`} onClick={() => setForm({ id: t.id, key: '' })}>Take over</Button>}
              <Button variant="inline-link" ariaLabel={`End the offer of ${t.zone_name}`} onClick={() => setEnding(t)}>End offer</Button>
            </SpaceBetween>) },
        ]}
      />
      {form && (
        <ActionModal title="Take over a zone" action="Take over" disabled={!form.id.trim() || !form.key.trim()} onDismiss={() => setForm(null)}
          submit={async () => { const z = await api.acceptTransfer(form.id.trim(), form.key.trim()); toast(`${z.name} is in this project now`, 'success'); setForm(null); load(); onTaken() }}>
          <FormField label="Transfer ID">{field('id')}</FormField>
          <FormField label="Key">{field('key')}</FormField>
        </ActionModal>
      )}
      {ending && (
        <DeleteModal visible title="End offer" confirmButtonText="End offer" itemCount={1} itemName={ending.zone_name} requireText={false} description="The key stops working. The zone stays where it is."
          onDismiss={() => setEnding(null)} onConfirm={async () => { try { await api.endTransfer(ending.id) } catch (e) { toast(e.message, 'error') } setEnding(null); load() }} />
      )}
    </>
  )
}

/** Names that only an admin can create a zone with. */
export function Blacklist() {
  const toast = useToast()
  const [items, setItems] = useState([])
  const [text, setText] = useState('')
  const [form, setForm] = useState(null)
  const load = useCallback(() => api.getBlacklists().then(r => setItems(r.blacklists)).catch(e => toast(e.message, 'error')), [toast])
  useEffect(() => { load() }, [load])
  const shown = withText(items, text, ['pattern', 'description'])
  const field = (k, more) => <Input value={form[k]} onChange={({ detail }) => setForm(f => ({ ...f, [k]: detail.value }))} {...more} />
  return (
    <>
      <Table
        header={<Header variant="h2" counter={`(${items.length})`} description="Only an admin can create a zone with one of these names. Zones that exist stay."
          actions={<Button onClick={() => setForm({ pattern: '', description: '' })}>Add name</Button>}>Reserved names</Header>}
        filter={<TextFilter filteringText={text} filteringPlaceholder="Find names" filteringAriaLabel="Find names" onChange={({ detail }) => setText(detail.filteringText)} />}
        items={shown} trackBy="id" empty={text ? <TableNoMatch onClear={() => setText('')} /> : <TableEmpty title="No reserved names" description="Projects can create a zone with every name that is free." />}
        columnDefinitions={[
          { id: 'pattern', header: 'Name', isRowHeader: true, cell: b => b.pattern },
          { id: 'description', header: 'Description', cell: b => b.description || '—' },
          { id: 'actions', header: 'Actions', cell: b => <Button variant="inline-link" ariaLabel={`Remove ${b.pattern}`} onClick={async () => { try { await api.deleteBlacklist(b.id); toast(`${b.pattern} is free again`, 'success'); load() } catch (e) { toast(e.message, 'error') } }}>Remove</Button> },
        ]}
      />
      {form && (
        <ActionModal title="Reserve a name" action="Add" disabled={!form.pattern.trim()} onDismiss={() => setForm(null)}
          submit={async () => { await api.createBlacklist({ pattern: form.pattern, description: form.description.trim() || null }); setForm(null); load() }}>
          <FormField label="Name" description="* stands for any text: co.id is that name only, *.co.id is everything below it.">{field('pattern', { placeholder: 'co.id' })}</FormField>
          <FormField label={<span>Description <i>- optional</i></span>}>{field('description')}</FormField>
        </ActionModal>
      )}
    </>
  )
}
