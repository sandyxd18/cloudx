import { useCallback, useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import ActionModal from '../ActionModal.jsx'
import { TableEmpty, counterText, fmtDate } from '../common.jsx'
import { priceScope, priceSteps } from '../../utils/billing.js'
import PriceModal from './PriceModal.jsx'
import { Text, useProjects } from './fields.jsx'

const Steps = ({ price }) => priceSteps(price).map(s => <div key={s}>{s}</div>)

function History({ price, onChange }) {
  const toast = useToast()
  const { isAdmin } = useProjects()
  const [rates, setRates] = useState([])
  const load = useCallback(() => api.getRates(price.id).then(setRates).catch(e => toast(e.message, 'error')), [price, toast])
  useEffect(() => { load() }, [load])
  const planned = (r) => new Date(r.valid_from) > new Date()
  const current = rates.find(r => !planned(r))
  const takeBack = async (r) => { try { await api.deleteRate(price.id, r.id); onChange() } catch (e) { toast(e.message, 'error') } }
  return (
    <Table wrapLines trackBy="id" items={rates} header={<Header variant="h2" description="Usage keeps the price of its time.">History of {price.resource_type}, {priceScope(price)}</Header>}
      columnDefinitions={[
        { id: 'from', header: 'From', cell: r => (r.valid_from.startsWith('1970') ? 'The beginning' : fmtDate(r.valid_from)), isRowHeader: true },
        { id: 'rate', header: 'Rate', cell: r => <Steps price={{ ...price, ...r }} /> },
        { id: 'charged', header: 'Charged', cell: r => (r.is_active ? 'Yes' : 'No, only measured') },
        { id: 'state', header: 'State', cell: r => (planned(r) ? <StatusIndicator type="pending">Planned</StatusIndicator> : r === current ? <StatusIndicator type="success">Now</StatusIndicator> : <StatusIndicator type="stopped">Over</StatusIndicator>) },
        ...(isAdmin ? [{ id: 'do', header: 'Actions', cell: r => (planned(r) ? <Button variant="inline-link" onClick={() => takeBack(r)}>Take back</Button> : '-') }] : []),
      ]} />
  )
}

function SettingsModal({ settings, onDismiss, onDone }) {
  const [currency, setCurrency] = useState(settings.currency)
  const [tax, setTax] = useState(String(+(settings.tax_rate * 100).toFixed(2)))
  const submit = async () => {
    if (!/^[A-Z]{3}$/.test(currency)) throw new Error('The currency has three capital letters, like IDR')
    if (tax.trim() === '' || !(Number(tax) >= 0 && Number(tax) <= 100)) throw new Error('The tax is from 0 to 100 percent')
    onDone(await api.updateBillingSettings({ currency, tax_rate: (Number(tax) / 100).toFixed(4) }))
  }
  return (
    <ActionModal title="Currency and tax" action="Save" submit={submit} onDismiss={onDismiss}>
      <FormField label="Currency" description="Converts nothing: prices and budgets keep their numbers."><Text value={currency} onChange={setCurrency} controlId="settings-currency" /></FormField>
      <FormField label="Tax (percent)" description="For the invoices that are made from now on."><Text type="number" step="any" value={tax} onChange={setTax} controlId="settings-tax" /></FormField>
    </ActionModal>
  )
}

export default function PricesTab({ settings, onSettings }) {
  const toast = useToast()
  const { isAdmin } = useProjects()
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState(null)   // id
  const [modal, setModal] = useState(null)         // 'create' | 'edit' | 'settings'
  const one = items.find(p => p.id === selected)

  const load = useCallback(() => {
    setLoading(true)
    api.getRatingSheets({ limit: 1000, active_only: !isAdmin }).then(setItems).catch(e => toast(e.message, 'error')).finally(() => setLoading(false))
  }, [toast, isAdmin])
  useEffect(() => { load() }, [load])
  const saved = (p) => { setModal(null); setSelected(p.id); toast('Price saved', 'success'); load() }

  return (
    <SpaceBetween size="l">
      <Table
        variant="container" selectionType="single" trackBy="id" wrapLines items={items} loading={loading && !items.length} loadingText="Loading prices"
        selectedItems={one ? [one] : []} onSelectionChange={({ detail }) => setSelected(detail.selectedItems[0]?.id)}
        ariaLabels={{ selectionGroupLabel: 'Select a price', itemSelectionLabel: (_, p) => `${p.resource_type}, ${priceScope(p)}` }}
        header={
          <Header variant="h2" counter={counterText(items.length)} description={settings && `In ${settings.currency}, without the tax of ${+(settings.tax_rate * 100).toFixed(2)}%. Select a price to see its history.`} actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh prices" />
              {isAdmin && <Button disabled={!settings} onClick={() => setModal('settings')} data-testid="price-settings">Currency and tax</Button>}
              {isAdmin && <Button disabled={!one} onClick={() => setModal('edit')} data-testid="price-edit">Change price</Button>}
              {isAdmin && <Button variant="primary" disabled={!settings} onClick={() => setModal('create')} data-testid="price-create">Add price</Button>}
            </SpaceBetween>
          }>Prices</Header>
        }
        columnDefinitions={[
          { id: 'type', header: 'Type', cell: p => <Box fontWeight="bold">{p.resource_type}</Box>, isRowHeader: true },
          { id: 'scope', header: 'For', cell: p => priceScope(p) },
          { id: 'rate', header: 'Rate', minWidth: 200, cell: p => <Steps price={p} /> },
          ...(isAdmin ? [{ id: 'active', header: 'Charged', cell: p => (p.is_active ? 'Yes' : 'No, only measured') }] : []),
          { id: 'next', header: 'Planned', cell: p => (p.upcoming?.length ? `From ${fmtDate(p.upcoming[0].valid_from)}` : '-') },
          { id: 'description', header: 'Description', cell: p => p.description || '-' },
        ]}
        empty={<TableEmpty title="No prices" description="Usage costs nothing until a type has a price." />}
      />
      {one && <History key={`${one.id} ${one.upcoming?.length}`} price={one} onChange={load} />}
      {(modal === 'create' || modal === 'edit') && <PriceModal price={modal === 'edit' ? one : null} currency={settings?.currency} onDismiss={() => setModal(null)} onDone={saved} />}
      {modal === 'settings' && <SettingsModal settings={settings} onDismiss={() => setModal(null)} onDone={s => { setModal(null); onSettings(s); toast('Saved', 'success'); load() }} />}
    </SpaceBetween>
  )
}
