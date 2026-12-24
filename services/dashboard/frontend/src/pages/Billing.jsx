import { useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { TableEmpty, counterText } from '../components/common.jsx'
import BudgetsTab from '../components/billing/BudgetsTab.jsx'
import CostsTab from '../components/billing/CostsTab.jsx'
import InvoicesTab from '../components/billing/InvoicesTab.jsx'
import PricesTab from '../components/billing/PricesTab.jsx'
import usePaged from '../components/billing/usePaged.jsx'
import { useProjects } from '../components/billing/fields.jsx'
import { amount, day, money } from '../utils/billing.js'

function UsageTab({ currency }) {
  const { many, name } = useProjects()
  const { items, loading, load, pagination } = usePaged(api.getUsage)
  return (
    <Table
      variant="container" items={items} loading={loading} loadingText="Loading usage" pagination={pagination}
      header={<Header variant="h2" counter={counterText(items.length)} description="What each resource used this month" actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh usage" />}>Usage</Header>}
      columnDefinitions={[
        { id: 'id', header: 'Resource', cell: i => i.resource_name || i.resource_id || '-', isRowHeader: true },
        { id: 't', header: 'Type', cell: i => i.resource_type },
        ...(many ? [{ id: 'proj', header: 'Project', cell: i => name(i.project_id) }] : []),
        { id: 'q', header: 'Quantity', cell: i => `${amount(i.quantity, 2)} ${i.unit || ''}` },
        { id: 'c', header: 'Cost', cell: i => (i.rate_per_unit === null ? <Box color="text-status-inactive">No price</Box> : money(i.total_cost, currency)) },
        { id: 'p', header: 'Period', cell: i => `${day(i.period_start)} to ${day(i.period_end)}` },
      ]}
      empty={<TableEmpty title="No usage" description="Usage appears a few minutes after a resource is created." />}
    />
  )
}

export default function BillingPage() {
  const toast = useToast()
  const [settings, setSettings] = useState(null)
  useEffect(() => { api.getBillingSettings().then(setSettings).catch(e => toast(e.message, 'error')) }, [toast])
  return (
    <ContentLayout header={<Header variant="h1" description="What the resources cost, budgets, invoices and prices">Usage & Billing</Header>}>
      <Tabs tabs={[
        { id: 'costs', label: 'Costs', content: <CostsTab /> },
        { id: 'budgets', label: 'Budgets', content: <BudgetsTab currency={settings?.currency} /> },
        { id: 'usage', label: 'Usage', content: <UsageTab currency={settings?.currency} /> },
        { id: 'invoices', label: 'Invoices', content: <InvoicesTab /> },
        { id: 'prices', label: 'Prices', content: <PricesTab settings={settings} onSettings={setSettings} /> },
      ]} />
    </ContentLayout>
  )
}
