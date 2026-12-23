import { useCallback, useEffect, useMemo, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import Header from '@cloudscape-design/components/header'
import LineChart from '@cloudscape-design/components/line-chart'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import { CHARTS, RANGES, byName, fmtValue } from '../../utils/metrics.js'

const REFRESH = 30000   // how often there is a new sample

export function MetricChart({ title, series, unit, loading, height = 200 }) {
  const values = series.flatMap(s => s.data.map(p => p.y))
  return (
    <LineChart
      series={series.map(s => ({ type: 'line', valueFormatter: v => fmtValue(v, unit), ...s }))}
      xScaleType="time" height={height} hideFilter hideLegend={series.length < 2} ariaLabel={title}
      yDomain={[0, Math.max(...values, 0) * 1.1 || 1]}
      statusType={loading && !values.length ? 'loading' : 'finished'} loadingText="Loading chart"
      empty={<Box textAlign="center" color="inherit">No data in this time</Box>}
      i18nStrings={{ yTickFormatter: v => fmtValue(v, unit),
        xTickFormatter: d => d.toLocaleString(undefined, { hour: '2-digit', minute: '2-digit', month: 'short', day: 'numeric' }) }}
    />
  )
}

export const pointsOf = (rows, key = 'avg') => rows.map(p => ({ x: new Date(p.timestamp), y: p[key] }))

/** All metrics of one server, volume or load balancer over time. */
export default function ResourceMetrics({ type, id, range: outer }) {
  const [own, setRange] = useState(RANGES[0])
  const range = outer || own
  const [types, setTypes] = useState({})
  const [series, setSeries] = useState({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const names = useMemo(() => CHARTS[type].flatMap(c => Object.keys(c.metrics)), [type])

  useEffect(() => { api.getMetricTypes().then(t => setTypes(byName(t))).catch(() => {}) }, [])
  const load = useCallback(async (isCurrent = () => true) => {
    setLoading(true)
    try {
      const all = await Promise.all(names.map(n => api.getTelemetrySeries({ metric_type: n, resource_id: id, hours: range.value })))
      if (isCurrent()) { setSeries(Object.fromEntries(names.map((n, i) => [n, all[i]]))); setError('') }
    } catch (e) { if (isCurrent()) setError(e.message) } finally { if (isCurrent()) setLoading(false) }
  }, [names, id, range])
  useEffect(() => {
    let current = true
    setSeries({})
    load(() => current)
    const timer = setInterval(() => load(() => current), REFRESH)
    return () => { current = false; clearInterval(timer) }
  }, [load])

  const shown = CHARTS[type].filter(c => Object.keys(c.metrics).some(n => series[n]?.length))
  return (
    <SpaceBetween size="l">
      {!outer && (
        <SpaceBetween direction="horizontal" size="xs">
          <Select selectedOption={range} onChange={({ detail }) => setRange(RANGES.find(r => r.value === detail.selectedOption.value))} options={RANGES} ariaLabel="Time range" />
          <Button iconName="refresh" loading={loading} onClick={() => load()} ariaLabel="Refresh metrics" />
        </SpaceBetween>
      )}
      {!!error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
      {!shown.length && !error && (
        <Box textAlign="center" color="text-status-inactive" padding="l">
          {loading ? 'Loading metrics' : type === 'volume' ? 'No data in this time. A volume is measured while a running server uses it.' : 'No data in this time.'}
        </Box>
      )}
      <div style={{ display: 'grid', gap: 20, gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 420px), 1fr))' }}>
        {shown.map(c => (
          <Container key={c.title} fitHeight header={<Header variant="h3">{c.title}</Header>}>
            <MetricChart title={c.title} unit={types[Object.keys(c.metrics)[0]]?.unit}
              series={Object.entries(c.metrics).map(([n, title]) => ({ title, data: pointsOf(series[n] || []) }))} />
          </Container>
        ))}
      </div>
    </SpaceBetween>
  )
}
