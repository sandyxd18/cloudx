import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { TableEmpty } from './common.jsx'
import { STATUS } from '../utils/loadBalancers.js'

const check = m => (m ? `${m.type}${m.url_path && m.type.startsWith('HTTP') ? ` ${m.http_method} ${m.url_path}` : ''} every ${m.delay} s` : 'none: members always count as healthy')
const persistence = p => (p ? `, a client stays by ${p.type === 'COOKIE' ? 'cookie' : 'address'}` : '')

/** A pool of a listener: its members, and what can be done with it. `on(what, member)` */
export default function LoadBalancerPool({ pool, isDefault, alb, on }) {
  const members = pool.members || []
  return (
    <Table
      items={members} trackBy="id" variant="embedded" wrapLines
      header={
        <Header variant="h3" counter={`(${members.length})`}
          description={`${isDefault ? 'Gets the traffic of the listener' : 'Only for L7 policies'}. ${pool.lb_algorithm}${persistence(pool.session_persistence)}. Health check: ${check(pool.health_monitor)}.`}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={() => on('member')}>Add member</Button>
              <ButtonDropdown ariaLabel={`Actions of pool ${pool.name}`} onItemClick={({ detail }) => on(detail.id)} items={[
                { id: 'edit', text: 'Edit pool' },
                { id: 'monitor', text: pool.health_monitor ? 'Edit health check' : 'Add health check' },
                ...(pool.health_monitor ? [{ id: 'unmonitor', text: 'Remove health check' }] : []),
                ...(pool.server_group_id ? [{ id: 'sync', text: 'Sync with server group' }] : []),
                { id: 'delete', text: 'Delete pool' },
              ]}>Pool</ButtonDropdown>
            </SpaceBetween>
          }>Pool: {pool.name}</Header>
      }
      columnDefinitions={[
        { id: 'address', header: 'Address', cell: m => `${m.address}:${m.protocol_port}`, isRowHeader: true },
        { id: 'name', header: 'Name', cell: m => m.name || '—' },
        { id: 'weight', header: 'Weight', cell: m => m.weight },
        ...(alb ? [{ id: 'backup', header: 'Backup', cell: m => (m.backup ? 'Yes' : 'No') }] : []),
        { id: 'status', header: 'Status', cell: m => <StatusIndicator type={STATUS[m.operating_status] || 'info'}>{m.operating_status}</StatusIndicator> },
        { id: 'act', header: 'Actions', cell: m => (
          <SpaceBetween direction="horizontal" size="s">
            <Button variant="inline-link" ariaLabel={`Edit member ${m.address}`} onClick={() => on('editMember', m)}>Edit</Button>
            <Button variant="inline-link" ariaLabel={`Remove member ${m.address}`} onClick={() => on('removeMember', m)}>Remove</Button>
          </SpaceBetween>
        ) },
      ]}
      empty={<TableEmpty title="No members" description="Clients get no answer from a server until there is one." />}
    />
  )
}
