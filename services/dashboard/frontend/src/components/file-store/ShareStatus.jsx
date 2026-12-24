import Box from '@cloudscape-design/components/box'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import { statusType } from '../../utils/shares.js'

/** The status of a share, share network or snapshot, with the reason under it. */
export default function ShareStatus({ of }) {
  return (
    <>
      <StatusIndicator type={statusType(of.status)}>{of.status}</StatusIndicator>
      {of.status_reason && <Box variant="small" display="block" color="text-body-secondary">{of.status_reason}</Box>}
    </>
  )
}
