import { useCallback, useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import Header from '@cloudscape-design/components/header'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { TableEmpty, fmtDate } from '../common.jsx'
import { RANGES, fmtValue } from '../../utils/metrics.js'
import { MetricChart, pointsOf } from '../telemetry/ResourceMetrics.jsx'
import { STATES, actionText, ruleText } from '../../utils/alarms.js'

const DONE = { pending: ['pending', 'Waiting'], success: ['success', 'Done'], failed: ['error', 'Failed'], skipped: ['stopped', 'Not needed'] }

export function AlarmState({ alarm }) {
  if (!alarm.enabled) return <StatusIndicator type="stopped">Off</StatusIndicator>
  const [type, label] = STATES[alarm.state] || ['pending', alarm.state]
  return <StatusIndicator type={type}>{label}</StatusIndicator>
}

const stateName = (s) => STATES[s]?.[1] || s

/** The metric of the last hour with the limit. */
function Graph({ alarm, unit }) {
  const [rows, setRows] = useState(null)
  useEffect(() => {
    let current = true
    api.getTelemetrySeries({ metric_type: alarm.metric_type, resource_id: alarm.resource_id, project_id: alarm.project_id, hours: RANGES[0].value })
      .then(r => current && setRows(r)).catch(() => current && setRows([]))
    return () => { current = false }
  }, [alarm.metric_type, alarm.resource_id, alarm.project_id, alarm.value])
  return <MetricChart title={alarm.metric_type} unit={unit} loading={!rows} height={160} series={[
    { title: alarm.target === 'each' ? 'Highest' : 'Average', data: pointsOf(rows || [], alarm.target === 'each' ? 'max' : 'avg') },
    ...(['avg', 'min', 'max'].includes(alarm.statistic) ? [{ type: 'threshold', title: 'Threshold', y: alarm.threshold, data: [], color: '#d13212' }] : [])]} />
}

export default function AlarmDetail({ alarm, types, name }) {
  const toast = useToast()
  const [history, setHistory] = useState([])
  const [deliveries, setDeliveries] = useState([])
  const load = useCallback(() => {
    Promise.all([api.getAlarmHistory(alarm.id), api.getAlarmDeliveries(alarm.id)]).then(([h, d]) => { setHistory(h); setDeliveries(d) }).catch(e => toast(e.message, 'error'))
  }, [alarm.id, toast])
  useEffect(() => { load() }, [load, alarm.state, alarm.evaluated_at])
  const unit = types[alarm.metric_type]?.unit
  const actionOf = (d) => { const a = alarm.actions.find(x => x.id === d.action_id); return a ? actionText(a, name) : d.type }

  return (
    <Tabs tabs={[
      { id: 'rule', label: 'Alarm', content: (
        <Container header={<Header variant="h2">{alarm.name}</Header>}>
          <SpaceBetween size="l">
            <KeyValuePairs columns={2} items={[
              { label: 'State', value: <AlarmState alarm={alarm} /> },
              { label: 'Since', value: alarm.state_updated_at ? fmtDate(alarm.state_updated_at) : '-' },
              { label: 'Fires when', value: ruleText(alarm, types, name) },
              { label: 'Last evaluation', value: alarm.state_reason || 'Not yet' },
              ...(alarm.target === 'each' ? [{ label: 'In alarm now', value: alarm.resources.length ? alarm.resources.map(name).join(', ') : 'None' }]
                : alarm.combine ? [] : [{ label: 'Value', value: alarm.value === null ? '-' : fmtValue(alarm.value, alarm.statistic === 'count' ? '' : unit) }]),
              { label: 'Actions', value: alarm.actions.length ? <SpaceBetween size="xxs">{alarm.actions.map(a => <div key={a.id}>{stateName(a.on)}: {actionText(a, name)}</div>)}</SpaceBetween> : 'None' },
            ]} />
            {!alarm.combine && alarm.target !== 'group' && <Graph alarm={alarm} unit={unit} />}
          </SpaceBetween>
        </Container>
      ) },
      { id: 'history', label: 'History', content: (
        <Table wrapLines trackBy="id" items={history} empty={<TableEmpty title="No changes" description="Changes of the state are kept for 30 days." />}
          header={<Header variant="h2" actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh history" />}>Changes of the state</Header>}
          columnDefinitions={[
            { id: 'at', header: 'Time', cell: h => fmtDate(h.at), isRowHeader: true },
            { id: 'old', header: 'From', cell: h => stateName(h.old_state) },
            { id: 'new', header: 'To', minWidth: 160, cell: h => <StatusIndicator type={STATES[h.new_state]?.[0] || 'info'}>{stateName(h.new_state)}</StatusIndicator> },
            { id: 'reason', header: 'Reason', cell: h => h.reason },
          ]} />
      ) },
      { id: 'deliveries', label: 'What the actions did', content: (
        <Table wrapLines trackBy="id" items={deliveries} empty={<TableEmpty title="Nothing yet" description="Results are kept for 7 days." />}
          header={<Header variant="h2" actions={<Button iconName="refresh" onClick={load} ariaLabel="Refresh results" />}>What the actions did</Header>}
          columnDefinitions={[
            { id: 'at', header: 'Time', cell: d => fmtDate(d.created_at), isRowHeader: true },
            { id: 'state', header: 'State of the alarm', cell: d => stateName(d.state) },
            { id: 'action', header: 'Action', cell: actionOf },
            { id: 'result', header: 'Result', minWidth: 170, cell: d => <StatusIndicator type={DONE[d.status][0]}>{DONE[d.status][1]}</StatusIndicator> },
            { id: 'attempts', header: 'Attempts', cell: d => d.attempts },
            { id: 'answer', header: 'Answer', cell: d => d.error || (d.response_code ? `HTTP ${d.response_code}` : '-') },
            { id: 'next', header: 'Next attempt', cell: d => (d.status === 'pending' && d.next_retry_at ? fmtDate(d.next_retry_at) : <Box color="text-status-inactive">-</Box>) },
          ]} />
      ) },
    ]} />
  )
}
