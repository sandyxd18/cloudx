import Popover from '@cloudscape-design/components/popover'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import { STATUS } from '../../utils/dns.js'

/** ACTIVE: the name servers answer with the last version. With ERROR the reason is one click away. */
export default function ZoneStatus({ zone }) {
  const s = <StatusIndicator type={STATUS[zone.status] || 'pending'}>{zone.status}</StatusIndicator>
  return zone.error ? <Popover header="Last change not served" content={`${zone.error}. It is tried again by itself.`} triggerType="text">{s}</Popover> : s
}
