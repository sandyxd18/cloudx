import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'

export default function PasswordModal({ user, password, onDismiss }) {
  return (
    <Modal visible onDismiss={onDismiss} header={`Save the password of ${user}`}
      footer={<Box float="right"><Button variant="primary" onClick={onDismiss}>Done</Button></Box>}>
      <SpaceBetween size="m">
        <Alert type="warning">This password is shown once and is not stored. Copy it now.</Alert>
        <Box variant="code"><CopyToClipboard variant="inline" textToCopy={password} copySuccessText="Copied" copyErrorText="Not copied" /></Box>
      </SpaceBetween>
    </Modal>
  )
}
