import { useEffect, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import { api } from '../../api.js'
import { timeField, timeProblem } from '../../utils/databases.js'
import { imageOptions } from '../../utils/images.js'
import ActionModal from '../ActionModal.jsx'

const local = utc => new Date(utc).toLocaleString()

/** A new instance as `id` was at one second; `id` itself can be gone. `onDone` gets the answer, with the new password. */
export default function RestoreToTime({ id, onDismiss, onDone }) {
  const [found, setFound] = useState(null)
  const [error, setError] = useState('')
  const [form, setForm] = useState({ name: '', time: '', network: null, image: null, flavor: null })
  const set = (k, v) => setForm(f => ({ ...f, [k]: v }))

  useEffect(() => {
    Promise.all([api.getDatabaseRestorable(id), api.getNetworks(), api.getImages(), api.getFlavors()]).then(([r, n, i, f]) => {
      setFound({
        ranges: r.ranges,
        networks: (n.networks || n.items || n || []).filter(x => !x.external).map(x => ({ value: x.id, label: x.name })),
        images: imageOptions(i.images || i.items || i || []),
        flavors: (f.flavors || f.items || f || []).map(x => ({ value: x.name, label: x.name })),
      })
      if (r.ranges.length) set('time', timeField(r.ranges[r.ranges.length - 1].until))
    }).catch(e => setError(e.message))
  }, [id])

  const ranges = found?.ranges || []
  const wrong = found && ranges.length ? timeProblem(ranges, form.time) : ''
  const submit = async () => onDone(await api.restoreDatabaseToTime(id, {
    name: form.name, time: new Date(form.time).toISOString(), network_id: form.network.value, image: form.image.value, flavor: form.flavor.value,
  }))
  return (
    <ActionModal title="Restore to a point in time" action="Restore" submit={submit} onDismiss={onDismiss}
      disabled={!ranges.length || Boolean(wrong) || !form.name || !form.network || !form.image || !form.flavor}>
      {error && <Alert type="error">{error}</Alert>}
      {found && !ranges.length && <Alert type="info">Nothing can be restored yet. It begins with the first backup after point-in-time recovery was enabled.</Alert>}
      <Box>A new database is made, as this one was at that second. This one is not changed.</Box>
      <FormField label="Time (the time zone of this browser)" errorText={wrong} description={ranges.map(r => `${local(r.from)} to ${local(r.until)}`).join('; ')}>
        <input type="datetime-local" step="1" value={form.time} onChange={e => set('time', e.target.value)} aria-label="Time" />
      </FormField>
      <FormField label="New name"><Input value={form.name} onChange={({ detail }) => set('name', detail.value)} /></FormField>
      <FormField label="Network">
        <Select selectedOption={form.network} onChange={({ detail }) => set('network', detail.selectedOption)} options={found?.networks || []} placeholder="Choose a network" />
      </FormField>
      <FormField label="Image" description="The same Ubuntu image as the original, so that the engine version matches.">
        <Select selectedOption={form.image} onChange={({ detail }) => set('image', detail.selectedOption)} options={found?.images || []} placeholder="Choose an image" />
      </FormField>
      <FormField label="Flavor">
        <Select selectedOption={form.flavor} onChange={({ detail }) => set('flavor', detail.selectedOption)} options={found?.flavors || []} placeholder="Choose a flavor" />
      </FormField>
    </ActionModal>
  )
}
