import { useCallback, useEffect, useMemo, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import Pagination from '@cloudscape-design/components/pagination'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { TableEmpty, counterText, fmtDate } from '../components/common.jsx'
import ResourceMetrics, { MetricChart, pointsOf } from '../components/telemetry/ResourceMetrics.jsx'
import useResources, { optionsOf } from '../components/telemetry/useResources.js'
import { RANGES, fmtValue } from '../utils/metrics.js'

const KINDS = [{ value: 'server', label: 'Servers' }, { value: 'volume', label: 'Volumes' }, { value: 'load_balancer', label: 'Load balancers' },
  { value: 'database', label: 'Databases' }]
const ALL = { value: '', label: 'All of them' }
const PAGE_SIZE = 25

export default function TelemetryPage() {
  const toast = useToast()
  const found = useResources()
  const [types, setTypes] = useState([])
  const [kind, setKind] = useState(KINDS[0])
  const [resource, setResource] = useState(ALL)
  const [range, setRange] = useState(RANGES[0])
  const [metric, setMetric] = useState('')
  const [stats, setStats] = useState([])
  const [series, setSeries] = useState([])
  const [loading, setLoading] = useState(true)
  const [page, setPage] = useState(1)

  useEffect(() => { api.getMetricTypes().then(setTypes).catch(e => toast(e.message, 'error')) }, [toast])
  const metrics = useMemo(() => types.filter(t => t.resource_type === kind.value).map(t => ({ value: t.name, label: t.name, description: t.description })), [types, kind])
  const chosen = metrics.find(m => m.value === metric) || metrics[0]
  const unit = types.find(t => t.name === chosen?.value)?.unit
  const names = useMemo(() => Object.fromEntries(found[kind.value].map(r => [r.id, r.name])), [found, kind])

  const load = useCallback(async (isCurrent = () => true) => {
    if (!chosen || resource.value) return
    setLoading(true)
    const asked = { metric_type: chosen.value, resource_type: kind.value, hours: range.value }
    try {
      const [st, se] = await Promise.all([api.getTelemetryStats(asked), api.getTelemetrySeries(asked)])
      if (isCurrent()) { setStats(st.sort((a, b) => b.avg - a.avg)); setSeries(se); setPage(1) }
    } catch (e) { if (isCurrent()) toast(e.message, 'error') } finally { if (isCurrent()) setLoading(false) }
  }, [chosen?.value, kind, range, resource, toast]) // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { let current = true; load(() => current); return () => { current = false } }, [load])

  return (
    <ContentLayout header={<Header variant="h1" description="What servers, volumes and load balancers of the project do. There is a new sample every 30 seconds.">Telemetry & Metrics</Header>}>
      <SpaceBetween size="l">
        <SpaceBetween direction="horizontal" size="xs">
          <Select selectedOption={kind} options={KINDS} onChange={({ detail }) => { setKind(detail.selectedOption); setResource(ALL); setMetric('') }} ariaLabel="Kind of resource" data-testid="metrics-kind" />
          <div style={{ minWidth: 260 }}>
            <Select selectedOption={resource} options={[ALL, ...optionsOf(found[kind.value])]} onChange={({ detail }) => setResource(detail.selectedOption)} filteringType="auto" ariaLabel="Resource"
              data-testid="metrics-resource" />
          </div>
          <Select selectedOption={range} options={RANGES} onChange={({ detail }) => setRange(RANGES.find(r => r.value === detail.selectedOption.value))} ariaLabel="Time range" data-testid="metrics-range" />
          {!resource.value && <Button iconName="refresh" loading={loading} onClick={() => load()} ariaLabel="Refresh metrics" />}
        </SpaceBetween>

        {resource.value ? <ResourceMetrics key={resource.value} type={kind.value} id={resource.value} range={range} /> : (
          <>
            <Container header={
              <Header variant="h2" description={chosen?.description} actions={
                <div style={{ minWidth: 220 }}>
                  <Select selectedOption={chosen || null} options={metrics} onChange={({ detail }) => setMetric(detail.selectedOption.value)} ariaLabel="Metric" data-testid="metrics-metric" />
                </div>
              }>{chosen?.label || 'Metric'}</Header>
            }>
              <MetricChart title={chosen?.label} unit={unit} loading={loading} height={260}
                series={[{ title: 'Average', data: pointsOf(series) }, { title: 'Highest', data: pointsOf(series, 'max') }]} />
            </Container>
            <Table
              trackBy="resource_id"
              header={<Header variant="h2" counter={counterText(stats.length)} description="The highest average first">By {kind.label.toLowerCase().replace(/s$/, '')}</Header>}
              columnDefinitions={[
                { id: 'name', header: 'Name', isRowHeader: true, cell: s => <Button variant="inline-link" onClick={() => setResource({ value: s.resource_id, label: names[s.resource_id] || s.resource_id })}>{names[s.resource_id] || s.resource_id}</Button> },
                { id: 'last', header: 'Last', cell: s => fmtValue(s.last ?? undefined, unit) },
                { id: 'avg', header: 'Average', cell: s => fmtValue(s.avg, unit) },
                { id: 'min', header: 'Minimum', cell: s => fmtValue(s.min, unit) },
                { id: 'max', header: 'Maximum', cell: s => fmtValue(s.max, unit) },
                { id: 'at', header: 'Last sample', cell: s => (s.last_ts ? fmtDate(s.last_ts) : <Box color="text-status-inactive">-</Box>) },
              ]}
              items={stats.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE)}
              loading={loading && !stats.length} loadingText="Loading metrics"
              pagination={stats.length > PAGE_SIZE && <Pagination currentPageIndex={page} pagesCount={Math.ceil(stats.length / PAGE_SIZE)} onChange={({ detail }) => setPage(detail.currentPageIndex)} />}
              empty={<TableEmpty title="No data" description="Nothing of this kind was measured in this time." />}
            />
          </>
        )}
      </SpaceBetween>
    </ContentLayout>
  )
}
