import StatusIndicator from '@cloudscape-design/components/status-indicator'
import { healthOf } from '../../utils/databases.js'

/** What the agent on the server says of the database itself. */
export default function DatabaseHealth({ instance }) {
  const health = healthOf(instance)
  return health ? <StatusIndicator type={health[0]}>{health[1]}</StatusIndicator> : '-'
}
