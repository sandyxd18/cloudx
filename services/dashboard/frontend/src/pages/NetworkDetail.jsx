import { useEffect, useState, useCallback } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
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
import Badge from '@cloudscape-design/components/badge'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { ResourceStatus, BoolStatus, PageLoading, TableEmpty, fmtDate, shortId } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'
import QosPolicyModal from '../components/QosPolicyModal.jsx'
import TextSettingModal from '../components/TextSettingModal.jsx'

const SEGMENT_TYPES = [{ value: 'flat', label: 'flat' }, { value: 'vlan', label: 'vlan' }, { value: 'geneve', label: 'geneve' }]

function CreateSegmentModal({ networkId, onDismiss, onDone }) {
  const toast = useToast()
  const [type, setType] = useState(SEGMENT_TYPES[1])
  const [physical, setPhysical] = useState('')
  const [vlan, setVlan] = useState('')
  const [name, setName] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const submit = async () => {
    const body = { network: networkId, network_type: type.value }
    if (type.value !== 'geneve') {
      if (!physical.trim()) { setError('The physical network is required for flat and vlan segments.'); return }
      body.physical_network = physical.trim()
    }
    if (type.value === 'vlan') {
      const id = Number(vlan)
      if (!Number.isInteger(id) || id < 1 || id > 4094) { setError('The VLAN id must be a whole number from 1 to 4094.'); return }
      body.segmentation_id = id
    }
    if (name.trim()) body.name = name.trim()
    setLoading(true); setError('')
    try {
      await api.createSegment(body)
      toast('Segment created', 'success')
      onDone(); onDismiss()
    } catch (e) { setError(e.message) } finally { setLoading(false) }
  }

  return (
    <Modal
      visible
      onDismiss={onDismiss}
      header="Create segment"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss}>Cancel</Button>
            <Button variant="primary" loading={loading} onClick={submit} data-testid="segment-create-submit">Create segment</Button>
          </SpaceBetween>
        </Box>
      }
    >
      <Form>
        <SpaceBetween size="m">
          {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
          <FormField label="Type" description="flat and vlan get an OVN localnet port; geneve is recorded only.">
            <Select selectedOption={type} onChange={({ detail }) => setType(detail.selectedOption)} options={SEGMENT_TYPES} controlId="segment-type" />
          </FormField>
          {type.value !== 'geneve' && (
            <FormField label="Physical network">
              <Input value={physical} onChange={({ detail }) => setPhysical(detail.value)} placeholder="physnet1" data-testid="segment-physical" />
            </FormField>
          )}
          {type.value === 'vlan' && (
            <FormField label="VLAN id">
              <Input type="number" inputMode="numeric" value={vlan} onChange={({ detail }) => setVlan(detail.value)} placeholder="100" data-testid="segment-vlan" />
            </FormField>
          )}
          <FormField label="Name" description="Optional.">
            <Input value={name} onChange={({ detail }) => setName(detail.value)} />
          </FormField>
        </SpaceBetween>
      </Form>
    </Modal>
  )
}

export default function NetworkDetail() {
  const { id } = useParams()
  const navigate = useNavigate()
  const toast = useToast()
  const [network, setNetwork] = useState(null)
  const [subnets, setSubnets] = useState([])
  const [ports, setPorts]     = useState([])
  const [policies, setPolicies] = useState([])
  const [segments, setSegments] = useState(null)   // null: the caller may not list segments (admin only)
  const [selectedPort, setSelectedPort] = useState([])
  const [qosPort, setQosPort] = useState(null)
  const [qosNetwork, setQosNetwork] = useState(false)
  const [dnsPort, setDnsPort] = useState(null)
  const [dnsNetwork, setDnsNetwork] = useState(false)
  const [segmentOpen, setSegmentOpen] = useState(false)
  const [selectedSegment, setSelectedSegment] = useState([])
  const [segmentDelete, setSegmentDelete] = useState(false)
  const [segmentDeleting, setSegmentDeleting] = useState(false)
  const [activeTab, setActiveTab] = useState('details')   // kept here: an action reloads the page and would reset the tabs
  const [liveServerIds, setLiveServerIds] = useState(new Set())
  const [loading, setLoading] = useState(true)

  const load = useCallback(async () => {
    setLoading(true)
    const [net, subs, prts, srvs, qos, segs] = await Promise.allSettled([
      api.getNetwork(id),
      api.getSubnets(),
      api.getPorts(),
      api.getServers(),
      api.getQosPolicies(),
      api.getSegments(id),
    ])
    setPolicies(qos.status === 'fulfilled' ? (qos.value?.policies || []) : [])
    setSegments(segs.status === 'fulfilled' ? (segs.value?.segments || []) : null)
    if (net.status === 'fulfilled') setNetwork(net.value)
    else toast('Failed to load network', 'error')
    if (subs.status === 'fulfilled') setSubnets((subs.value?.items || []).filter(s => s.network_id === id))
    if (prts.status === 'fulfilled') setPorts((prts.value?.items || []).filter(p => p.network_id === id))
    if (srvs.status === 'fulfilled') {
      // Live server ids — ports referencing a deleted instance are rendered
      // as non-clickable "Deleted instance" instead of a dead detail link.
      setLiveServerIds(new Set((srvs.value?.items || []).map(s => s.id)))
    }
    setLoading(false)
  }, [id, toast])

  useEffect(() => { load() }, [load])

  if (loading) return <PageLoading text="Loading network" />
  if (!network) return <Alert type="error" header="Network not found">The requested network does not exist or is not visible in this project.</Alert>

  const isExternal = !!(network.external || network['router:external'] === 'External')
  const attachedPorts = ports.filter(p => !!p.device_id)

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          description={network.id}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button iconName="refresh" onClick={load} ariaLabel="Refresh" />
              <Button onClick={() => navigate('/networks')}>Back to networks</Button>
            </SpaceBetween>
          }
        >
          {network.name}
        </Header>
      }
    >
      <SpaceBetween size="l">
        <Container header={<Header variant="h2">Network summary</Header>}>
          <KeyValuePairs
            columns={4}
            items={[
              { label: 'Status', value: <ResourceStatus status={network.status || 'active'} /> },
              { label: 'External', value: isExternal ? <Badge color="severity-medium">External</Badge> : 'No' },
              { label: 'Shared', value: <BoolStatus value={!!network.shared} /> },
              { label: 'Subnets', value: subnets.length },
            ]}
          />
        </Container>

        <Tabs
          activeTabId={activeTab}
          onChange={({ detail }) => setActiveTab(detail.activeTabId)}
          tabs={[
            {
              id: 'details',
              label: 'Details',
              content: (
                <Container header={<Header variant="h2" actions={
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button onClick={() => setDnsNetwork(true)} data-testid="network-dns-btn">Set DNS domain</Button>
                    <Button onClick={() => setQosNetwork(true)} data-testid="network-qos-btn">Set QoS policy</Button>
                  </SpaceBetween>
                }>Network details</Header>}>
                  <KeyValuePairs
                    columns={3}
                    items={[
                      { label: 'Network ID', value: network.id },
                      { label: 'Name', value: network.name },
                      { label: 'Admin state', value: <BoolStatus value={network.admin_state_up !== false} trueText="UP" falseText="DOWN" /> },
                      { label: 'Network type', value: network.network_type || (isExternal ? 'flat' : 'geneve') },
                      { label: 'Physical network', value: network.physical_network || (isExternal ? 'physnet1' : '—') },
                      { label: 'Segmentation ID', value: network.segmentation_id ?? '—' },
                      { label: 'MTU', value: network.mtu ?? '—' },
                      { label: 'QoS policy', value: policies.find(q => q.id === network.qos_policy_id)?.name || '—' },
                      { label: 'Project', value: network.project_id || '—' },
                      { label: 'Created', value: fmtDate(network.created_at) },
                      { label: 'DNS domain', value: network.dns_domain || '—' },
                      { label: 'OVN logical switch', value: network.ovn_switch_name || '—' },
                      { label: 'Availability zone', value: network.availability_zone || 'default' },
                    ]}
                  />
                </Container>
              ),
            },
            {
              id: 'subnets',
              label: `Subnets (${subnets.length})`,
              content: (
                <Table
                  variant="container"
                  header={
                    <Header
                      variant="h2"
                      counter={`(${subnets.length})`}
                      actions={<Button variant="primary" onClick={() => navigate(`/subnets/create?network=${id}`)}>Create subnet</Button>}
                    >
                      Subnets
                    </Header>
                  }
                  items={subnets}
                  trackBy="id"
                  columnDefinitions={[
                    { id: 'name', header: 'Name', cell: s => s.name, isRowHeader: true },
                    { id: 'cidr', header: 'CIDR', cell: s => s.cidr },
                    { id: 'version', header: 'IP version', cell: s => `IPv${s.ip_version || 4}` },
                    { id: 'gateway', header: 'Gateway', cell: s => s.gateway_ip || s.gateway || '—' },
                    { id: 'dhcp', header: 'DHCP', cell: s => <BoolStatus value={s.enable_dhcp !== false} trueText="Enabled" falseText="Disabled" /> },
                    { id: 'pool', header: 'Allocation pool', cell: s => (s.allocation_pools || '').replace('-', ' – ') || '—' },
                    { id: 'dns', header: 'DNS servers', cell: s => (s.dns_nameservers || []).join(', ') || '—' },
                  ]}
                  empty={<TableEmpty title="No subnets" description="Add a subnet to allocate IP addresses on this network." />}
                />
              ),
            },
            {
              id: 'ports',
              label: `Ports (${ports.length})`,
              content: (
                <Table
                  variant="container"
                  header={
                    <Header
                      variant="h2"
                      counter={`(${ports.length})`}
                      description={`${attachedPorts.length} port(s) bound to a device`}
                      actions={
                        <SpaceBetween direction="horizontal" size="xs">
                          <Button disabled={selectedPort.length !== 1} onClick={() => setDnsPort(selectedPort[0])} data-testid="port-dns-btn">Set DNS name</Button>
                          <Button disabled={selectedPort.length !== 1} onClick={() => setQosPort(selectedPort[0])} data-testid="port-qos-btn">Set QoS policy</Button>
                        </SpaceBetween>
                      }
                    >
                      Ports
                    </Header>
                  }
                  selectionType="single"
                  selectedItems={selectedPort}
                  onSelectionChange={({ detail }) => setSelectedPort(detail.selectedItems)}
                  items={ports}
                  trackBy="id"
                  columnDefinitions={[
                    { id: 'id', header: 'Port ID', cell: p => shortId(p.id, 16), isRowHeader: true },
                    { id: 'mac', header: 'MAC address', cell: p => p.mac_address || '—' },
                    { id: 'ip', header: 'Fixed IP', cell: p => p.ip_address || '—' },
                    { id: 'status', header: 'Status', cell: p => <ResourceStatus status={p.status || 'down'} /> },
                    {
                      id: 'device',
                      header: 'Attached device',
                      cell: p => {
                        if (!p.device_id) return 'Unbound'
                        if (p.device_owner?.startsWith('object-store:') || p.device_owner === 'object-store:bucket') {
                          return <Box fontWeight="bold">Bucket: {p.device_id}</Box>
                        }
                        if (p.device_owner?.startsWith('network:')) {
                          return <Box color="text-body-secondary">{p.device_owner}</Box>
                        }
                        if (liveServerIds.has(p.device_id)) {
                          return <Link href={`/servers/${p.device_id}`} onFollow={(e) => { e.preventDefault(); navigate(`/servers/${p.device_id}`) }}>{shortId(p.device_id, 12)}</Link>
                        }
                        if (p.device_owner?.startsWith('compute:') || p.device_owner === 'compute:instance' ) {
                          return <Box variant="small" color="text-body-secondary">Deleted instance ({shortId(p.device_id, 8)})</Box>
                        }
                        return <Box fontWeight="bold">{shortId(p.device_id, 12)}</Box>
                      },
                    },
                    { id: 'owner', header: 'Device owner', cell: p => p.device_owner || '—' },
                    { id: 'dns', header: 'DNS name', cell: p => p.dns_name || '—' },
                    { id: 'qos', header: 'QoS policy', cell: p => policies.find(q => q.id === p.qos_policy_id)?.name || (p.qos_max_kbps ? `${p.qos_max_kbps} kbps` : '—') },
                  ]}
                  empty={<TableEmpty title="No ports" description="No ports have been created on this network yet." />}
                />
              ),
            },
            {
              id: 'segments',
              label: segments ? `Segments (${segments.length})` : 'Segments',
              content: segments === null ? (
                <Alert type="info" header="Segments are listed for administrators">Ask an administrator to manage the physical and VLAN segments of this network.</Alert>
              ) : (
                <Table
                  variant="container"
                  header={
                    <Header
                      variant="h2"
                      counter={`(${segments.length})`}
                      actions={
                        <SpaceBetween direction="horizontal" size="xs">
                          <Button disabled={selectedSegment.length !== 1} onClick={() => setSegmentDelete(true)} data-testid="segment-delete-btn">Delete</Button>
                          <Button variant="primary" onClick={() => setSegmentOpen(true)} data-testid="segment-create-btn">Create segment</Button>
                        </SpaceBetween>
                      }
                    >
                      Segments
                    </Header>
                  }
                  selectionType="single"
                  selectedItems={selectedSegment}
                  onSelectionChange={({ detail }) => setSelectedSegment(detail.selectedItems)}
                  items={segments}
                  trackBy="id"
                  columnDefinitions={[
                    { id: 'name', header: 'Name', cell: s => s.name || shortId(s.id, 12), isRowHeader: true },
                    { id: 'type', header: 'Type', cell: s => s.network_type },
                    { id: 'physical', header: 'Physical network', cell: s => s.physical_network || '—' },
                    { id: 'vlan', header: 'VLAN id', cell: s => s.segmentation_id ?? '—' },
                  ]}
                  empty={<TableEmpty title="No segments" description="A flat or VLAN segment connects this network to a physical network." />}
                />
              ),
            },
          ]}
        />
      </SpaceBetween>
      {qosPort && (
        <QosPolicyModal
          title={`QoS policy — port ${shortId(qosPort.id, 12)}`}
          current={qosPort.qos_policy_id}
          policies={policies}
          description="Its bandwidth limits and DSCP marking are enforced by OVN on this port."
          save={policyId => api.updatePort(qosPort.id, { qos_policy_id: policyId })}
          onDismiss={() => setQosPort(null)}
          onDone={() => { setSelectedPort([]); load() }}
        />
      )}
      {qosNetwork && (
        <QosPolicyModal
          title={`QoS policy — network ${network.name}`}
          current={network.qos_policy_id}
          policies={policies}
          description="Every port of this network without a policy of its own takes it. The ports of the network service (DHCP, router) are left out."
          save={policyId => api.updateNetwork(network.id, { qos_policy_id: policyId })}
          onDismiss={() => setQosNetwork(false)}
          onDone={load}
        />
      )}
      {dnsPort && (
        <TextSettingModal
          title={`DNS name — port ${shortId(dnsPort.id, 12)}`}
          label="DNS name"
          current={dnsPort.dns_name}
          placeholder="web"
          description="A host name without dots, known to the machines on this network. When the network has a DNS domain, it is also registered in a DNS zone of the port's project. Leave empty to remove."
          save={name => api.updatePort(dnsPort.id, { dns_name: name })}
          onDismiss={() => setDnsPort(null)}
          onDone={() => { setSelectedPort([]); load() }}
        />
      )}
      {dnsNetwork && (
        <TextSettingModal
          title={`DNS domain — network ${network.name}`}
          label="DNS domain"
          current={network.dns_domain}
          placeholder="example.com"
          description="New servers on this network and ports with a DNS name are registered under this domain, in a DNS zone of their own project. Leave empty to remove."
          save={domain => api.updateNetwork(network.id, { dns_domain: domain })}
          onDismiss={() => setDnsNetwork(false)}
          onDone={load}
        />
      )}
      {segmentOpen && <CreateSegmentModal networkId={id} onDismiss={() => setSegmentOpen(false)} onDone={load} />}
      {segmentDelete && (
        <DeleteModal
          visible
          itemCount={1}
          itemName={selectedSegment[0]?.name || shortId(selectedSegment[0]?.id, 12)}
          title="Delete Segment"
          loading={segmentDeleting}
          onDismiss={() => setSegmentDelete(false)}
          onConfirm={async () => {
            setSegmentDeleting(true)
            try { await api.deleteSegment(selectedSegment[0].id); setSelectedSegment([]); load() } catch (e) { toast(e.message, 'error') }
            setSegmentDeleting(false); setSegmentDelete(false)
          }}
        />
      )}
    </ContentLayout>
  )
}
