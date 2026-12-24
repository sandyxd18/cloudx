import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Checkbox from '@cloudscape-design/components/checkbox'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import FileUpload from '@cloudscape-design/components/file-upload'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Modal from '@cloudscape-design/components/modal'
import RadioGroup from '@cloudscape-design/components/radio-group'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Textarea from '@cloudscape-design/components/textarea'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { ALGORITHMS, importText, zoneBody, zoneForm, zoneReady } from '../../utils/dns.js'
import ActionModal from '../ActionModal.jsx'

const SCOPES = [{ value: 'public', label: 'Public (served on the internet)' }, { value: 'internal', label: 'Internal (tenant VMs only)' }]

/** Make a zone, or change the settings of `zone`. */
export function ZoneModal({ zone, onDismiss, onDone }) {
  const [f, setF] = useState(zoneForm(zone))
  const set = (k) => ({ detail }) => setF(x => ({ ...x, [k]: detail.value }))
  const submit = async () => {
    const body = zoneBody(f, zone)
    onDone(zone ? await api.updateZone(zone.id, body) : await api.createZone(body))
  }
  const keys = [{ value: 'none', label: 'No key' }, ...(zone?.tsig ? [{ value: 'keep', label: `Keep the key ${zone.tsig.name}` }] : []), { value: 'new', label: zone?.tsig ? 'Another key' : 'With a key (TSIG)' }]
  return (
    <ActionModal title={zone ? `Change ${zone.name}` : 'Create zone'} action={zone ? 'Save' : 'Create'} disabled={!zoneReady(f, zone)} submit={submit} onDismiss={onDismiss}>
      {!zone && (
        <FormField label="Zone name" description="For example example.com. VMs get the zone when the name is proven to be yours, or is a private one such as corp.internal.">
          <Input value={f.name} onChange={set('name')} placeholder="example.com" />
        </FormField>
      )}
      {!zone && (
        <FormField label="Scope">
          <Select selectedOption={SCOPES.find(s => s.value === f.scope)} options={SCOPES} onChange={({ detail }) => setF(x => ({ ...x, scope: detail.selectedOption.value }))} />
        </FormField>
      )}
      {!zone && (
        <FormField label="Records">
          <RadioGroup value={f.copy ? 'copy' : 'here'} onChange={({ detail }) => setF(x => ({ ...x, copy: detail.value === 'copy' }))}
            items={[{ value: 'here', label: 'Kept here' }, { value: 'copy', label: 'Copied from another name server', description: 'You change them there. CloudX looks for changes at least every hour.' }]} />
        </FormField>
      )}
      {f.copy ? (
        <>
          <FormField label="Name servers to copy from" description="Addresses, one per line. The first that answers is used." constraintText="They must allow the platform's controllers, or a key, to copy the zone (AXFR).">
            <Textarea value={f.masters} onChange={set('masters')} rows={2} placeholder="192.0.2.53" />
          </FormField>
          <FormField label="Key">
            <Select selectedOption={keys.find(k => k.value === f.key)} options={keys} onChange={({ detail }) => setF(x => ({ ...x, key: detail.selectedOption.value }))} />
          </FormField>
          {f.key === 'new' && (
            <>
              <FormField label="Key name" description="As the other server calls it"><Input value={f.keyName} onChange={set('keyName')} /></FormField>
              <FormField label="Algorithm">
                <Select selectedOption={ALGORITHMS.find(a => a.value === f.algorithm)} options={ALGORITHMS} onChange={({ detail }) => setF(x => ({ ...x, algorithm: detail.selectedOption.value }))} />
              </FormField>
              <FormField label="Secret" description="In base64"><Input value={f.secret} onChange={set('secret')} type="password" autoComplete={false} /></FormField>
            </>
          )}
        </>
      ) : (
        <>
          <FormField label="TTL" constraintText="How long others may keep an answer, 60 to 604800 seconds">
            <Input value={f.ttl} onChange={set('ttl')} type="number" inputMode="numeric" />
          </FormField>
          <FormField label={<span>Contact email <i>- optional</i></span>}>
            <Input value={f.email} onChange={set('email')} placeholder="admin@example.com" />
          </FormField>
        </>
      )}
      <FormField label={<span>Description <i>- optional</i></span>}>
        <Input value={f.description} onChange={set('description')} />
      </FormField>
    </ActionModal>
  )
}

/** The records of a zone file; what the file has left out or changed is shown before the window closes. */
export function ImportModal({ zone, onDismiss, onDone }) {
  const [text, setText] = useState('')
  const [files, setFiles] = useState([])
  const [replace, setReplace] = useState(false)
  const [result, setResult] = useState(null)
  const toast = useToast()
  const submit = async () => {
    const r = await api.importZone(zone.id, { zone_file: text, replace })
    onDone()
    if (r.ignored.length || r.notes.length) return setResult(r)
    toast(importText(r), 'success')
    onDismiss()
  }
  if (result) {
    return (
      <Modal visible onDismiss={onDismiss} header={`Import into ${zone.name}`}>
        <SpaceBetween size="m">
          <Alert type="success">{importText(result)}</Alert>
          <Box>
            {result.ignored.map(i => <div key={`i${i.line}`}>Line {i.line} left out: {i.reason}</div>)}
            {result.notes.map(n => <div key={n}>{n}</div>)}
          </Box>
        </SpaceBetween>
      </Modal>
    )
  }
  return (
    <ActionModal title={`Import into ${zone.name}`} action="Import" size="large" disabled={!text.trim()} submit={submit} onDismiss={onDismiss}>
      <FormField label="Zone file" description="As BIND and most DNS providers write it. When one line is wrong, nothing changes.">
        <FileUpload
          value={files}
          onChange={async ({ detail }) => { setFiles(detail.value); if (detail.value[0]) setText(await detail.value[0].text()) }}
          i18nStrings={{ uploadButtonText: () => 'Choose file', dropzoneText: () => 'Drop the file here', removeFileAriaLabel: () => 'Remove file', limitShowFewer: '', limitShowMore: '', errorIconAriaLabel: 'Error' }}
        />
      </FormField>
      <FormField label="Records" stretch>
        <Textarea value={text} onChange={({ detail }) => setText(detail.value)} rows={12} spellcheck={false} placeholder={'www  300  IN  A  192.0.2.10'} />
      </FormField>
      <Checkbox checked={replace} onChange={({ detail }) => setReplace(detail.checked)} description="Automatic records stay.">
        Also delete the records that are not in the file
      </Checkbox>
    </ActionModal>
  )
}

/** Offer a zone to another project. The key is shown once. */
export function TransferModal({ zone, onDismiss }) {
  const [project, setProject] = useState('')
  const [offer, setOffer] = useState(null)
  if (offer) {
    const copy = (v, what) => <CopyToClipboard variant="inline" textToCopy={v} copyButtonAriaLabel={`Copy ${what}`} copySuccessText="Copied" copyErrorText="Not copied" />
    return (
      <Modal visible onDismiss={onDismiss} header={`${zone.name} is offered`}>
        <SpaceBetween size="m">
          <Alert type="info">Give both to somebody of the other project, who chooses DNS, Transfers, Take over a zone. The key is not shown again and ends in 7 days.</Alert>
          <KeyValuePairs items={[{ label: 'Transfer ID', value: copy(offer.id, 'ID') }, { label: 'Key', value: copy(offer.key, 'key') }]} />
        </SpaceBetween>
      </Modal>
    )
  }
  return (
    <ActionModal title={`Hand over ${zone.name}`} action="Offer" onDismiss={onDismiss} submit={async () => setOffer(await api.offerZone(zone.id, project.trim() ? { project_id: project.trim() } : {}))}>
      <Box>The zone and your records in it go to the project that takes it. An offer that you made before ends.</Box>
      <FormField label={<span>Project ID <i>- optional</i></span>} description="Only this project can take the zone. Without it, everybody who has the key can.">
        <Input value={project} onChange={({ detail }) => setProject(detail.value)} />
      </FormField>
    </ActionModal>
  )
}
