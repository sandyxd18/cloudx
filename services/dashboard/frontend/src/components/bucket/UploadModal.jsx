import { useRef, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import ProgressBar from '@cloudscape-design/components/progress-bar'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../../api.js'
import { useToast } from '../../context.jsx'
import { PART_SIZE, sendObject, sizeText } from '../../utils/objects.js'

export default function UploadModal({ bucket, prefix, onDismiss, onDone }) {
  const toast = useToast()
  const [file, setFile] = useState(null)
  const [key, setKey] = useState(prefix)
  const [percent, setPercent] = useState(null)   // null: nothing is being sent
  const [error, setError] = useState('')
  const stop = useRef(null)
  const sending = percent !== null

  const submit = async () => {
    if (!file) { setError('Select a file to upload.'); return }
    if (!key || key.endsWith('/')) { setError('The object needs a name after the last "/".'); return }
    stop.current = new AbortController()
    setPercent(0); setError('')
    try {
      await sendObject(api, bucket.id, key, file, { onProgress: setPercent, signal: stop.current.signal })
      toast(`Object "${key}" uploaded`, 'success')
      onDone(); onDismiss()
    } catch (e) {
      setError(e.message); setPercent(null)
    }
  }

  return (
    <Modal
      visible
      onDismiss={() => { if (!sending) onDismiss() }}
      header={`Upload to ${bucket.name}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={() => (sending ? stop.current.abort() : onDismiss())} disabled={sending && file.size <= PART_SIZE}>Cancel</Button>
            <Button variant="primary" loading={sending} onClick={submit} data-testid="object-upload-submit">Upload</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <FormField label="File" description={file ? sizeText(file.size) : `A file over ${sizeText(PART_SIZE)} is sent in parts.`}>
          <input
            type="file"
            aria-label="File"
            disabled={sending}
            onChange={e => {
              const f = e.target.files?.[0]
              if (!f) return
              setFile(f)
              if (!key || key.endsWith('/') || key === prefix + file?.name) setKey(prefix + f.name)
            }}
          />
        </FormField>
        <FormField label="Object key" description='The name in the bucket. A "/" makes folders in the list.'>
          <Input value={key} disabled={sending} onChange={({ detail }) => setKey(detail.value)} placeholder="folder/filename.ext" controlId="object-key" />
        </FormField>
        {sending && file.size > PART_SIZE && <ProgressBar value={percent} label="Upload" />}
      </SpaceBetween>
    </Modal>
  )
}
