import { useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'

/** A form in a modal. `submit` makes the API call; its error stays in the modal, so nothing that was typed is lost. */
export default function ActionModal({ title, action, disabled, size, submit, onDismiss, children }) {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const run = async () => {
    setLoading(true); setError('')
    try { await submit() } catch (e) { setError(e.message); setLoading(false) }
  }
  return (
    <Modal visible size={size} onDismiss={onDismiss} header={title} footer={
      <Box float="right"><SpaceBetween direction="horizontal" size="xs">
        <Button onClick={onDismiss}>Cancel</Button>
        <Button variant="primary" loading={loading} disabled={disabled} onClick={run} data-testid="action-submit">{action}</Button>
      </SpaceBetween></Box>
    }>
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        {children}
      </SpaceBetween>
    </Modal>
  )
}
