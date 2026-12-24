import { useState } from 'react'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'
import { BoolStatus, TableEmpty, timeAgo } from '../common.jsx'
import { hostStatus } from '../../utils/ha.js'

const NONE = { value: '', label: 'No segment' }

function SegmentOfHost({ host, segments, onDismiss, onDone }) {
  const options = [NONE, ...segments.map(s => ({ value: s.id, label: s.name }))]
  const [pick, setPick] = useState(options.find(o => o.label === host.segment) || NONE)
  return (
    <ActionModal title={`Segment of ${host.host}`} action="Save" onDismiss={onDismiss}
      submit={async () => { await api.updateHaHost(host.host, { segment: pick.value || null }); await onDone() }}>
      <FormField label="Segment" description="When the host goes down, its servers stay in its segment.">
        <Select selectedOption={pick} onChange={({ detail }) => setPick(detail.selectedOption)} options={options} />
      </FormField>
    </ActionModal>
  )
}

function ReportDown({ host, onDismiss, onDone }) {
  const [source, setSource] = useState('admin')
  return (
    <ActionModal title={`Report ${host.host} as down`} action="Report as down" disabled={!source.trim()} onDismiss={onDismiss}
      submit={async () => { await api.notifyHa({ host: host.host, source: source.trim() }); await onDone() }}>
      Its protected servers are cut off from their disks and started on other hosts at once. Do this only when the host is really down.
      <FormField label="Who says so"><Input value={source} onChange={({ detail }) => setSource(detail.value)} /></FormField>
    </ActionModal>
  )
}

export default function Hosts({ items, segments, isAdmin, act, reload }) {
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null)   // 'segment' | 'down'
  const h = items.find(x => x.host === selected[0]?.host)
  const change = (body) => act(() => api.updateHaHost(h.host, body))
  const run = {
    segment: () => setModal('segment'),
    down: () => setModal('down'),
    reserved: () => change({ reserved: !h.reserved }),
    maintenance: () => change({ maintenance: !h.maintenance }),
  }
  const done = async () => { setModal(null); await reload() }
  const busy = h?.state === 'recovering'
  return (
    <>
      <Table trackBy="host" selectionType={isAdmin ? 'single' : undefined} selectedItems={h ? [h] : []} onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        ariaLabels={{ selectionGroupLabel: 'Hosts', itemSelectionLabel: (_, x) => x.host }}
        header={<Header variant="h2" counter={`(${items.length})`} actions={isAdmin && (
          <SpaceBetween direction="horizontal" size="xs">
            <Button disabled={!h || ['up', 'recovering'].includes(h.state)} onClick={() => act(() => api.resetHaHost(h.host))}>Return to service</Button>
            <ButtonDropdown disabled={!h || busy} onItemClick={({ detail }) => run[detail.id]()} items={[
              { id: 'segment', text: 'Change segment' },
              { id: 'reserved', text: h?.reserved ? 'No longer reserve' : 'Reserve for recoveries', disabled: !h?.reserved && !h?.segment, disabledReason: 'Only a host in a segment can be reserved' },
              { id: 'maintenance', text: h?.maintenance ? 'End maintenance' : 'Start maintenance' },
              { id: 'down', text: 'Report as down', disabled: ['fenced', 'down'].includes(h?.state), disabledReason: 'It is down already' },
            ]}>Actions</ButtonDropdown>
          </SpaceBetween>
        )}>Hosts</Header>}
        columnDefinitions={[
          { id: 'host', header: 'Host', isRowHeader: true, cell: x => x.host },
          { id: 'state', header: 'Status', cell: x => { const s = hostStatus(x); return <StatusIndicator type={s.type}>{s.text}</StatusIndicator> } },
          { id: 'segment', header: 'Segment', cell: x => (x.segment ? `${x.segment}${x.reserved ? ' (reserved)' : ''}` : '-') },
          ...(isAdmin ? [{ id: 'watchdog', header: 'Watchdog', cell: x => <BoolStatus value={x.watchdog} trueText="Running" falseText="Not seen" /> }] : []),
          { id: 'seen', header: 'Last heartbeat', cell: x => timeAgo(x.last_seen) },
        ]}
        items={items} empty={<TableEmpty title="No hosts" description="Compute workers report in every 10 seconds." />} />
      {modal === 'segment' && <SegmentOfHost host={h} segments={segments} onDismiss={() => setModal(null)} onDone={done} />}
      {modal === 'down' && <ReportDown host={h} onDismiss={() => setModal(null)} onDone={done} />}
    </>
  )
}
