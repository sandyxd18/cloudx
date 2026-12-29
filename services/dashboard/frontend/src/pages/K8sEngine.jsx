import { useEffect, useState, useCallback } from 'react'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Checkbox from '@cloudscape-design/components/checkbox'
import ContentLayout from '@cloudscape-design/components/content-layout'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Modal from '@cloudscape-design/components/modal'
import Select from '@cloudscape-design/components/select'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import Tabs from '@cloudscape-design/components/tabs'
import TextFilter from '@cloudscape-design/components/text-filter'
import Textarea from '@cloudscape-design/components/textarea'
import { clusterBody, clusterProblem, scaleProblem, scaleSteps, servicePorts, upgradeChoices } from '../utils/clusters.js'
import { imageOptions } from '../utils/images.js'
import { api } from '../api.js'
import { useToast } from '../context.jsx'
import { ResourceStatus, TableEmpty, TableNoMatch, counterText } from '../components/common.jsx'
import DeleteModal from '../components/DeleteModal.jsx'

const MASTERS = [
  { value: '1', label: '1 master', description: 'The cluster cannot be changed while its master is away' },
  { value: '3', label: '3 masters', description: 'One of them can fail' },
]
const NO_ADDRESS = { value: '', label: 'None' }
const NEW_CLUSTER = { name: '', template: null, network: null, worker_count: '2', master_count: MASTERS[0], floating_network: null, auto: false, min_workers: '1', max_workers: '5' }

function Autoscaler({ form, change }) {
  return (
    <SpaceBetween size="m">
      <Checkbox checked={form.auto} onChange={({ detail }) => change({ auto: detail.checked })}
        description="One more when pods have no room for 30 seconds, one fewer when a worker is hardly used for 10 minutes and its pods fit on the others">
        Let the number of workers follow the pods
      </Checkbox>
      {form.auto && (
        <SpaceBetween direction="horizontal" size="m">
          <FormField label="Minimum">
            <Input type="number" value={form.min_workers} onChange={({ detail }) => change({ min_workers: detail.value })} />
          </FormField>
          <FormField label="Maximum">
            <Input type="number" value={form.max_workers} onChange={({ detail }) => change({ max_workers: detail.value })} />
          </FormField>
        </SpaceBetween>
      )}
    </SpaceBetween>
  )
}

export default function K8sEnginePage() {
  const toast = useToast()
  const [activeTab, setActiveTab] = useState('clusters')

  // Clusters state
  const [clusters, setClusters] = useState([])
  const [loadingClusters, setLoadingClusters] = useState(true)
  const [clusterFilter, setClusterFilter] = useState('')
  const [selectedClusters, setSelectedClusters] = useState([])
  const [showCreateCluster, setShowCreateCluster] = useState(false)
  const [showScaleModal, setShowScaleModal] = useState(null)
  const [scaleForm, setScaleForm] = useState(null)
  const [scaleError, setScaleError] = useState('')
  const [scaling, setScaling] = useState(false)
  const [deleteClusterModal, setDeleteClusterModal] = useState(false)
  const [deletingCluster, setDeletingCluster] = useState(false)
  const [dropVolumes, setDropVolumes] = useState(false)

  // Kubeconfig modal state
  const [kubeconfigModal, setKubeconfigModal] = useState(null)
  const [kubeconfigText, setKubeconfigText] = useState('')
  const [loadingKubeconfig, setLoadingKubeconfig] = useState(false)

  // Nodes, Services and Volumes modal state
  const [nodesOf, setNodesOf] = useState(null)
  const [servicesOf, setServicesOf] = useState(null)
  const [volumesOf, setVolumesOf] = useState(null)
  const [parts, setParts] = useState(null)

  useEffect(() => {
    const cluster = nodesOf || servicesOf || volumesOf
    if (!cluster) return undefined
    let open = true
    const get = nodesOf ? api.getK8sNodes : servicesOf ? api.getK8sServices : api.getK8sVolumes
    const load = () => get(cluster.id).then(r => open && setParts(r)).catch(e => open && toast(e.message, 'error'))
    load()
    const timer = setInterval(load, 10000)
    return () => { open = false; clearInterval(timer); setParts(null) }
  }, [nodesOf, servicesOf, volumesOf, toast])

  // Templates state
  const [templates, setTemplates] = useState([])
  const [loadingTemplates, setLoadingTemplates] = useState(true)
  const [templateFilter, setTemplateFilter] = useState('')
  const [selectedTemplates, setSelectedTemplates] = useState([])
  const [showCreateTemplate, setShowCreateTemplate] = useState(false)
  const [deleteTemplateModal, setDeleteTemplateModal] = useState(false)
  const [deletingTemplate, setDeletingTemplate] = useState(false)

  // Auxiliary data for dropdowns
  const [images, setImages] = useState([])
  const [flavors, setFlavors] = useState([])
  const [networks, setNetworks] = useState([])
  const [externals, setExternals] = useState([])

  // Upgrade of a cluster, or replacement of one of its nodes: { cluster, node }
  const [roll, setRoll] = useState(null)
  const [rollTemplate, setRollTemplate] = useState(null)
  const [rollLocal, setRollLocal] = useState(false)
  const [rolling, setRolling] = useState(false)
  const [rollError, setRollError] = useState('')

  const openRoll = (cluster, node) => {
    setRoll({ cluster, node }); setRollTemplate(null); setRollLocal(false); setRollError(''); setNodesOf(null)
  }

  const handleRoll = async () => {
    setRolling(true); setRollError('')
    try {
      if (roll.node) await api.replaceK8sNode(roll.cluster.id, roll.node.id, { delete_local_volumes: rollLocal })
      else await api.upgradeK8sCluster(roll.cluster.id, { template_id: rollTemplate.value, delete_local_volumes: rollLocal })
      toast(roll.node ? `Node ${roll.node.name} is being replaced` : `Upgrade of ${roll.cluster.name} started`, 'success')
      setRoll(null)
      loadClusters()
    } catch (e) {
      setRollError(e.message)
    } finally {
      setRolling(false)
    }
  }

  // Create Cluster form
  const [clusterForm, setClusterForm] = useState(NEW_CLUSTER)
  const [creatingCluster, setCreatingCluster] = useState(false)
  const [clusterError, setClusterError] = useState('')

  // Create Template form
  const [tplForm, setTplForm] = useState({
    name: '',
    image: null,
    k8s_version: '',
    master_flavor: null,
    worker_flavor: null,
    network_driver: 'ovn',
    volume_driver: 'cloudx-csi',
  })
  const [creatingTemplate, setCreatingTemplate] = useState(false)
  const [tplError, setTplError] = useState('')

  const loadClusters = useCallback(() => {
    setLoadingClusters(true)
    api.getK8sClusters()
      .then(r => setClusters(r?.items || r?.clusters || (Array.isArray(r) ? r : [])))
      .catch(e => toast(e.message, 'error'))
      .finally(() => setLoadingClusters(false))
  }, [toast])

  const loadTemplates = useCallback(() => {
    setLoadingTemplates(true)
    api.getK8sTemplates()
      .then(r => setTemplates(r?.items || r?.cluster_templates || (Array.isArray(r) ? r : [])))
      .catch(e => toast(e.message, 'error'))
      .finally(() => setLoadingTemplates(false))
  }, [toast])

  const loadAux = useCallback(() => {
    Promise.allSettled([
      api.getImages(),
      api.getFlavors(),
      api.getNetworks(),
    ]).then(([im, fl, nw]) => {
      if (im.status === 'fulfilled') setImages(im.value?.items || [])
      if (fl.status === 'fulfilled') setFlavors(fl.value?.items || [])
      if (nw.status === 'fulfilled') {
        const all = nw.value?.items || []
        setNetworks(all.filter(n => n['router:external'] !== 'External'))
        setExternals(all.filter(n => n['router:external'] === 'External'))
      }
    })
  }, [])

  useEffect(() => {
    loadClusters()
    loadTemplates()
    loadAux()
  }, [loadClusters, loadTemplates, loadAux])

  const handleCreateCluster = async () => {
    const problem = clusterProblem(clusterForm)
    if (problem) {
      setClusterError(problem)
      return
    }
    setCreatingCluster(true); setClusterError('')
    try {
      await api.createK8sCluster(clusterBody(clusterForm))
      toast('Kubernetes cluster creation started', 'success')
      setShowCreateCluster(false)
      setClusterForm(NEW_CLUSTER)
      loadClusters()
    } catch (e) {
      setClusterError(e.message)
    } finally {
      setCreatingCluster(false)
    }
  }

  const handleCreateTemplate = async () => {
    if (!tplForm.name.trim() || !tplForm.image || !tplForm.master_flavor || !tplForm.worker_flavor) {
      setTplError('Name, OS Image, Master Flavor, and Worker Flavor are required.')
      return
    }
    setCreatingTemplate(true); setTplError('')
    try {
      await api.createK8sTemplate({
        name: tplForm.name.trim(),
        image_id: tplForm.image.value,
        k8s_version: tplForm.k8s_version.trim() || null,
        master_flavor: tplForm.master_flavor.value,
        worker_flavor: tplForm.worker_flavor.value,
        network_driver: tplForm.network_driver.trim() || 'ovn',
        volume_driver: tplForm.volume_driver.trim() || 'cloudx-csi',
      })
      toast('Cluster template created successfully', 'success')
      setShowCreateTemplate(false)
      setTplForm({
        name: '',
        image: null,
        k8s_version: '',
        master_flavor: null,
        worker_flavor: null,
        network_driver: 'ovn',
        volume_driver: 'cloudx-csi',
      })
      loadTemplates()
    } catch (e) {
      setTplError(e.message)
    } finally {
      setCreatingTemplate(false)
    }
  }

  const handleScaleCluster = async () => {
    if (!showScaleModal) return
    const problem = scaleProblem(showScaleModal, scaleForm)
    if (problem) {
      setScaleError(problem)
      return
    }
    setScaling(true); setScaleError('')
    const ask = { scale: api.scaleK8sCluster, set: api.setK8sAutoscaler, unset: api.unsetK8sAutoscaler }
    try {
      for (const [what, body] of scaleSteps(showScaleModal, scaleForm)) await ask[what](showScaleModal.id, body)
      toast(`Cluster ${showScaleModal.name} scaling updated`, 'success')
      setShowScaleModal(null)
      loadClusters()
    } catch (e) {
      setScaleError(e.message)
    } finally {
      setScaling(false)
    }
  }

  const handleDeleteClusters = async () => {
    if (!selectedClusters.length) return
    setDeletingCluster(true)
    for (const c of selectedClusters) {
      try { await api.deleteK8sCluster(c.id, dropVolumes) } catch (e) { toast(e.message, 'error') }
    }
    setDeletingCluster(false)
    setDeleteClusterModal(false)
    setSelectedClusters([])
    toast(`${selectedClusters.length} cluster(s) delete requested`, 'success')
    loadClusters()
  }

  const handleDeleteTemplates = async () => {
    if (!selectedTemplates.length) return
    setDeletingTemplate(true)
    for (const t of selectedTemplates) {
      try { await api.deleteK8sTemplate(t.id) } catch (e) { toast(e.message, 'error') }
    }
    setDeletingTemplate(false)
    setDeleteTemplateModal(false)
    setSelectedTemplates([])
    toast(`${selectedTemplates.length} template(s) deleted`, 'success')
    loadTemplates()
  }

  const handleDownloadKubeconfig = async (cluster) => {
    setKubeconfigModal(cluster)
    setLoadingKubeconfig(true)
    try {
      const res = await api.getKubeconfig(cluster.id)
      const conf = res?.kubeconfig || (typeof res === 'string' ? res : JSON.stringify(res, null, 2))
      setKubeconfigText(conf)
    } catch (e) {
      toast(`Failed to load kubeconfig: ${e.message}`, 'error')
      setKubeconfigModal(null)
    } finally {
      setLoadingKubeconfig(false)
    }
  }

  const triggerDownloadFile = () => {
    if (!kubeconfigText || !kubeconfigModal) return
    const blob = new Blob([kubeconfigText], { type: 'text/yaml' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `kubeconfig-${kubeconfigModal.name}.yaml`
    a.click()
    URL.revokeObjectURL(url)
  }

  const cq = clusterFilter.trim().toLowerCase()
  const filteredClusters = cq
    ? clusters.filter(c => c.name?.toLowerCase().includes(cq) || c.status?.toLowerCase().includes(cq))
    : clusters

  const tq = templateFilter.trim().toLowerCase()
  const filteredTemplates = tq
    ? templates.filter(t => t.name?.toLowerCase().includes(tq) || t.k8s_version?.toLowerCase().includes(tq))
    : templates

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          description="Managed Kubernetes cluster provisioning, node scaling, and templates"
        >
          Kubernetes Engine
        </Header>
      }
    >
      <Tabs
        activeTabId={activeTab}
        onChange={({ detail }) => setActiveTab(detail.activeTabId)}
        tabs={[
          {
            id: 'clusters',
            label: 'Clusters',
            content: (
              <Table
                variant="full-page"
                stickyHeader
                selectionType="multi"
                selectedItems={selectedClusters}
                onSelectionChange={({ detail }) => setSelectedClusters(detail.selectedItems)}
                trackBy="id"
                header={
                  <Header
                    variant="h2"
                    counter={counterText(clusters.length, selectedClusters.length)}
                    actions={
                      <SpaceBetween direction="horizontal" size="xs">
                        <Button iconName="refresh" onClick={loadClusters} ariaLabel="Refresh clusters" />
                        <Button disabled={!selectedClusters.length} onClick={() => { setDropVolumes(false); setDeleteClusterModal(true) }}>
                          Delete
                        </Button>
                        <Button variant="primary" onClick={() => setShowCreateCluster(true)}>
                          Create cluster
                        </Button>
                      </SpaceBetween>
                    }
                  >
                    Kubernetes Clusters
                  </Header>
                }
                columnDefinitions={[
                  { id: 'name', header: 'Cluster Name', cell: item => <Box fontWeight="bold">{item.name}</Box>, sortingField: 'name' },
                  { id: 'status', header: 'Status', cell: item => <ResourceStatus status={item.status} /> },
                  { id: 'masters', header: 'Master Nodes', cell: item => item.master_count ?? 1 },
                  { id: 'workers', header: 'Worker Nodes', cell: item => item.max_workers ? `${item.worker_count} (${item.min_workers} to ${item.max_workers})` : item.worker_count ?? 0 },
                  { id: 'address', header: 'API Address', cell: item => item.public_address || item.api_address || item.master_ip || '-' },
                  {
                    id: 'actions',
                    header: 'Actions',
                    cell: item => (
                      <SpaceBetween direction="horizontal" size="xs">
                        <Button
                          variant="inline-link"
                          onClick={() => {
                            setShowScaleModal(item)
                            setScaleError('')
                            setScaleForm({ worker_count: String(item.worker_count ?? 2), auto: !!item.max_workers, min_workers: String(item.min_workers ?? 1), max_workers: String(item.max_workers || 5) })
                          }}
                        >
                          Scale
                        </Button>
                        <Button variant="inline-link" disabled={item.status !== 'ACTIVE'} onClick={() => openRoll(item)}>
                          Upgrade
                        </Button>
                        <Button variant="inline-link" onClick={() => setNodesOf(item)}>
                          Nodes
                        </Button>
                        <Button variant="inline-link" onClick={() => setServicesOf(item)}>
                          Services
                        </Button>
                        <Button variant="inline-link" onClick={() => setVolumesOf(item)}>
                          Volumes
                        </Button>
                        <Button
                          variant="inline-link"
                          onClick={() => handleDownloadKubeconfig(item)}
                        >
                          Kubeconfig
                        </Button>
                      </SpaceBetween>
                    ),
                  },
                ]}
                items={filteredClusters}
                loading={loadingClusters}
                loadingText="Loading clusters"
                filter={
                  <TextFilter
                    filteringText={clusterFilter}
                    onChange={({ detail }) => setClusterFilter(detail.filteringText)}
                    filteringPlaceholder="Filter clusters"
                  />
                }
                empty={
                  clusterFilter ? (
                    <TableNoMatch onClear={() => setClusterFilter('')} />
                  ) : (
                    <TableEmpty title="No Kubernetes clusters" description="Launch a managed Kubernetes cluster to get started." />
                  )
                }
              />
            ),
          },
          {
            id: 'templates',
            label: 'Cluster Templates',
            content: (
              <Table
                variant="full-page"
                stickyHeader
                selectionType="multi"
                selectedItems={selectedTemplates}
                onSelectionChange={({ detail }) => setSelectedTemplates(detail.selectedItems)}
                trackBy="id"
                header={
                  <Header
                    variant="h2"
                    counter={counterText(templates.length, selectedTemplates.length)}
                    actions={
                      <SpaceBetween direction="horizontal" size="xs">
                        <Button iconName="refresh" onClick={loadTemplates} ariaLabel="Refresh templates" />
                        <Button disabled={!selectedTemplates.length} onClick={() => setDeleteTemplateModal(true)}>
                          Delete
                        </Button>
                        <Button variant="primary" onClick={() => setShowCreateTemplate(true)}>
                          Create template
                        </Button>
                      </SpaceBetween>
                    }
                  >
                    Cluster Templates
                  </Header>
                }
                columnDefinitions={[
                  { id: 'name', header: 'Template Name', cell: item => <Box fontWeight="bold">{item.name}</Box>, sortingField: 'name' },
                  { id: 'version', header: 'K8s Version', cell: item => item.k8s_version || '-' },
                  { id: 'master_flavor', header: 'Master Flavor', cell: item => item.master_flavor },
                  { id: 'worker_flavor', header: 'Worker Flavor', cell: item => item.worker_flavor },
                  { id: 'net_driver', header: 'Network Driver', cell: item => item.network_driver || 'ovn' },
                  { id: 'vol_driver', header: 'Volume Driver', cell: item => item.volume_driver || 'cloudx-csi' },
                ]}
                items={filteredTemplates}
                loading={loadingTemplates}
                loadingText="Loading templates"
                filter={
                  <TextFilter
                    filteringText={templateFilter}
                    onChange={({ detail }) => setTemplateFilter(detail.filteringText)}
                    filteringPlaceholder="Filter templates"
                  />
                }
                empty={
                  templateFilter ? (
                    <TableNoMatch onClear={() => setTemplateFilter('')} />
                  ) : (
                    <TableEmpty title="No cluster templates" description="Create a template defining version and flavors for K8s clusters." />
                  )
                }
              />
            ),
          },
        ]}
      />

      {/* Modal: Create Cluster */}
      {showCreateCluster && (
        <Modal
          visible
          onDismiss={() => setShowCreateCluster(false)}
          header="Create Kubernetes Cluster"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setShowCreateCluster(false)}>Cancel</Button>
                <Button variant="primary" loading={creatingCluster} onClick={handleCreateCluster}>
                  Create cluster
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {clusterError && <Box color="text-status-error">{clusterError}</Box>}
            <FormField label="Cluster Name" constraintText="Lower case letters, digits and -, at most 40">
              <Input
                value={clusterForm.name}
                onChange={({ detail }) => setClusterForm(f => ({ ...f, name: detail.value }))}
                placeholder="production-k8s"
                autoFocus
              />
            </FormField>
            <FormField label="Cluster Template">
              <Select
                selectedOption={clusterForm.template}
                onChange={({ detail }) => setClusterForm(f => ({ ...f, template: detail.selectedOption }))}
                options={templates.map(t => ({
                  value: t.id,
                  label: t.name,
                  description: `${t.k8s_version || 'version not known'} · Master: ${t.master_flavor} · Worker: ${t.worker_flavor}`,
                }))}
                placeholder="Select a cluster template"
                empty="No cluster templates available"
              />
            </FormField>
            <FormField label="Network" description="The nodes get their addresses here. They have to reach the controller, so the network needs a router with a way out.">
              <Select
                selectedOption={clusterForm.network}
                onChange={({ detail }) => setClusterForm(f => ({ ...f, network: detail.selectedOption }))}
                options={networks.map(n => ({ value: n.id, label: n.name }))}
                placeholder="Select a network"
                empty="No networks"
              />
            </FormField>
            <FormField label="Masters">
              <Select
                selectedOption={clusterForm.master_count}
                onChange={({ detail }) => setClusterForm(f => ({ ...f, master_count: detail.selectedOption }))}
                options={MASTERS}
              />
            </FormField>
            <FormField label="Public address of the API - optional" description="A floating IP from an external network. The API is then open to everybody who has its token.">
              <Select
                selectedOption={clusterForm.floating_network || NO_ADDRESS}
                onChange={({ detail }) => setClusterForm(f => ({ ...f, floating_network: detail.selectedOption }))}
                options={[NO_ADDRESS, ...externals.map(n => ({ value: n.id, label: n.name }))]}
              />
            </FormField>
            <FormField label="Worker Node Count">
              <Input
                type="number"
                value={clusterForm.worker_count}
                onChange={({ detail }) => setClusterForm(f => ({ ...f, worker_count: detail.value }))}
              />
            </FormField>
            <Autoscaler form={clusterForm} change={c => setClusterForm(f => ({ ...f, ...c }))} />
          </SpaceBetween>
        </Modal>
      )}

      {/* Modal: Create Template */}
      {showCreateTemplate && (
        <Modal
          visible
          onDismiss={() => setShowCreateTemplate(false)}
          header="Create Cluster Template"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setShowCreateTemplate(false)}>Cancel</Button>
                <Button variant="primary" loading={creatingTemplate} onClick={handleCreateTemplate}>
                  Create template
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {tplError && <Box color="text-status-error">{tplError}</Box>}
            <FormField label="Template Name">
              <Input
                value={tplForm.name}
                onChange={({ detail }) => setTplForm(f => ({ ...f, name: detail.value }))}
                placeholder="standard-k3s-template"
                autoFocus
              />
            </FormField>
            <FormField label="Base Node Image">
              <Select
                selectedOption={tplForm.image}
                onChange={({ detail }) => setTplForm(f => ({ ...f, image: detail.selectedOption }))}
                options={imageOptions(images)}
                placeholder="Select VM base image"
                empty="No images"
              />
            </FormField>
            <FormField label="Kubernetes Version - optional" description="Left out: what the image says in its property k3s_version">
              <Input
                value={tplForm.k8s_version}
                onChange={({ detail }) => setTplForm(f => ({ ...f, k8s_version: detail.value }))}
                placeholder="v1.36.8+k3s1"
              />
            </FormField>
            <FormField label="Master Node Flavor">
              <Select
                selectedOption={tplForm.master_flavor}
                onChange={({ detail }) => setTplForm(f => ({ ...f, master_flavor: detail.selectedOption }))}
                options={flavors.map(fl => ({ value: fl.name, label: fl.name, description: `${fl.vcpus} vCPU · ${fl.ram_mb} MB RAM` }))}
                placeholder="Select master flavor"
              />
            </FormField>
            <FormField label="Worker Node Flavor">
              <Select
                selectedOption={tplForm.worker_flavor}
                onChange={({ detail }) => setTplForm(f => ({ ...f, worker_flavor: detail.selectedOption }))}
                options={flavors.map(fl => ({ value: fl.name, label: fl.name, description: `${fl.vcpus} vCPU · ${fl.ram_mb} MB RAM` }))}
                placeholder="Select worker flavor"
              />
            </FormField>
          </SpaceBetween>
        </Modal>
      )}

      {/* Modal: Scale Cluster */}
      {showScaleModal && (
        <Modal
          visible
          onDismiss={() => setShowScaleModal(null)}
          header={`Scale Cluster: ${showScaleModal.name}`}
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setShowScaleModal(null)}>Cancel</Button>
                <Button variant="primary" loading={scaling} onClick={handleScaleCluster}>
                  Update scale
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {scaleError && <Box color="text-status-error">{scaleError}</Box>}
            <Autoscaler form={scaleForm} change={c => setScaleForm(f => ({ ...f, ...c }))} />
            {!scaleForm.auto && (
              <FormField label="Worker Node Count" description="The newest workers go first">
                <Input
                  type="number"
                  value={scaleForm.worker_count}
                  onChange={({ detail }) => setScaleForm(f => ({ ...f, worker_count: detail.value }))}
                  autoFocus
                />
              </FormField>
            )}
          </SpaceBetween>
        </Modal>
      )}

      {/* Modal: Nodes */}
      {nodesOf && (
        <Modal visible size="large" onDismiss={() => setNodesOf(null)} header={`Nodes: ${nodesOf.name}`}>
          <Table
            variant="embedded"
            trackBy="id"
            items={parts || []}
            loading={!parts}
            loadingText="Loading nodes"
            empty={<TableEmpty title="No nodes yet" />}
            columnDefinitions={[
              { id: 'name', header: 'Name', cell: n => n.name || n.server_id },
              { id: 'role', header: 'Role', cell: n => n.role },
              { id: 'status', header: 'Status', cell: n => <ResourceStatus status={n.status} /> },
              { id: 'ip', header: 'Address', cell: n => n.ip || '-' },
              { id: 'version', header: 'Version', cell: n => n.version || '-' },
              {
                id: 'actions', header: 'Actions', cell: n => (
                  <Button variant="inline-link" ariaLabel={`Replace ${n.name}`} disabled={nodesOf.status !== 'ACTIVE' || !nodesOf.api_address}
                    onClick={() => openRoll(nodesOf, n)}>
                    Replace
                  </Button>
                ),
              },
            ]}
          />
        </Modal>
      )}

      {/* Modal: Services */}
      {servicesOf && (
        <Modal visible size="large" onDismiss={() => setServicesOf(null)} header={`Services: ${servicesOf.name}`}>
          <Table
            variant="embedded"
            trackBy="id"
            items={parts || []}
            loading={!parts}
            loadingText="Loading services"
            empty={<TableEmpty title="No load balancers" description="A Service of the type LoadBalancer in the cluster gets one." />}
            columnDefinitions={[
              { id: 'name', header: 'Service', cell: s => `${s.namespace}/${s.name}` },
              { id: 'status', header: 'Status', cell: s => <ResourceStatus status={s.status} /> },
              { id: 'address', header: 'Address', cell: s => s.address || '-' },
              { id: 'ports', header: 'Ports', cell: servicePorts },
              { id: 'reason', header: 'Reason', cell: s => s.reason || '-' },
            ]}
          />
        </Modal>
      )}

      {/* Modal: Volumes */}
      {volumesOf && (
        <Modal visible size="large" onDismiss={() => setVolumesOf(null)} header={`Volumes: ${volumesOf.name}`}>
          <Table
            variant="embedded"
            trackBy="id"
            items={parts || []}
            loading={!parts}
            loadingText="Loading volumes"
            empty={<TableEmpty title="No volumes" description="A claim (PVC) with the storage class cloudx in the cluster gets one." />}
            columnDefinitions={[
              { id: 'claim', header: 'Claim', cell: v => v.claim || '-' },
              { id: 'size', header: 'Size', cell: v => `${v.size_gb} GB` },
              { id: 'volume', header: 'Volume ID', cell: v => v.id },
            ]}
          />
        </Modal>
      )}

      {/* Modal: Upgrade, or replace a node */}
      {roll && (
        <Modal
          visible
          onDismiss={() => setRoll(null)}
          header={roll.node ? `Replace node: ${roll.node.name}` : `Upgrade cluster: ${roll.cluster.name}`}
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setRoll(null)}>Cancel</Button>
                <Button variant="primary" loading={rolling} disabled={!roll.node && !rollTemplate} onClick={handleRoll}>
                  {roll.node ? 'Replace node' : 'Upgrade cluster'}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {rollError && <Box color="text-status-error">{rollError}</Box>}
            {roll.node ? (
              <Box>A new server takes its place. Its pods move to other nodes first.</Box>
            ) : (
              <FormField label="Cluster Template" description="Every node is replaced by a new server of this template, one at a time, the masters first. The cluster works in the meantime.">
                <Select
                  selectedOption={rollTemplate}
                  onChange={({ detail }) => setRollTemplate(detail.selectedOption)}
                  options={upgradeChoices(roll.cluster, templates).map(t => ({ value: t.id, label: t.name, description: t.k8s_version }))}
                  placeholder="Select a template"
                  empty="No template of the next version"
                />
              </FormField>
            )}
            <Checkbox checked={rollLocal} onChange={({ detail }) => setRollLocal(detail.checked)}
              description="Volumes of the storage class local-path are on the disk of a node and go with it">
              Delete volumes on the disks of the nodes
            </Checkbox>
          </SpaceBetween>
        </Modal>
      )}

      {/* Modal: Kubeconfig */}
      {kubeconfigModal && (
        <Modal
          visible
          onDismiss={() => setKubeconfigModal(null)}
          header={`Kubeconfig — ${kubeconfigModal.name}`}
          size="large"
          footer={
            <Box float="right">
              <SpaceBetween direction="horizontal" size="xs">
                <Button onClick={() => setKubeconfigModal(null)}>Close</Button>
                <Button variant="primary" iconName="download" onClick={triggerDownloadFile}>
                  Download Kubeconfig
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <SpaceBetween size="m">
            {loadingKubeconfig ? (
              <Box>Loading kubeconfig...</Box>
            ) : (
              <Textarea
                value={kubeconfigText}
                readOnly
                rows={16}
              />
            )}
          </SpaceBetween>
        </Modal>
      )}

      {/* Delete Modals */}
      {deleteClusterModal && (
        <DeleteModal
          visible
          itemCount={selectedClusters.length}
          itemName={selectedClusters.length === 1 ? selectedClusters[0].name : undefined}
          title="Delete Kubernetes Cluster"
          loading={deletingCluster}
          onDismiss={() => setDeleteClusterModal(false)}
          onConfirm={handleDeleteClusters}
        >
          <Checkbox checked={dropVolumes} onChange={({ detail }) => setDropVolumes(detail.checked)}
            description="Otherwise the volumes stay in the project, and count in its quota">
            Delete the volumes of its claims too, with what is in them
          </Checkbox>
        </DeleteModal>
      )}

      {deleteTemplateModal && (
        <DeleteModal
          visible
          itemCount={selectedTemplates.length}
          itemName={selectedTemplates.length === 1 ? selectedTemplates[0].name : undefined}
          title="Delete Cluster Template"
          loading={deletingTemplate}
          onDismiss={() => setDeleteTemplateModal(false)}
          onConfirm={handleDeleteTemplates}
        />
      )}
    </ContentLayout>
  )
}
