import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Container from '@cloudscape-design/components/container'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Wizard from '@cloudscape-design/components/wizard'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { TableEmpty } from '../components/common.jsx'
import { FieldList } from '../components/Fields.jsx'
import { TOPOLOGIES, addressOf, algorithms, bodyOf, certificateFields, createAll, initial, keep, missing, monitors, protocols } from '../utils/loadBalancers.js'

const AUTOMATIC = { value: '', label: 'Two nodes when possible' }
const NO_FLOATING_IP = { value: '', label: 'None' }

export default function LoadBalancerCreatePage() {
  const navigate = useNavigate()
  const toast = useToast()
  const [activeStepIndex, setActiveStepIndex] = useState(0)

  // Step 1: Load Balancer
  const [name, setName] = useState('')
  const [lbType, setLbType] = useState({ label: 'Network Load Balancer (L4)', value: 'NLB' })
  const [networks, setNetworks] = useState([])
  const [selectedNetwork, setSelectedNetwork] = useState(null)
  const [topology, setTopology] = useState(AUTOMATIC)
  const [external, setExternal] = useState([])
  const [floating, setFloating] = useState(NO_FLOATING_IP)

  // Step 2: Listener
  const [listenerName, setListenerName] = useState('')
  const [listenerPort, setListenerPort] = useState('80')
  const [listenerProtocol, setListenerProtocol] = useState(protocols('NLB')[0])

  const [containers, setContainers] = useState([])
  const certificate = certificateFields({ containers })
  const [certificateValues, setCertificateValues] = useState(() => initial(certificate))

  // Step 3: Pool
  const [poolName, setPoolName] = useState('')
  const [poolAlgorithm, setPoolAlgorithm] = useState(algorithms('NLB')[0])
  const [instances, setInstances] = useState([])
  const [selectedInstances, setSelectedInstances] = useState([])
  const [memberPort, setMemberPort] = useState('80')

  // Step 4: Health Monitor
  const [healthType, setHealthType] = useState(monitors('NLB', 'TCP')[0])
  const [healthDelay, setHealthDelay] = useState('5')
  const [healthTimeout, setHealthTimeout] = useState('5')
  const [healthMaxRetries, setHealthMaxRetries] = useState('3')
  const [healthPath, setHealthPath] = useState('/')

  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    api.getNetworks().then(r => {
      const allNets = r?.items || []
      const tenantNets = allNets.filter(n => !n.external && n['router:external'] !== 'External')
      setNetworks(tenantNets)
      setExternal(allNets.filter(n => !tenantNets.includes(n)))
      if (tenantNets.length) {
        setSelectedNetwork({ label: tenantNets[0].name, value: tenantNets[0].id })
      }
    }).catch(() => {})

    api.getServers().then(r => {
      const srvs = r?.items || []
      setInstances(srvs)
    }).catch(() => {})

    api.getSecretContainers().then(r => setContainers(Array.isArray(r) ? r : r?.containers || r?.items || [])).catch(() => {})
  }, [])

  const asksPath = ['HTTP', 'HTTPS'].includes(healthType.value)

  const submit = async () => {
    if (!name.trim()) { setError('Load balancer name is required.'); return }
    if (!selectedNetwork) { setError('VIP network is required.'); return }
    if (!selectedInstances.length) { setError('Select at least one instance for the load balancer pool.'); return }

    const without = selectedInstances.filter(i => !addressOf(i))
    if (without.length) { setError(`These instances have no address yet: ${without.map(i => i.name).join(', ')}.`); return }

    const https = listenerProtocol.value === 'HTTPS'
    const lacks = https ? missing(certificate, certificateValues) : []
    if (lacks.length) { setError(`The certificate of the listener needs: ${lacks.join(', ')}.`); return }

    setLoading(true)
    setError('')
    const port = parseInt(memberPort, 10) || 80
    try {
      const lb = await createAll(api, {
        lb: {
          name: name.trim(), lb_type: lbType.value, vip_network_id: selectedNetwork.value,
          ...(lbType.value === 'ALB' && topology.value ? { topology: topology.value } : {}),
          ...(floating.value ? { floating_network: floating.value } : {}),
        },
        certificate: https ? bodyOf(certificate, certificateValues) : undefined,
        listener: {
          name: listenerName.trim() || `${name.trim()}-listener`,
          protocol: listenerProtocol.value,
          protocol_port: parseInt(listenerPort, 10) || 80,
        },
        pool: {
          name: poolName.trim() || `${name.trim()}-pool`,
          lb_algorithm: poolAlgorithm.value,
          protocol_port: port,
          members: selectedInstances.map(i => ({ name: i.name, address: addressOf(i), instance_id: i.id, protocol_port: port })),
        },
        monitor: {
          type: healthType.value,
          delay: parseInt(healthDelay, 10) || 5,
          timeout: parseInt(healthTimeout, 10) || 5,
          max_retries: parseInt(healthMaxRetries, 10) || 3,
          url_path: asksPath ? (healthPath.trim() || '/') : undefined,
        },
      })
      toast('Load balancer created', 'success')
      navigate(`/load-balancers/${lb.id}`)
    } catch (e) {
      setError(e.message)
    } finally {
      setLoading(false)
    }
  }

  const typeOptions = [
    { label: 'Network Load Balancer (L4)', value: 'NLB' },
    { label: 'Application Load Balancer (L7)', value: 'ALB' },
  ]

  const choose = (type, protocol) => {   // what the new type or protocol cannot do falls back to its default
    const next = keep(protocols(type.value), protocol)
    setLbType(type)
    setListenerProtocol(next)
    setPoolAlgorithm(a => keep(algorithms(type.value), a))
    setHealthType(h => keep(monitors(type.value, next.value), h))
  }

  return (
    <Wizard
      i18nStrings={{
        stepNumberLabel: stepNumber => `Step ${stepNumber}`,
        collapsedStepsLabel: (stepNumber, stepsCount) => `Step ${stepNumber} of ${stepsCount}`,
        skipToButtonLabel: (step, stepNumber) => `Skip to ${step.title}`,
        cancelButton: 'Cancel',
        previousButton: 'Previous',
        nextButton: 'Next',
        submitButton: 'Create load balancer',
        optional: 'optional',
      }}
      activeStepIndex={activeStepIndex}
      onNavigate={({ detail }) => {
        setError('')
        setActiveStepIndex(detail.requestedStepIndex)
      }}
      onCancel={() => navigate('/load-balancers')}
      onSubmit={submit}
      isLoadingNextStep={loading}
      steps={[
        {
          title: 'Load balancer details',
          description: 'Step 1: Specify basic load balancer information and network',
          content: (
            <Container header={<Header variant="h2">Basic settings</Header>}>
              <SpaceBetween size="l">
                {error && <Alert type="error">{error}</Alert>}
                <FormField label="Load balancer name" description="Unique identifier for the load balancer instance.">
                  <Input
                    value={name}
                    onChange={({ detail }) => setName(detail.value)}
                    placeholder="my-lb"
                    controlId="lb-name"
                    autoFocus
                  />
                </FormField>
                <FormField label="Load balancer type" description="NLB uses OVN native L4 forwarding, ALB uses HAProxy L7.">
                  <Select
                    selectedOption={lbType}
                    onChange={({ detail }) => choose(detail.selectedOption)}
                    options={typeOptions}
                    controlId="lb-type"
                  />
                </FormField>
                <FormField label="VIP network" description="Tenant network to allocate the Virtual IP (VIP).">
                  <Select
                    selectedOption={selectedNetwork}
                    onChange={({ detail }) => setSelectedNetwork(detail.selectedOption)}
                    options={networks.map(n => ({ label: n.name, value: n.id }))}
                    placeholder="Select tenant network"
                    empty="No tenant networks available"
                    controlId="lb-vip-net"
                  />
                </FormField>
                <FormField label="Floating IP" description="An address from this external network, for clients outside.">
                  <Select
                    selectedOption={floating}
                    onChange={({ detail }) => setFloating(detail.selectedOption)}
                    options={[NO_FLOATING_IP, ...external.map(n => ({ label: n.name, value: n.id }))]}
                    controlId="lb-floating-net"
                  />
                </FormField>
                {lbType.value === 'ALB' && (
                  <FormField label="Topology" description="On two nodes the standby takes over in 3 to 4 seconds. That takes two more addresses of the network.">
                    <Select
                      selectedOption={topology}
                      onChange={({ detail }) => setTopology(detail.selectedOption)}
                      options={[AUTOMATIC, ...TOPOLOGIES]}
                      controlId="lb-topology"
                    />
                  </FormField>
                )}
              </SpaceBetween>
            </Container>
          ),
        },
        {
          title: 'Listener details',
          description: 'Step 2: Configure frontend listener protocol and port',
          content: (
            <Container header={<Header variant="h2">Listener settings</Header>}>
              <SpaceBetween size="l">
                <FormField label="Listener name" description="Optional — defaults to LB name + -listener.">
                  <Input
                    value={listenerName}
                    onChange={({ detail }) => setListenerName(detail.value)}
                    placeholder={name ? `${name}-listener` : 'my-lb-listener'}
                    controlId="lb-listener-name"
                  />
                </FormField>
                <FormField label="Frontend protocol">
                  <Select
                    selectedOption={listenerProtocol}
                    onChange={({ detail }) => choose(lbType, detail.selectedOption)}
                    options={protocols(lbType.value)}
                    controlId="lb-listener-protocol"
                  />
                </FormField>
                <FormField label="Port" description="Port number the load balancer listens on.">
                  <Input
                    value={listenerPort}
                    onChange={({ detail }) => setListenerPort(detail.value)}
                    type="number"
                    placeholder="80"
                    controlId="lb-listener-port"
                  />
                </FormField>
                {listenerProtocol.value === 'HTTPS' && <FieldList fields={certificate} values={certificateValues} onChange={setCertificateValues} />}
              </SpaceBetween>
            </Container>
          ),
        },
        {
          title: 'Pool details',
          description: 'Step 3: Define backend server pool and target instances',
          content: (
            <Container header={<Header variant="h2">Pool settings</Header>}>
              <SpaceBetween size="l">
                {error && <Alert type="error">{error}</Alert>}
                <FormField label="Pool name" description="Optional — defaults to LB name + -pool.">
                  <Input
                    value={poolName}
                    onChange={({ detail }) => setPoolName(detail.value)}
                    placeholder={name ? `${name}-pool` : 'my-lb-pool'}
                    controlId="lb-pool-name"
                  />
                </FormField>
                <FormField label="Algorithm" description="Traffic distribution method across pool members.">
                  <Select
                    selectedOption={poolAlgorithm}
                    onChange={({ detail }) => setPoolAlgorithm(detail.selectedOption)}
                    options={algorithms(lbType.value)}
                    controlId="lb-pool-algo"
                  />
                </FormField>
                <FormField label="Member port" description="Target port running on backend instances.">
                  <Input
                    value={memberPort}
                    onChange={({ detail }) => setMemberPort(detail.value)}
                    type="number"
                    placeholder="80"
                    controlId="lb-member-port"
                  />
                </FormField>
                <Table
                  variant="embedded"
                  header={<Header variant="h3" description="Select instance(s) to add as members to this load balancer pool.">Target instances</Header>}
                  selectionType="multi"
                  ariaLabels={{ selectionGroupLabel: 'Target instances', allItemsSelectionLabel: () => 'All instances', itemSelectionLabel: (_, item) => item.name }}
                  selectedItems={selectedInstances}
                  onSelectionChange={({ detail }) => setSelectedInstances(detail.selectedItems)}
                  trackBy="id"
                  columnDefinitions={[
                    { id: 'name', header: 'Instance Name', cell: item => <Box fontWeight="bold">{item.name}</Box> },
                    { id: 'ip', header: 'IP Address', cell: item => addressOf(item) || '-' },
                    { id: 'status', header: 'Status', cell: item => item.status || 'ACTIVE' },
                  ]}
                  items={instances}
                  empty={<TableEmpty title="No active instances" description="Launch instances first to add them to the pool." />}
                />
              </SpaceBetween>
            </Container>
          ),
        },
        {
          title: 'Monitor details',
          description: 'Step 4: Configure health check probe parameters',
          content: (
            <Container header={<Header variant="h2">Health monitor settings</Header>}>
              <SpaceBetween size="l">
                {error && <Alert type="error">{error}</Alert>}
                <FormField label="Health monitor type">
                  <Select
                    selectedOption={healthType}
                    onChange={({ detail }) => setHealthType(detail.selectedOption)}
                    options={monitors(lbType.value, listenerProtocol.value)}
                    controlId="lb-health-type"
                  />
                </FormField>
                <FormField label="Delay (seconds)" description="Interval between health check probes.">
                  <Input
                    value={healthDelay}
                    onChange={({ detail }) => setHealthDelay(detail.value)}
                    type="number"
                    placeholder="5"
                    controlId="lb-health-delay"
                  />
                </FormField>
                <FormField label="Timeout (seconds)" description="Maximum time allowed for probe response.">
                  <Input
                    value={healthTimeout}
                    onChange={({ detail }) => setHealthTimeout(detail.value)}
                    type="number"
                    placeholder="5"
                    controlId="lb-health-timeout"
                  />
                </FormField>
                <FormField label="Max retries" description="Consecutive failed probes before marking member down.">
                  <Input
                    value={healthMaxRetries}
                    onChange={({ detail }) => setHealthMaxRetries(detail.value)}
                    type="number"
                    placeholder="3"
                    controlId="lb-health-retries"
                  />
                </FormField>
                {asksPath && (
                  <FormField label="HTTP URL path" description="Path requested during HTTP health check.">
                    <Input
                      value={healthPath}
                      onChange={({ detail }) => setHealthPath(detail.value)}
                      placeholder="/"
                      controlId="lb-health-path"
                    />
                  </FormField>
                )}
              </SpaceBetween>
            </Container>
          ),
        },
      ]}
    />
  )
}
