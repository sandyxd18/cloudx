import { useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import TextFilter from '@cloudscape-design/components/text-filter'
import Modal from '@cloudscape-design/components/modal'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import ActionModal from '../ActionModal.jsx'
import { ResourceStatus, TableEmpty, TableNoMatch, counterText, fmtDate } from '../common.jsx'
import { amount, day, money, months } from '../../utils/billing.js'
import { Pick, useProjects } from './fields.jsx'
import usePaged from './usePaged.jsx'

const FINISHED = months(new Date(), 13).slice(1)
const STEPS = {   // from which states, the button, what it means
  issue: [['draft'], 'Issue', 'An issued invoice is final: later usage and prices no longer change it.'],
  pay: [['issued'], 'Mark as paid', 'Notes that the payment came.'],
  void: [['draft', 'issued', 'paid'], 'Void', 'It counts no more, and this cannot be undone. Its month stays without an invoice until you create a new one.'],
}
// The period ends at the first moment of the next day
const lastDay = (end) => day(new Date(new Date(end).getTime() - 1).toISOString())

function save(name, type, content) {
  const url = URL.createObjectURL(new Blob([content], { type }))
  Object.assign(document.createElement('a'), { href: url, download: name }).click()
  URL.revokeObjectURL(url)
}

async function download(inv, kind) {
  const name = `invoice-${inv.invoice_number}`
  if (kind === 'csv') return save(`${name}.csv`, 'text/csv', await api.getInvoiceCsv(inv.id))
  const doc = await api.downloadInvoicePdf(inv.id)
  if (doc.pdf_base64) return save(`${name}.pdf`, 'application/pdf', Uint8Array.from(atob(doc.pdf_base64), c => c.charCodeAt(0)))
  return save(`${name}.html`, 'text/html', doc.html)
}

function CreateModal({ onDismiss, onDone }) {
  const { options } = useProjects()
  const [project, setProject] = useState('')
  const [month, setMonth] = useState(FINISHED[0].value)
  const submit = async () => {
    const [year, m] = month.split('-').map(Number)
    onDone(await api.createInvoice({ project_id: project, year, month: m }))
  }
  return (
    <ActionModal title="Create invoice" action="Create" submit={submit} onDismiss={onDismiss}>
      <Box>The invoices of finished months are made by themselves. Create one for a month whose invoice you voided.</Box>
      <FormField label="Project"><Pick value={project} options={[{ value: '', label: 'The project in use' }, ...options]} onChange={setProject} filteringType="auto" data-testid="invoice-project" /></FormField>
      <FormField label="Month"><Pick value={month} options={FINISHED} onChange={setMonth} data-testid="invoice-month" /></FormField>
    </ActionModal>
  )
}

export default function InvoicesTab() {
  const toast = useToast()
  const { isAdmin, many, name } = useProjects()
  const { items, loading, load, pagination } = usePaged(api.getInvoices)
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState(null)   // id
  const [detail, setDetail] = useState(null)
  const [modal, setModal] = useState(null)         // 'create' | a step
  const one = items.find(i => i.id === selected)

  const q = filter.trim().toLowerCase()
  const shown = q ? items.filter(i => [i.invoice_number, i.status, i.project_id, name(i.project_id)].some(v => String(v || '').toLowerCase().includes(q))) : items
  const attempt = async (what) => { try { await what() } catch (e) { toast(e.message, 'error') } }
  const step = async () => {
    try { await api.invoiceStep(one.id, modal) } finally { load() }   // a refused step may have completed the draft
    toast(`${one.invoice_number}: done`, 'success'); setModal(null)
  }

  return (
    <>
      <Table
        variant="container" selectionType="single" trackBy="id" items={shown} loading={loading} loadingText="Loading invoices" pagination={pagination}
        selectedItems={one ? [one] : []} onSelectionChange={({ detail: d }) => setSelected(d.selectedItems[0]?.id)}
        ariaLabels={{ selectionGroupLabel: 'Select an invoice', itemSelectionLabel: (_, i) => i.invoice_number }}
        header={
          <Header variant="h2" counter={counterText(shown.length)} description="Made after the end of each month" actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh invoices" />
              <ButtonDropdown disabled={!one} items={[{ id: 'pdf', text: 'Document' }, { id: 'csv', text: 'Lines as CSV' }]} onItemClick={({ detail: d }) => attempt(() => download(one, d.id))} data-testid="invoice-download">Download</ButtonDropdown>
              {isAdmin && Object.entries(STEPS).map(([id, [from, label]]) => <Button key={id} disabled={!one || !from.includes(one.status)} onClick={() => setModal(id)} data-testid={`invoice-${id}`}>{label}</Button>)}
              {isAdmin && <Button variant="primary" onClick={() => setModal('create')} data-testid="invoice-create">Create invoice</Button>}
            </SpaceBetween>
          }>Invoices</Header>
        }
        columnDefinitions={[
          { id: 'no', header: 'Invoice', cell: i => <Button variant="inline-link" onClick={() => attempt(async () => setDetail(await api.getInvoice(i.id)))}>{i.invoice_number}</Button>, isRowHeader: true },
          ...(many ? [{ id: 'proj', header: 'Project', cell: i => name(i.project_id) }] : []),
          { id: 'period', header: 'Period', cell: i => `${day(i.period_start)} to ${lastDay(i.period_end)}` },
          { id: 'amount', header: 'Total with tax', cell: i => money(i.total, i.currency) },
          { id: 'status', header: 'Status', cell: i => <ResourceStatus status={i.status} /> },
        ]}
        filter={<TextFilter filteringText={filter} onChange={({ detail: d }) => setFilter(d.filteringText)} filteringPlaceholder="Filter this page" />}
        empty={filter ? <TableNoMatch onClear={() => setFilter('')} /> : <TableEmpty title="No invoices" description="The first one comes after the end of a month with usage." />}
      />
      {detail && (
        <Modal visible onDismiss={() => setDetail(null)} size="large" header={`Invoice ${detail.invoice_number}`} footer={<Box float="right"><Button onClick={() => setDetail(null)}>Close</Button></Box>}>
          <SpaceBetween size="l">
            <KeyValuePairs columns={3} items={[
              { label: 'Period', value: `${day(detail.period_start)} to ${lastDay(detail.period_end)}` },
              { label: 'Status', value: <ResourceStatus status={detail.status} /> },
              { label: 'Project', value: name(detail.project_id) },
              { label: 'Subtotal', value: money(detail.subtotal, detail.currency) },
              { label: `Tax (${+(detail.tax_rate * 100).toFixed(2)}%)`, value: money(detail.tax_amount, detail.currency) },
              { label: 'Total', value: money(detail.total, detail.currency) },
              ...[['Issued', detail.issued_at], ['Paid', detail.paid_at], ['Void since', detail.voided_at]].filter(([, at]) => at).map(([label, at]) => ({ label, value: fmtDate(at) })),
              ...(detail.notes ? [{ label: 'Notes', value: detail.notes }] : []),
            ]} />
            <Table variant="embedded" wrapLines items={detail.items || []} empty={<TableEmpty title="No lines" />} columnDefinitions={[
              { id: 'd', header: 'Description', cell: i => i.description || i.resource_type, isRowHeader: true },
              { id: 'q', header: 'Quantity', cell: i => `${amount(i.quantity, 2)} ${i.unit || ''}` },
              { id: 'r', header: 'Rate', cell: i => money(i.rate_per_unit, detail.currency) },
              { id: 'a', header: 'Amount', cell: i => money(i.total, detail.currency) },
            ]} />
          </SpaceBetween>
        </Modal>
      )}
      {modal === 'create' && <CreateModal onDismiss={() => setModal(null)} onDone={i => { setModal(null); toast(`${i.invoice_number} created`, 'success'); load() }} />}
      {STEPS[modal] && one && (
        <ActionModal title={`${STEPS[modal][1]}: ${one.invoice_number}`} action={STEPS[modal][1]} submit={step} onDismiss={() => setModal(null)}>
          <Box>{name(one.project_id)}, {day(one.period_start)} to {lastDay(one.period_end)}, {money(one.total, one.currency)}.</Box>
          <Box>{STEPS[modal][2]}</Box>
        </ActionModal>
      )}
    </>
  )
}
