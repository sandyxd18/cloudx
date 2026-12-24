import { useCallback, useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import BarChart from '@cloudscape-design/components/bar-chart'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import { useTheme } from '../../theme.jsx'
import { TableEmpty } from '../common.jsx'
import { amount, costSeries, money, months, versus } from '../../utils/billing.js'
import { Pick, useProjects } from './fields.jsx'

const MONTHS = months()
const dayText = (d) => new Date(`${d}T00:00:00Z`).toLocaleDateString(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' })
const short = (n) => Number(n).toLocaleString(undefined, { notation: 'compact', maximumFractionDigits: 1 })

function Tile({ title, value, children }) {
  return (
    <Container fitHeight header={<Header variant="h3">{title}</Header>}>
      <Box fontSize="heading-xl" fontWeight="bold">{value}</Box>
      <Box color="text-body-secondary">{children}</Box>
    </Container>
  )
}

/** The costs of a month: until now, the forecast, per day, and where they come from. */
export default function CostsTab() {
  const { isDark } = useTheme()
  const { many, name, options } = useProjects()
  const [month, setMonth] = useState(MONTHS[0].value)
  const [project, setProject] = useState('')
  const [costs, setCosts] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const load = useCallback(async (isCurrent = () => true) => {
    setLoading(true)
    const [year, m] = month.split('-').map(Number)
    try {
      const c = await api.getCosts({ year, month: m, project_id: project })
      if (isCurrent()) { setCosts(c); setError('') }
    } catch (e) { if (isCurrent()) { setCosts(null); setError(e.message) } } finally { if (isCurrent()) setLoading(false) }
  }, [month, project])
  useEffect(() => {
    let current = true
    load(() => current)
    return () => { current = false }
  }, [load])

  const running = costs?.forecast !== null
  const before = running ? costs?.previous.same_time : costs?.previous.total
  const change = costs && versus(costs.total, before)
  const cur = costs?.currency
  const table = (props) => <Table variant="container" loading={loading && !costs} loadingText="Loading costs" {...props} />

  return (
    <SpaceBetween size="l">
      <SpaceBetween direction="horizontal" size="xs">
        <Pick value={month} options={MONTHS} onChange={setMonth} ariaLabel="Month" data-testid="cost-month" />
        {many && <Pick value={project} options={[{ value: '', label: 'All projects' }, ...options]} onChange={setProject} filteringType="auto" ariaLabel="Project" data-testid="cost-project" />}
        <Button iconName="refresh" loading={loading} onClick={() => load()} ariaLabel="Refresh costs" />
      </SpaceBetween>
      {!!error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 240px), 1fr))', gap: 16 }}>
        <Tile title={running ? 'Until now' : 'Whole month'} value={costs ? money(costs.total, cur) : '-'}>
          {change ? `${change[0].toUpperCase()}${change.slice(1)}${running ? ' than at this time last month' : ' than the month before'}`.replace('same than', 'same as') : 'Without tax'}
        </Tile>
        {running && <Tile title="Forecast" value={costs ? money(costs.forecast, cur) : '-'}>For the whole month, if everything stays as it is</Tile>}
        <Tile title={running ? 'Last month' : 'Month before'} value={costs ? money(costs.previous.total, cur) : '-'}>The whole month</Tile>
      </div>
      <Container header={<Header variant="h2" description="Days begin at 00:00 UTC. Without tax.">Costs per day</Header>}>
        <BarChart
          series={costSeries(costs?.days || [], isDark).map(s => ({ ...s, valueFormatter: v => money(v, cur) }))}
          xDomain={(costs?.days || []).map(d => d.date)} stackedBars hideFilter height={260} ariaLabel="Costs per day"
          statusType={loading && !costs ? 'loading' : 'finished'} loadingText="Loading costs"
          i18nStrings={{ xTickFormatter: dayText, yTickFormatter: short }} yTitle={cur}
          detailPopoverFooter={x => <Box fontWeight="bold">Total {money(costs.days.find(d => d.date === x)?.total, cur)}</Box>}
          empty={<Box textAlign="center" color="inherit">No costs in this month</Box>}
        />
      </Container>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 420px), 1fr))', gap: 20, alignItems: 'start' }}>
        {table({
          items: costs?.by_type || [], trackBy: i => `${i.resource_type}/${i.unit}`, header: <Header variant="h2">By type</Header>, empty: <TableEmpty title="No usage in this month" />,
          columnDefinitions: [
            { id: 't', header: 'Type', cell: i => i.resource_type, isRowHeader: true },
            { id: 'q', header: 'Quantity', cell: i => `${amount(i.quantity, 1)} ${i.unit}` },
            { id: 'c', header: 'Cost', cell: i => (i.cost === null ? <Box color="text-status-inactive">No price</Box> : money(i.cost, cur)) },
          ],
        })}
        {!project && costs?.by_project.length > 1 && table({
          items: costs.by_project.slice(0, 20), trackBy: 'project_id', header: <Header variant="h2" counter={`(${costs.by_project.length})`}>By project</Header>,
          columnDefinitions: [
            { id: 'p', header: 'Project', cell: i => <Button variant="inline-link" onClick={() => setProject(i.project_id)}>{name(i.project_id)}</Button>, isRowHeader: true },
            { id: 'c', header: 'Cost', cell: i => money(i.cost, cur) },
          ],
        })}
      </div>
      {table({
        items: costs?.resources || [], trackBy: r => `${r.project_id}/${r.resource_id || r.types.join()}`, empty: <TableEmpty title="Nothing cost anything in this month" />,
        header: <Header variant="h2" description="The 20 that cost most; all of them are in the tab Usage.">Most expensive resources</Header>,
        columnDefinitions: [
          { id: 'n', header: 'Resource', cell: r => r.resource_name || r.resource_id || r.types.join(', '), isRowHeader: true },
          { id: 't', header: 'Charged for', cell: r => r.types.join(', ') },
          ...(many ? [{ id: 'p', header: 'Project', cell: r => name(r.project_id) }] : []),
          { id: 'c', header: 'Cost', cell: r => money(r.cost, cur) },
        ],
      })}
    </SpaceBetween>
  )
}
