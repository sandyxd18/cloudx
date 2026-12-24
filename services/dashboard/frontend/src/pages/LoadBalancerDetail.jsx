import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import ButtonDropdown from '@cloudscape-design/components/button-dropdown'
import ColumnLayout from '@cloudscape-design/components/column-layout'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useAuth, useToast } from '../context.jsx'
import { PageLoading, TableEmpty, fmtDate } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import FieldsModal from '../components/Fields.jsx'
import L7Policies from '../components/L7Policies.jsx'
import LoadBalancerCertificates from '../components/LoadBalancerCertificates.jsx'
import LoadBalancerPool from '../components/LoadBalancerPool.jsx'
import LoadBalancerStats from '../components/LoadBalancerStats.jsx'
import ResourceMetrics from '../components/telemetry/ResourceMetrics.jsx'
import {
  STATUS, balancerFields, bodyOf, certificateFields, flatPool, isPending, listenerFields, memberFields, monitorFields, poolBody, poolFields,
} from '../utils/loadBalancers.js'

function Val({ label, children }) {
  return <div><Box variant="awsui-key-label">{label}</Box><div>{children}</div></div>
}

const State = ({ value }) => <StatusIndicator type={STATUS[value] || 'info'}>{value}</StatusIndicator>

export default function LoadBalancerDetailPage() {
  const { id } = useParams()
  const navigate = useNavigate()
  const toast = useToast()
  const { user } = useAuth()
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [lb, setLb] = useState(null)
  const [listeners, setListeners] = useState([])
  const [pools, setPools] = useState([])
  const [certificates, setCertificates] = useState([])
  const [form, setForm] = useState(null)       // props of FieldsModal
  const [removing, setRemoving] = useState(null)   // {title, name, run, text}
  const [busy, setBusy] = useState(false)

  const load = useCallback(async () => {
    try {
      const it = await api.getLoadBalancer(id)
      const [ls, ps, certs] = await Promise.all([api.getListeners(id), api.getPools(id), it.lb_type === 'ALB' ? api.getLBCertificates(id) : { certificates: [] }])
      const whole = await Promise.all((ps.pools || []).map(p => api.getPool(p.id)))
      setLb(it)
      setListeners(ls.listeners || [])
      setPools(whole)
      setCertificates(certs.certificates || [])
      setError(null)
    } catch (e) { setError(e) } finally { setLoading(false) }
  }, [id])

  useEffect(() => { setLoading(true); setLb(null); load() }, [load])

  const pending = isPending(lb)
  useEffect(() => {
    if (!pending) return undefined
    const timer = setInterval(load, 3000)
    return () => clearInterval(timer)
  }, [pending, load])

  const done = async text => { setForm(null); setRemoving(null); toast(text, 'success'); await load() }
  const edit = (title, fields, call, { row, body = bodyOf, text = 'Saved', submitText } = {}) => setForm({
    title, fields, row, submitText,
    onSubmit: async values => {
      const b = body(fields, values, row)
      if (row && !Object.keys(b).length) { setForm(null); return }
      await call(b)
      await done(text)
    },
  })
  const remove = (what, name, run, after) => setRemoving({ title: `Delete ${what}`, name, run, after })
  const act = async (call, text) => { try { await call(); await done(text) } catch (e) { toast(e.message, 'error') } }

  if (loading) return <PageLoading text="Loading load balancer" />
  if (!lb) {
    return error && error.status !== 404
      ? <Alert type="error" statusIconAriaLabel="Error" action={<Button onClick={load}>Retry</Button>}>{error.message}</Alert>
      : <Box variant="h2">Load balancer not found</Box>
  }

  const alb = lb.lb_type === 'ALB'
  const type = lb.lb_type
  const twoNodes = lb.topology === 'ACTIVE_STANDBY'

  const listenerForm = ls => (ls
    ? edit(`Edit listener ${ls.name}`, listenerFields({ type, certificates, pools: pools.filter(p => p.protocol === ls.protocol || (alb && p.protocol !== 'TCP' && ls.protocol !== 'TCP')), edit: true }),
      b => api.updateListener(ls.id, b), { row: ls })
    : edit('Add listener', listenerFields({ type, certificates }), b => api.createListener(id, b), { text: 'Listener added' }))
  const poolForm = (ls, pool) => edit(pool ? `Edit pool ${pool.name}` : `Add pool to ${ls.name}`, poolFields({ type, protocol: ls.protocol }),
    b => (pool ? api.updatePool(pool.id, b) : api.createPool(ls.id, b)), { row: pool && flatPool(pool), body: poolBody, text: pool ? 'Saved' : 'Pool added' })
  const certificateForm = async cert => {
    const containers = await api.getSecretContainers().then(r => (Array.isArray(r) ? r : r?.containers || r?.items || [])).catch(() => [])
    edit(cert ? `Renew certificate ${cert.name}` : 'Add certificate', certificateFields({ containers, edit: !!cert }),
      b => (cert ? api.updateLBCertificate(id, cert.id, b) : api.createLBCertificate(id, b)), { row: cert, text: cert ? 'Certificate renewed' : 'Certificate added' })
  }
  const onPool = (ls, pool) => (what, member) => {
    if (what === 'edit') poolForm(ls, pool)
    if (what === 'member') edit(`Add member to ${pool.name}`, memberFields({ type }), b => api.addPoolMember(pool.id, b), { text: 'Member added' })
    if (what === 'editMember') edit(`Edit member ${member.address}:${member.protocol_port}`, memberFields({ type, edit: true }), b => api.updatePoolMember(pool.id, member.id, b), { row: member })
    if (what === 'removeMember') remove('member', `${member.address}:${member.protocol_port}`, () => api.deletePoolMember(pool.id, member.id))
    if (what === 'monitor') {
      const hm = pool.health_monitor
      edit(`Health check of ${pool.name}`, monitorFields({ type, protocol: ls.protocol }), b => (hm ? api.updateHealthMonitor(pool.id, b) : api.createHealthMonitor(pool.id, b)), { row: hm || undefined })
    }
    if (what === 'unmonitor') remove('health check', `of ${pool.name}`, () => api.deleteHealthMonitor(pool.id))
    if (what === 'sync') act(() => api.syncPoolMembers(pool.id), 'Members are those of the server group')
    if (what === 'delete') remove('pool', pool.name, () => api.deletePool(pool.id))
  }

  const confirmRemoval = async () => {
    setBusy(true)
    try {
      await removing.run()
      if (removing.after) removing.after()
      else await done('Deleted')
    } catch (e) { toast(e.message, 'error'); setRemoving(null) } finally { setBusy(false) }
  }

  const listenerTab = (
    <SpaceBetween size="l">
      <Header variant="h2" counter={`(${listeners.length})`} actions={<Button onClick={() => listenerForm()} data-testid="add-listener">Add listener</Button>}>Listeners</Header>
      {!listeners.length && <TableEmpty title="No listeners" description="A listener is a port that clients connect to." />}
      {listeners.map(ls => (
        <Container key={ls.id} header={
          <Header variant="h2" description={ls.allowed_cidrs ? `Only for ${ls.allowed_cidrs.join(', ')}` : undefined}
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => listenerForm(ls)}>Edit</Button>
                <Button onClick={() => poolForm(ls)}>Add pool</Button>
                <Button onClick={() => remove('listener', ls.name, () => api.deleteListener(ls.id))}>Delete</Button>
              </SpaceBetween>
            }>{ls.name} ({ls.protocol}:{ls.protocol_port})</Header>
        }>
          <SpaceBetween size="l">
            {pools.filter(p => p.listener_id === ls.id || p.id === ls.default_pool_id).map(p => (
              <LoadBalancerPool key={p.id} pool={p} isDefault={p.id === ls.default_pool_id} alb={alb} on={onPool(ls, p)} />
            ))}
            {!ls.default_pool_id && <Alert type="warning" statusIconAriaLabel="Warning">This listener has no default pool, so clients get no answer from a server.</Alert>}
            {alb && ['HTTP', 'HTTPS'].includes(ls.protocol) && <L7Policies listenerId={ls.id} pools={pools.filter(p => p.protocol !== 'TCP')} tls={ls.protocol === 'HTTPS'} onChange={load} />}
          </SpaceBetween>
        </Container>
      ))}
    </SpaceBetween>
  )

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh" />
              <ButtonDropdown
                items={[
                  { id: 'edit', text: 'Edit' },
                  ...(alb && user?.role === 'admin' ? [{ id: 'failover', text: twoNodes ? 'Move the address to the standby' : 'Move to another node', disabled: pending }] : []),
                  { id: 'delete', text: 'Delete' },
                ]}
                onItemClick={({ detail }) => {
                  if (detail.id === 'edit') edit(`Edit ${lb.name}`, balancerFields(lb), b => api.updateLoadBalancer(id, b), { row: lb })
                  if (detail.id === 'failover') act(() => api.failoverLoadBalancer(id), 'The load balancer moves to another node')
                  if (detail.id === 'delete') remove('load balancer', lb.name, () => api.deleteLoadBalancer(id), () => { toast('Load balancer is being deleted', 'success'); navigate('/load-balancers') })
                }}
              >Actions</ButtonDropdown>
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
        {error && <Alert type="warning" statusIconAriaLabel="Warning">These are not the latest data: {error.message}</Alert>}
        <Container header={<Header variant="h2">Details</Header>}>
          <ColumnLayout columns={4} variant="text-grid">
            <Val label="Type">{alb ? 'Application (L7)' : 'Network (L4)'}</Val>
            <Val label="VIP address">{lb.vip_address || '—'}{lb.vip_floating_ip ? ` (${lb.vip_floating_ip})` : ''}</Val>
            <Val label="Provisioning"><State value={lb.provisioning_status} /></Val>
            <Val label="Operating"><State value={lb.operating_status} /></Val>
            <Val label="VIP network">{lb.vip_network_id || '—'}</Val>
            {alb && <Val label="Topology">{twoNodes ? 'Two nodes' : 'One node'}</Val>}
            {alb && <Val label={twoNodes ? 'Nodes' : 'Node'}>
              {twoNodes ? lb.sides.map(s => <div key={s.host}>{s.host}, {s.address || 'no address yet'}: {s.role === 'ACTIVE' ? 'has the address' : 'standby'}</div>) : lb.host || '—'}
            </Val>}
            <Val label="Created">{fmtDate(lb.created_at)}</Val>
          </ColumnLayout>
        </Container>
        <Tabs tabs={[
          { id: 'listeners', label: 'Listeners', content: listenerTab },
          ...(alb ? [{ id: 'certificates', label: 'Certificates', content: (
            <LoadBalancerCertificates certificates={certificates} listeners={listeners} onAdd={() => certificateForm()} onRenew={certificateForm}
              onDelete={c => remove('certificate', c.name, () => api.deleteLBCertificate(id, c.id))} />
          ) }] : []),
          { id: 'statistics', label: 'Statistics', content: <LoadBalancerStats lb={lb} pools={pools} /> },
          { id: 'monitoring', label: 'Monitoring', content: <ResourceMetrics type="load_balancer" id={lb.id} /> },
        ]} />
      </SpaceBetween>
      {form && <FieldsModal {...form} onDismiss={() => setForm(null)} />}
      {removing && <DeleteModal visible title={removing.title} itemName={removing.name} requireText={false} loading={busy} onDismiss={() => setRemoving(null)} onConfirm={confirmRemoval} />}
    </ContentLayout>
  )
}
