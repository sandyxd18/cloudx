import { useCallback, useEffect, useState } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import Header from '@cloudscape-design/components/header'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Link from '@cloudscape-design/components/link'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { PageLoading, ResourceStatus, TableEmpty, fmtDate } from '../components/common.jsx'
import FieldsModal from '../components/Fields.jsx'
import DeleteGroups from '../components/scaling-groups/DeleteGroups.jsx'
import ScaleModal from '../components/scaling-groups/ScaleModal.jsx'
import useThings from '../components/scaling-groups/useThings.js'
import { groupBody, numbersOf, ruleFields, templateFields, templateRow } from '../utils/scalingGroups.js'

const REFRESH = 5000
const WHAT = { scale_out: 'Added', scale_in: 'Removed', lost: 'Lost' }

export default function ScalingGroupDetailPage() {
  const { id } = useParams()
  const navigate = useNavigate()
  const toast = useToast()
  const things = useThings()
  const [group, setGroup] = useState(null)
  const [members, setMembers] = useState([])
  const [history, setHistory] = useState([])
  const [templates, setTemplates] = useState([])
  const [loading, setLoading] = useState(true)
  const [modal, setModal] = useState(null)   // 'scale' | 'edit' | 'template' | 'delete'

  const load = useCallback(async () => {
    try {
      const [g, m, h, t] = await Promise.all([api.getScalingGroup(id), api.getScalingGroupInstances(id), api.getScalingGroupHistory(id), api.getScalingGroupTemplates(id)])
      setGroup(g); setMembers(m); setHistory(h); setTemplates(t)
    } finally { setLoading(false) }
  }, [id])
  useEffect(() => {
    load().catch(e => toast(e.message, 'error'))
    const timer = setInterval(() => load().catch(e => { if (e.status === 404) setGroup(null) }), REFRESH)
    return () => clearInterval(timer)
  }, [load, toast])

  if (loading) return <PageLoading text="Loading scaling group" />
  if (!group) return <Box variant="h2">Scaling group not found</Box>

  const nameOf = (rows, ref) => rows?.find(r => r.id === ref)?.name || ref
  const act = async fn => { try { await fn(); await load() } catch (e) { toast(e.message, 'error') } }
  const close = () => setModal(null)
  const save = (fields, row) => async values => {
    const body = groupBody(fields, values, row)
    if (Object.keys(body).length) await api.updateScalingGroup(id, body)
    close(); await load()
  }
  const newest = templates.find(t => t.version === group.template_version)
  const ending = group.status === 'deleting'
  const rules = ruleFields({ ...things, group })
  const template = templateFields(things)
  const empty = title => <TableEmpty title={title} />

  return (
    <ContentLayout header={
      <Header variant="h1" description={group.description} actions={
        <SpaceBetween direction="horizontal" size="xs">
          <Button iconName="refresh" onClick={() => act(async () => {})} ariaLabel="Refresh scaling group" />
          <Button disabled={ending} onClick={() => setModal('edit')}>Edit</Button>
          <Button disabled={ending || !newest} onClick={() => setModal('template')}>Change template</Button>
          <Button onClick={() => setModal('delete')}>Delete</Button>
          <Button variant="primary" disabled={ending} onClick={() => setModal('scale')} data-testid="asg-scale">Scale</Button>
        </SpaceBetween>}>{group.name}</Header>}>
      <SpaceBetween size="l">
        {group.problem && <Alert type="warning" header="The group is not as it should be" data-testid="asg-problem">{group.problem}{group.retry_at ? `. Tried again at ${fmtDate(group.retry_at)}.` : ''}</Alert>}
        <Container header={<Header variant="h2">Overview</Header>}>
          <KeyValuePairs columns={4} items={[
            { label: 'Status', value: <ResourceStatus status={group.status} /> },
            { label: 'Servers', value: numbersOf(group) },
            { label: 'Limits', value: `${group.min_instances} to ${group.max_instances}` },
            { label: 'Target CPU', value: group.target_cpu_percent === null ? 'None' : `${group.target_cpu_percent}%` },
            { label: 'Between two scale-outs', value: `${group.cooldown_seconds} s` },
            { label: 'Between two scale-ins', value: `${group.scale_in_cooldown_seconds} s` },
            { label: 'Last scale-out', value: fmtDate(group.last_scale_out_at) },
            { label: 'Last scale-in', value: fmtDate(group.last_scale_in_at) },
            { label: 'Availability zones', value: group.zones?.join(', ') || 'Any' },
            { label: 'Load balancer pool', value: group.load_balancer_pool_id ? `${nameOf(things.pools, group.load_balancer_pool_id)}${group.load_balancer_port ? `, port ${group.load_balancer_port}` : ''}` : 'None' },
            ...(group.load_balancer_pool_id ? [{ label: 'Time to finish connections', value: `${group.drain_seconds} s` }] : []),
            { label: 'Id', value: group.id },
          ]} />
        </Container>
        <Tabs tabs={[
          { id: 'servers', label: `Servers (${members.length})`, content: (
            <Table variant="container" trackBy="id" items={members} empty={empty('No servers')} columnDefinitions={[
              { id: 'name', header: 'Name', cell: m => (m.server_id ? <Link href={`/servers/${m.server_id}`} onFollow={e => { e.preventDefault(); navigate(`/servers/${m.server_id}`) }}>{m.server_name}</Link> : m.server_name) },
              { id: 'status', header: 'Status', cell: m => <ResourceStatus status={m.status} /> },
              { id: 'ip', header: 'Address', cell: m => m.ip_address || '—' },
              { id: 'zone', header: 'Zone', cell: m => m.zone || '—' },
              { id: 'version', header: 'Template', cell: m => (m.template_version === group.template_version ? `${m.template_version}` : `${m.template_version} (old)`) },
              { id: 'created', header: 'Created', cell: m => fmtDate(m.created_at) },
            ]} />) },
          { id: 'history', label: 'History', content: (
            <Table variant="container" trackBy="id" items={history} empty={empty('Nothing happened yet')} columnDefinitions={[
              { id: 'time', header: 'Time', cell: h => fmtDate(h.created_at) },
              { id: 'action', header: 'Server', cell: h => WHAT[h.action] || h.action },
              { id: 'count', header: 'Servers', cell: h => `${h.instance_count_before} to ${h.instance_count_after}` },
              { id: 'cpu', header: 'Average CPU', cell: h => (h.avg_cpu_before === null ? '—' : `${Math.round(h.avg_cpu_before)}%`) },
              { id: 'reason', header: 'Reason', cell: h => h.reason || '—' },
            ]} />) },
          { id: 'templates', label: 'Template', content: (
            <Table variant="container" trackBy="version" items={templates} empty={empty('No template')} columnDefinitions={[
              { id: 'version', header: 'Version', cell: t => (t.version === group.template_version ? `${t.version} (new servers)` : t.version) },
              { id: 'image', header: 'Image', cell: t => nameOf(things.images, t.image_id) },
              { id: 'flavor', header: 'Flavor', cell: t => nameOf(things.flavors, t.flavor_id) },
              { id: 'networks', header: 'Networks', cell: t => [t.network_id, ...t.extra_network_ids].map(n => nameOf(things.networks, n)).join(', ') },
              { id: 'groups', header: 'Security groups', cell: t => t.security_group_ids.map(s => nameOf(things.securityGroups, s)).join(', ') || 'Default' },
              { id: 'key', header: 'Key pair', cell: t => t.key_name || '—' },
              { id: 'volume', header: 'Root volume', cell: t => [t.volume_size && `${t.volume_size} GB`, t.volume_type].filter(Boolean).join(', ') || 'Default' },
              { id: 'data', header: 'User data', cell: t => (t.user_data ? 'Yes' : '—') },
              { id: 'created', header: 'Created', cell: t => fmtDate(t.created_at) },
            ]} />) },
        ]} />
      </SpaceBetween>
      {modal === 'scale' && <ScaleModal group={group} onDismiss={close} onDone={() => { close(); act(async () => {}) }} />}
      {modal === 'edit' && <FieldsModal title={`Edit ${group.name}`} fields={rules} row={group} onSubmit={save(rules, group)} onDismiss={close} />}
      {modal === 'template' && <FieldsModal title="Change what new servers are made from" fields={template} row={templateRow(newest)} onSubmit={save(template, templateRow(newest))} onDismiss={close} />}
      {modal === 'delete' && <DeleteGroups groups={[group]} onDismiss={close} onDone={done => { close(); if (done) navigate('/scaling-groups') }} />}
    </ContentLayout>
  )
}
