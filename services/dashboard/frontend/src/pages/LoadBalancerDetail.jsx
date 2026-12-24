import { useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import ExpandableSection from '@cloudscape-design/components/expandable-section'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { PageLoading, TableEmpty } from '../components/common.jsx'
import ResourceMetrics from '../components/telemetry/ResourceMetrics.jsx'
import L7Policies from '../components/L7Policies.jsx'
import { STATUS, isPending } from '../utils/loadBalancers.js'

function Val({ label, children }) {
  return <div><Box variant="awsui-key-label">{label}</Box><div>{children}</div></div>
}

export default function LoadBalancerDetailPage() {
  const { id } = useParams()
  const navigate = useNavigate()
  const [monitoring, setMonitoring] = useState(false)
  const [loading, setLoading] = useState(true)
  const [lb, setLb] = useState(null)
  const [listeners, setListeners] = useState([])
  const [pools, setPools] = useState({})

  async function load() {
    try {
      const [lbData, lsData] = await Promise.all([
        api.getLoadBalancer(id),
        api.getListeners(id),
      ])
      setLb(lbData)
      const lsList = lsData.listeners || []
      setListeners(lsList)

      const poolMap = {}
      for (const ls of lsList) {
        if (ls.default_pool_id) {
          try {
            const pool = await api.getPool(ls.default_pool_id)
            poolMap[ls.id] = pool
          } catch { /* ignore */ }
        }
      }
      setPools(poolMap)
    } catch { /* ignore */ } finally { setLoading(false) }
  }

  useEffect(() => { setLoading(true); setLb(null); load() }, [id])

  useEffect(() => {
    if (!isPending(lb)) return undefined
    const timer = setTimeout(load, 3000)
    return () => clearTimeout(timer)
  }, [lb])

  async function handleSync(poolId) {
    try {
      await api.syncPoolMembers(poolId)
      load()
    } catch { /* ignore */ }
  }

  if (loading) return <PageLoading text="Loading load balancer" />
  if (!lb) return <Box variant="h2">Load balancer not found</Box>

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={load}>Refresh</Button>
              <Button onClick={() => navigate('/load-balancers')}>Back</Button>
            </SpaceBetween>
          }
        >{lb.name}</Header>
      }
    >
      <SpaceBetween size="l">
        {lb.status_reason && (
          <Alert type={lb.provisioning_status === 'ERROR' ? 'error' : 'info'} header="The last change does not work yet">
            {lb.status_reason}. It is tried again until it works; until then the load balancer runs as before the change.
          </Alert>
        )}
        <Container header={<Header variant="h2">Details</Header>}>
          <ColumnLayout columns={3} variant="text-grid">
            <Val label="Type">{lb.lb_type === 'ALB' ? 'Application (L7)' : 'Network (L4)'}</Val>
            <Val label="VIP Address">{lb.vip_address || '-'}</Val>
            <Val label="VIP Network">{lb.vip_network_id || '-'}</Val>
            <Val label="Provisioning">
              <StatusIndicator type={STATUS[lb.provisioning_status] || 'info'}>
                {lb.provisioning_status}
              </StatusIndicator>
            </Val>
            <Val label="Operating">
              <StatusIndicator type={STATUS[lb.operating_status] || 'info'}>
                {lb.operating_status}
              </StatusIndicator>
            </Val>
            <Val label="Created">{lb.created_at}</Val>
          </ColumnLayout>
        </Container>

        {listeners.map(ls => {
          const pool = pools[ls.id]
          const members = pool?.members || []
          return (
            <Container key={ls.id} header={
              <Header variant="h2"
                actions={pool?.server_group_id && (
                  <Button onClick={() => handleSync(pool.id)}>Sync members</Button>
                )}
              >
                Listener: {ls.name} ({ls.protocol}:{ls.protocol_port})
              </Header>
            }>
              <SpaceBetween size="m">
                {pool && (
                  <Box>
                    <Box variant="awsui-key-label">Pool: {pool.name}</Box>
                    <Box variant="small">
                      Algorithm: {pool.lb_algorithm} | Server Group: {pool.server_group_id || 'manual'}
                    </Box>
                  </Box>
                )}
                <Table
                  columnDefinitions={[
                    { id: 'address', header: 'Address', cell: m => m.address },
                    { id: 'port', header: 'Port', cell: m => m.protocol_port },
                    { id: 'weight', header: 'Weight', cell: m => m.weight },
                    { id: 'instance', header: 'Instance', cell: m => m.instance_id || '-' },
                    { id: 'status', header: 'Status', cell: m => (
                      <StatusIndicator type={STATUS[m.operating_status] || 'info'}>
                        {m.operating_status}
                      </StatusIndicator>
                    )},
                  ]}
                  items={members}
                  empty={<TableEmpty title="No members" subtitle="Members will be synced from the server group." />}
                  header={<Header variant="h3" counter={`(${members.length})`}>Members</Header>}
                />
                {lb.lb_type === 'ALB' && ['HTTP', 'HTTPS'].includes(ls.protocol) && <L7Policies listenerId={ls.id} />}
              </SpaceBetween>
            </Container>
          )
        })}
        <ExpandableSection variant="container" headerText="Monitoring" expanded={monitoring} onChange={({ detail }) => setMonitoring(detail.expanded)}>
          {monitoring && <ResourceMetrics type="load_balancer" id={lb.id} />}
        </ExpandableSection>
      </SpaceBetween>
    </ContentLayout>
  )
}
