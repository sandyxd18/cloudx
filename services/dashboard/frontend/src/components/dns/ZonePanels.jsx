import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Modal from '@cloudscape-design/components/modal'
import Checkbox from '@cloudscape-design/components/checkbox'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../../api.js'
import ActionModal from '../ActionModal.jsx'
import { TableEmpty } from '../common.jsx'

const time = (t) => (t ? new Date(`${t}Z`).toLocaleString() : 'Not yet')
const copy = (value, what) => <CopyToClipboard variant="inline" textToCopy={value} copyButtonAriaLabel={`Copy ${what}`} copySuccessText="Copied" copyErrorText="Not copied" />

/** Signatures of a zone, and what its registrar needs. */
export function Dnssec({ zone, act }) {
  const [ending, setEnding] = useState(false)
  const s = zone.dnssec
  return (
    <Container header={
      <Header variant="h2" description="Signs the zone, so that others can check that its answers are real."
        actions={s ? <Button onClick={() => setEnding(true)}>Turn off</Button> : <Button onClick={() => act(() => api.signZone(zone.id))}>Turn on</Button>}>
        DNSSEC
      </Header>}>
      {s ? (
        <SpaceBetween size="m">
          <Box>Enter the DS record at the registrar of the domain once the zone is ACTIVE. Until then the signatures do no harm, but nobody checks them.</Box>
          <KeyValuePairs items={[
            { label: 'DS record', value: copy(s.ds, 'DS record') }, { label: 'Public key (DNSKEY)', value: copy(s.dnskey, 'public key') },
            { label: 'Signed until', value: s.signed_until ? `${time(s.signed_until)}, renewed by itself a week before` : 'Not signed yet' },
          ]} />
        </SpaceBetween>
      ) : <Box color="text-body-secondary">Off</Box>}
      {ending && (
        <ActionModal title={`Turn off DNSSEC of ${zone.name}`} action="Turn off" onDismiss={() => setEnding(false)} submit={async () => { await api.unsignZone(zone.id); setEnding(false); act(async () => {}) }}>
          <Alert type="warning">First take the DS record away at the registrar and wait a day. While others still know it, the domain stops working for everyone who checks signatures. The key is deleted and cannot be brought back.</Alert>
        </ActionModal>
      )}
    </Container>
  )
}

/** Where a copied zone comes from. */
export function CopySource({ zone, act }) {
  return (
    <Container header={<Header variant="h2" description="The records are changed on the other name server." actions={<Button onClick={() => act(() => api.refreshZone(zone.id))}>Copy now</Button>}>Copied zone</Header>}>
      <KeyValuePairs columns={3} items={[
        { label: 'Copied from', value: zone.masters.join(', ') }, { label: 'Key', value: zone.tsig ? `${zone.tsig.name} (${zone.tsig.algorithm})` : 'None' },
        { label: 'Last compared', value: time(zone.copied_at) },
      ]} />
    </Container>
  )
}

/** Name servers elsewhere that copy a zone from here. The secret of a key is shown once. */
export function Secondaries({ zone, items, act }) {
  const [form, setForm] = useState(null)
  const [made, setMade] = useState(null)
  return (
    <>
      <Table
        trackBy="id"
        header={
          <Header variant="h2" counter={`(${items.length})`} description="Servers that may copy (AXFR) this zone. So that others ask them too, add them as NS records named @."
            actions={<Button onClick={() => setForm({ address: '', tsig: true })}>Add secondary</Button>}>Secondary servers</Header>}
        items={items}
        empty={<TableEmpty title="No secondaries" description="Copies of the zone are refused until you add one." />}
        columnDefinitions={[
          { id: 'address', header: 'Address', isRowHeader: true, cell: s => s.address },
          { id: 'key', header: 'Key', cell: s => s.key_name || 'None' },
          { id: 'actions', header: 'Actions', cell: s => <Button variant="inline-link" ariaLabel={`Remove ${s.address}`} onClick={() => act(() => api.deleteSecondary(zone.id, s.id))}>Remove</Button> },
        ]}
      />
      {form && (
        <ActionModal title="Add secondary" action="Add" disabled={!form.address.trim()} onDismiss={() => setForm(null)}
          submit={async () => { const s = await api.addSecondary(zone.id, { address: form.address.trim(), tsig: form.tsig }); setForm(null); setMade(s.tsig ? s : null); act(async () => {}) }}>
          <FormField label="Address" description="It is told when the zone changes."><Input value={form.address} onChange={({ detail }) => setForm(f => ({ ...f, address: detail.value }))} placeholder="203.0.113.5" /></FormField>
          <Checkbox checked={form.tsig} onChange={({ detail }) => setForm(f => ({ ...f, tsig: detail.checked }))} description="Whoever has the key may copy the zone, and nobody else. Without one, the address is enough.">Make a key (TSIG)</Checkbox>
        </ActionModal>
      )}
      {made && (
        <Modal visible onDismiss={() => setMade(null)} header={`Key for ${made.address}`}>
          <SpaceBetween size="m">
            <Alert type="info">Enter these at the other name server. The secret is not shown again.</Alert>
            <KeyValuePairs items={[{ label: 'Name', value: copy(made.tsig.name, 'name') }, { label: 'Algorithm', value: made.tsig.algorithm }, { label: 'Secret', value: copy(made.tsig.secret, 'secret') }]} />
          </SpaceBetween>
        </Modal>
      )}
    </>
  )
}
