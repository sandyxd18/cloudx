import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'

/** The secret of a webhook, once. `children` replaces what is said about its use. */
export default function SecretModal({ secret, onDismiss, children }) {
  return (
    <Modal visible onDismiss={onDismiss} header="Secret of the webhook" footer={<Box float="right"><Button variant="primary" onClick={onDismiss} data-testid="secret-done">Done</Button></Box>}>
      <SpaceBetween size="m">
        <Alert type="warning" statusIconAriaLabel="Warning">Copy it now: it will not be shown again.</Alert>
        <CopyToClipboard variant="inline" textToCopy={secret} copyButtonAriaLabel="Copy secret" copySuccessText="Copied" copyErrorText="Could not copy" />
        <Box variant="p">{children || 'Every request is signed with it. The endpoint checks the header X-CloudX-Signature to know that the message comes from this topic.'}</Box>
      </SpaceBetween>
    </Modal>
  )
}
