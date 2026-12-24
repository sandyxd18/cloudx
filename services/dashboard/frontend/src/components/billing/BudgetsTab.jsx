import { useCallback, useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Header from '@cloudscape-design/components/header'
import ProgressBar from '@cloudscape-design/components/progress-bar'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty, counterText, fmtDate } from '../common.jsx'
import DeleteModal from '../DeleteModal.jsx'
import SecretModal from '../SecretModal.jsx'
import { amount, money, newSecrets, notificationText, topThreshold } from '../../utils/billing.js'
import BudgetModal from './BudgetModal.jsx'
import { useProjects } from './fields.jsx'

const DONE = { pending: ['pending', 'Waiting'], success: ['success', 'Sent'], failed: ['error', 'Failed'] }

function Warned({ budget }) {
  const top = topThreshold(budget)
  if (!top) return <StatusIndicator type="success">Below {budget.thresholds[0]}%</StatusIndicator>
  return <StatusIndicator type={top >= 100 ? 'error' : 'warning'}>{top}% reached</StatusIndicator>
}

function Deliveries({ budget }) {
  const toast = useToast()
  const [items, setItems] = useState([])
  const [loading, setLoading] = useState(true)
  const load = useCallback(() => api.getBudgetDeliveries(budget.id).then(setItems).catch(e => toast(e.message, 'error')).finally(() => setLoading(false)), [budget.id, toast])
  useEffect(() => { load() }, [load])
  const target = (d) => { const n = budget.notifications.find(x => x.id === d.notification_id); return n ? notificationText(n) : d.type }
  return (
    <Table wrapLines trackBy="id" items={items} loading={loading} loadingText="Loading warnings"
      header={<Header variant="h2" description="Of the last 30 days" actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh warnings" />}>Warnings of {budget.name}</Header>}
      empty={<TableEmpty title="Nothing was sent" description={budget.notifications.length ? 'No threshold was reached yet.' : 'The budget has no notifications.'} />}
      columnDefinitions={[
        { id: 'at', header: 'Time', cell: d => fmtDate(d.created_at), isRowHeader: true },
        { id: 'threshold', header: 'Threshold', cell: d => `${d.threshold}% of ${d.month}` },
        { id: 'to', header: 'Notification', cell: target },
        { id: 'result', header: 'Result', minWidth: 130, cell: d => <StatusIndicator type={DONE[d.status][0]}>{DONE[d.status][1]}</StatusIndicator> },
        { id: 'attempts', header: 'Attempts', cell: d => d.attempts },
        { id: 'answer', header: 'Answer', cell: d => d.error || (d.response_code ? `HTTP ${d.response_code}` : '-') },
        { id: 'next', header: 'Next attempt', cell: d => (d.status === 'pending' && d.next_retry_at ? fmtDate(d.next_retry_at) : '-') },
      ]} />
  )
}

export default function BudgetsTab({ currency }) {
  const toast = useToast()
  const { many, name } = useProjects()
  const [items, setItems] = useState([])
  const [topics, setTopics] = useState([])
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState(null)   // id
  const [modal, setModal] = useState(null)         // 'create' | 'edit' | 'delete'
  const [secrets, setSecrets] = useState([])
  const [busy, setBusy] = useState(false)
  const one = items.find(b => b.id === selected)

  const load = useCallback(() => { setLoading(true); return api.getBudgets().then(setItems).catch(e => toast(e.message, 'error')).finally(() => setLoading(false)) }, [toast])
  useEffect(() => {
    load()
    api.getTopics().then(r => setTopics(r?.items || [])).catch(() => {})
  }, [load])

  const saved = (b) => { setModal(null); setSecrets(newSecrets(b)); setSelected(b.id); load() }
  const remove = async () => {
    setBusy(true)
    try { await api.deleteBudget(one.id); toast('Budget deleted', 'success'); setSelected(null) } catch (e) { toast(e.message, 'error') } finally { setBusy(false); setModal(null); load() }
  }

  return (
    <SpaceBetween size="l">
      <Table
        variant="container" selectionType="single" trackBy="id" items={items} loading={loading && !items.length} loadingText="Loading budgets"
        selectedItems={one ? [one] : []} onSelectionChange={({ detail }) => setSelected(detail.selectedItems[0]?.id)}
        ariaLabels={{ selectionGroupLabel: 'Select a budget', itemSelectionLabel: (_, b) => b.name }}
        header={
          <Header variant="h2" counter={counterText(items.length)} description="A warning when the costs of a month reach a part of an amount. Nothing is stopped." actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh budgets" />
              <Button disabled={!one} onClick={() => setModal('edit')} data-testid="budget-edit">Edit</Button>
              <Button disabled={!one} onClick={() => setModal('delete')} data-testid="budget-delete">Delete</Button>
              <Button variant="primary" onClick={() => setModal('create')} data-testid="budget-create">Create budget</Button>
            </SpaceBetween>
          }>Budgets</Header>
        }
        columnDefinitions={[
          { id: 'name', header: 'Name', cell: b => <Box fontWeight="bold">{b.name}</Box>, isRowHeader: true },
          ...(many ? [{ id: 'of', header: 'For', cell: b => (b.domain_id ? `Domain ${b.domain_id}` : name(b.project_id)) }] : []),
          { id: 'used', header: 'Used', minWidth: 200, cell: b => <ProgressBar value={Math.min(b.percent, 100)} ariaLabel={`Used of ${b.name}`} additionalInfo={`${b.basis === 'forecast' ? 'Forecast: ' : ''}${amount(b.percent, 1)}% of ${money(b.amount, b.currency)}`} /> },
          { id: 'cost', header: 'Until now', cell: b => money(b.cost, b.currency) },
          { id: 'forecast', header: 'Forecast', cell: b => money(b.forecast, b.currency) },
          { id: 'state', header: 'This month', minWidth: 150, cell: b => <Warned budget={b} /> },
          { id: 'to', header: 'Notifications', cell: b => b.notifications.length || 'None' },
        ]}
        empty={<TableEmpty title="No budgets" description="Create a budget to hear about costs before the invoice comes." />}
      />
      {one && <Deliveries key={one.id} budget={one} />}
      {(modal === 'create' || modal === 'edit') && <BudgetModal budget={modal === 'edit' ? one : null} currency={currency} topics={topics} onDismiss={() => setModal(null)} onDone={saved} />}
      {modal === 'delete' && one && <DeleteModal title="Delete budget" itemName={one.name} requireText={false} loading={busy} onDismiss={() => setModal(null)} onConfirm={remove} />}
      {secrets.length > 0 && (
        <SecretModal key={secrets[0].secret} secret={secrets[0].secret} onDismiss={() => setSecrets(s => s.slice(1))}>
          Every request to {secrets[0].url} is signed with it. The endpoint checks the header X-CloudX-Signature to know that the request comes from this budget.
        </SecretModal>
      )}
    </SpaceBetween>
  )
}
