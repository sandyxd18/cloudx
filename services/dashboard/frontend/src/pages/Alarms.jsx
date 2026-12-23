import { useCallback, useEffect, useMemo, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { TableEmpty, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import SecretModal from '../components/SecretModal.jsx'
import AlarmDetail, { AlarmState } from '../components/alarms/AlarmDetail.jsx'
import AlarmModal from '../components/alarms/AlarmModal.jsx'
import useResources from '../components/telemetry/useResources.js'
import { newSecrets, ruleText } from '../utils/alarms.js'
import { byName } from '../utils/metrics.js'

const REFRESH = 30000   // how often alarms are evaluated

export default function AlarmsPage() {
  const toast = useToast()
  const found = useResources()
  const [items, setItems] = useState([])
  const [types, setTypes] = useState({})
  const [loading, setLoading] = useState(true)
  const [selected, setSelected] = useState([])   // ids
  const [modal, setModal] = useState(null)       // 'create' | 'edit' | 'delete'
  const [secrets, setSecrets] = useState([])
  const [busy, setBusy] = useState(false)

  const load = useCallback(() => api.getAlarms().then(setItems).catch(e => toast(e.message, 'error')).finally(() => setLoading(false)), [toast])
  useEffect(() => {
    load()
    api.getMetricTypes().then(t => setTypes(byName(t))).catch(e => toast(e.message, 'error'))
    const timer = setInterval(load, REFRESH)
    return () => clearInterval(timer)
  }, [load, toast])

  const names = useMemo(() => Object.fromEntries([...Object.values(found).flat(), ...items].map(i => [i.id, i.name])), [found, items])
  const name = useCallback((id) => names[id] || id, [names])
  const chosen = items.filter(a => selected.includes(a.id))
  const [one] = chosen.length === 1 ? chosen : []

  const each = async (what, done) => {
    setBusy(true)
    let ok = 0
    for (const a of [...chosen].sort((x, y) => !!y.combine - !!x.combine)) {   // a combined alarm goes before those that it uses
      try { await what(a); ok += 1 } catch (e) { toast(`${a.name}: ${e.message}`, 'error') }
    }
    if (ok) toast(done, 'success')
    setBusy(false); setModal(null); load()
  }
  const saved = (a) => { setModal(null); setSecrets(newSecrets(a)); setSelected([a.id]); load() }

  return (
    <ContentLayout header={<Header variant="h1" description="They watch metrics, and do something when a limit is breached">Alarms</Header>}>
      <SpaceBetween size="l">
        <Table
          variant="container" selectionType="multi" trackBy="id"
          selectedItems={chosen}
          onSelectionChange={({ detail }) => setSelected(detail.selectedItems.map(a => a.id))}
          ariaLabels={{ selectionGroupLabel: 'Select alarms', allItemsSelectionLabel: () => 'Select all', itemSelectionLabel: (_, a) => a.name }}
          header={
            <Header variant="h2" counter={counterText(items.length, chosen.length)} description="Select an alarm to see its history and what its actions did." actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button iconName="refresh" onClick={load} ariaLabel="Refresh alarms" />
                <Button disabled={!chosen.length || busy} onClick={() => each(a => api.updateAlarm(a.id, { enabled: !chosen[0].enabled }), chosen[0].enabled ? 'Turned off' : 'Turned on')} data-testid="alarm-toggle">
                  {chosen[0]?.enabled === false ? 'Turn on' : 'Turn off'}
                </Button>
                <Button disabled={!one} onClick={() => setModal('edit')} data-testid="alarm-edit">Edit</Button>
                <Button disabled={!chosen.length} onClick={() => setModal('delete')} data-testid="alarm-delete">Delete</Button>
                <Button variant="primary" onClick={() => setModal('create')} data-testid="alarm-create">Create alarm</Button>
              </SpaceBetween>
            }>Alarms</Header>
          }
          columnDefinitions={[
            { id: 'name', header: 'Name', cell: a => <Box fontWeight="bold">{a.name}</Box>, isRowHeader: true },
            { id: 'state', header: 'State', minWidth: 160, cell: a => <AlarmState alarm={a} /> },
            { id: 'rule', header: 'Fires when', minWidth: 260, cell: a => ruleText(a, types, name) },
            { id: 'actions', header: 'Actions', cell: a => a.actions.length || '-' },
          ]}
          items={items} loading={loading} loadingText="Loading alarms" wrapLines
          empty={<TableEmpty title="No alarms" description="Create an alarm to watch a metric." />}
        />
        {one && <AlarmDetail key={one.id} alarm={one} types={types} name={name} />}
      </SpaceBetween>
      {(modal === 'create' || modal === 'edit') && <AlarmModal alarm={modal === 'edit' ? one : null} alarms={items} types={types} found={found} name={name} onDismiss={() => setModal(null)} onDone={saved} />}
      {modal === 'delete' && <DeleteModal title={chosen.length > 1 ? 'Delete alarms' : 'Delete alarm'} itemCount={chosen.length} itemName={one?.name} loading={busy} onDismiss={() => setModal(null)}
        onConfirm={() => each(a => api.deleteAlarm(a.id), 'Deleted')} />}
      {secrets.length > 0 && (
        <SecretModal key={secrets[0].secret} secret={secrets[0].secret} onDismiss={() => setSecrets(s => s.slice(1))}>
          Every request to {secrets[0].url} is signed with it. The endpoint checks the header X-CloudX-Signature to know that the request comes from this alarm.
        </SecretModal>
      )}
    </ContentLayout>
  )
}
