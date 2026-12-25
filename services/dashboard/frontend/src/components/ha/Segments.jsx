import { useState } from 'react'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'
import { TableEmpty } from '../common.jsx'
import { METHODS, methodLabel, percentOk, segmentBody, segmentForm } from '../../utils/ha.js'

function SegmentModal({ segment, onDismiss, onDone }) {
  const [f, setF] = useState(segmentForm(segment))
  const set = (k) => ({ detail }) => setF({ ...f, [k]: detail.value })
  return (
    <ActionModal title={segment ? `Edit ${segment.name}` : 'Create segment'} action={segment ? 'Save' : 'Create segment'} disabled={!f.name.trim() || !percentOk(f.max_down_percent)}
      submit={async () => { await (segment ? api.updateHaSegment(segment.id, segmentBody(f)) : api.createHaSegment(segmentBody(f))); await onDone() }} onDismiss={onDismiss}>
      <FormField label="Name"><Input value={f.name} onChange={set('name')} autoFocus /></FormField>
      <FormField label="Description"><Input value={f.description} onChange={set('description')} /></FormField>
      <FormField label="Servers of a host that is down go to">
        <Select selectedOption={METHODS.find(m => m.value === f.recovery_method)} options={METHODS} onChange={({ detail }) => setF({ ...f, recovery_method: detail.selectedOption.value })} />
      </FormField>
      <FormField label="Damage limit (%)" constraintText="1 to 100" description="When more of the segment than this is silent at once, nothing is moved: it is more likely the network.">
        <Input type="number" value={f.max_down_percent} onChange={set('max_down_percent')} />
      </FormField>
      <Checkbox checked={f.protect_all} onChange={({ detail }) => setF({ ...f, protect_all: detail.checked })} description="Not only those that their owners protect">Protect every server on its hosts</Checkbox>
    </ActionModal>
  )
}

/** Sets of hosts that stand in for each other, for the admin. */
export default function Segments({ items, act, reload }) {
  const [selected, setSelected] = useState([])
  const [modal, setModal] = useState(null)   // 'create' | 'edit'
  const s = items.find(x => x.id === selected[0]?.id)
  return (
    <>
      <Table trackBy="id" selectionType="single" selectedItems={s ? [s] : []} onSelectionChange={({ detail }) => setSelected(detail.selectedItems)}
        ariaLabels={{ selectionGroupLabel: 'Segments', itemSelectionLabel: (_, x) => x.name }}
        header={<Header variant="h2" counter={`(${items.length})`} description="Hosts that stand in for each other. Put a host in one with its actions." actions={
          <SpaceBetween direction="horizontal" size="xs">
            <Button disabled={!s} onClick={() => setModal('edit')}>Edit</Button>
            <Button disabled={!s || s.hosts.length > 0} disabledReason={s ? 'Take its hosts out first' : undefined} onClick={() => act(() => api.deleteHaSegment(s.id))}>Delete</Button>
            <Button variant="primary" onClick={() => setModal('create')}>Create segment</Button>
          </SpaceBetween>}>Segments</Header>}
        columnDefinitions={[
          { id: 'name', header: 'Name', isRowHeader: true, cell: x => x.name },
          { id: 'method', header: 'Servers go to', cell: x => methodLabel(x.recovery_method) },
          { id: 'limit', header: 'Damage limit', cell: x => `${x.max_down_percent}%` },
          { id: 'all', header: 'Protects', cell: x => (x.protect_all ? 'Every server' : 'Protected servers') },
          { id: 'hosts', header: 'Hosts', cell: x => x.hosts.join(', ') || '-' },
        ]}
        items={items} empty={<TableEmpty title="No segments" description="Without one, servers go to any host." />} />
      {modal && <SegmentModal segment={modal === 'edit' ? s : undefined} onDismiss={() => setModal(null)} onDone={async () => { setModal(null); await reload() }} />}
    </>
  )
}
