// API client — all requests go through FastAPI proxy at /api/*

const BASE = '/api'

// An object key in a URL: its slashes stay, everything else that means something in a URL is quoted
export const objectPath = (key) => key.split('/').map(encodeURIComponent).join('/')

// FastAPI answers a refused field with a list of {loc, msg}, everything else with a text
function errorText(detail) {
  if (!Array.isArray(detail)) return typeof detail === 'object' ? JSON.stringify(detail) : detail
  return detail.map(d => {
    const field = (d.loc || []).slice(1).join('.')
    return (field ? `${field}: ` : '') + (d.msg || JSON.stringify(d)).replace(/^Value error, /, '')
  }).join('; ')
}

async function request(method, path, body = null, opts = {}, skipJson = false, read = (r) => r.json()) {
  const headers = skipJson ? {} : { 'Content-Type': 'application/json' }

  // Inject Bearer token from localStorage for resilience in Incognito/Private Browsing modes
  const token = localStorage.getItem('cloudx_token')
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }

  const config = {
    method,
    headers,
    credentials: 'include',
    ...opts,
  }
  if (body !== null) {
    config.body = skipJson ? body : JSON.stringify(body)
  }

  const resp = await fetch(`${BASE}${path}`, config)
  if (resp.status === 401) {
    if (!path.startsWith('/auth/session') && window.location.pathname !== '/login' && localStorage.getItem('cloudx_token')) {
      localStorage.removeItem('cloudx_token')
      window.dispatchEvent(new CustomEvent('cloudx:session-expired'))
    }
    let detail = 'Session expired. Please log in again.'
    let data = null
    try {
      data = await resp.json()
      if (data.detail) detail = data.detail
    } catch { /* noop */ }
    throw Object.assign(new Error(detail), { data, status: 401 })
  }
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`
    let data = null
    try {
      data = await resp.json()
      detail = data.detail ? errorText(data.detail) : JSON.stringify(data)
    } catch { /* noop */ }
    throw Object.assign(new Error(detail), { data, status: resp.status })
  }
  if (resp.status === 204) return null
  return read(resp)
}

// Build "?a=1&b=2" from an object, skipping empty values
const qs = (p) => {
  const e = Object.entries(p).filter(([, v]) => v !== undefined && v !== null && v !== '')
  return e.length ? '?' + new URLSearchParams(e).toString() : ''
}

const PAGE = 200

/** Every item of a list that the API gives page by page: `get` has the id of the last item and the number of items so far. */
export async function allPages(get) {
  const items = []
  for (;;) {
    const answer = await get(items.at(-1)?.id, items.length)
    const page = answer.items || answer   // key-manager gives the list itself
    items.push(...page)
    if (page.length < PAGE) return { items }
  }
}

export const api = {
  // Auth
  login: async (body) => {
    const res = await request('POST', '/auth/session/login', body)
    if (res?.token) {
      localStorage.setItem('cloudx_token', res.token)
    }
    return res
  },
  logout: async () => {
    localStorage.removeItem('cloudx_token')
    try {
      await request('POST', '/auth/session/logout')
    } catch { /* ignore */ }
  },
  getSessionMe: () => request('GET', '/auth/session/me'),
  // Second factors (the caller's own): TOTP and security keys
  webauthnLoginBegin: (b) => request('POST', '/auth/session/webauthn/begin', b),
  webauthnLoginFinish: async (b) => {
    const res = await request('POST', '/auth/session/webauthn/finish', b)
    if (res?.token) localStorage.setItem('cloudx_token', res.token)
    return res
  },
  getMfa: () => request('GET', '/auth/auth/mfa'),
  totpEnrol: () => request('POST', '/auth/auth/mfa/totp'),
  totpConfirm: (code) => request('POST', '/auth/auth/mfa/totp/confirm', { code }),
  totpDisable: (code) => request('POST', '/auth/auth/mfa/totp/disable', { code }),
  webauthnRegisterBegin: () => request('POST', '/auth/auth/mfa/webauthn/register/begin'),
  webauthnRegisterFinish: (b) => request('POST', '/auth/auth/mfa/webauthn/register/finish', b),
  getWebauthnKeys: () => request('GET', '/auth/auth/mfa/webauthn/credentials'),
  deleteWebauthnKey: (id) => request('DELETE', `/auth/auth/mfa/webauthn/credentials/${id}`),
  updateProject: (id, b) => request('PUT', `/auth/projects/${id}`, b),
  updateDomain: (id, b) => request('PATCH', `/auth/v3/domains/${id}`, b),
  getProjects: () => allPages(marker => request('GET', `/auth/projects${qs({ limit: PAGE, marker })}`)),
  createProject: (b) => request('POST', '/auth/projects', b),
  deleteProject: (id) => request('DELETE', `/auth/projects/${id}`),
  getUsers: () => allPages(marker => request('GET', `/auth/users${qs({ limit: PAGE, marker })}`)),
  createUser: (b) => request('POST', '/auth/users', b),
  updateUser: (id, b) => request('PUT', `/auth/users/${id}`, b),
  deleteUser: (id) => request('DELETE', `/auth/users/${id}`),
  getAuditLogs: () => request('GET', '/auth/audit-logs'),
  switchProject: (projectId) => request('POST', '/auth/session/switch-project', { project_id: projectId }),

  // Auth — Access Keys
  getAccessKeys: () => request('GET', '/auth/access-keys'),
  createAccessKey: (b) => request('POST', '/auth/access-keys', b),
  deleteAccessKey: (id) => request('DELETE', `/auth/access-keys/${id}`),

  // Auth — Domains (Identity v3)
  getDomains: () => request('GET', '/auth/v3/domains'),
  createDomain: (b) => request('POST', '/auth/v3/domains', b),
  deleteDomain: (id) => request('DELETE', `/auth/v3/domains/${id}`),
  getDomainQuota: (id) => request('GET', `/auth/v3/domains/${id}/quota`),
  setDomainQuota: (id, b) => request('PUT', `/auth/v3/domains/${id}/quota`, b),
  clearDomainQuota: (id) => request('DELETE', `/auth/v3/domains/${id}/quota`),

  // Auth — Application Credentials
  getAppCredentials: (userId) => request('GET', `/auth/v3/users/${userId}/application_credentials`),
  createAppCredential: (userId, b) => request('POST', `/auth/v3/users/${userId}/application_credentials`, b),
  deleteAppCredential: (userId, credId) => request('DELETE', `/auth/v3/users/${userId}/application_credentials/${credId}`),
  loginWithAppCredential: (b) => request('POST', '/auth/tokens/application-credential', b),

  // Compute — Servers
  getServers: () => allPages(marker => request('GET', `/compute/servers${qs({ limit: PAGE, marker })}`)),
  createServer: (b) => request('POST', '/compute/servers', b),
  getServer: (id) => request('GET', `/compute/servers/${id}`),
  deleteServer: (id) => request('DELETE', `/compute/servers/${id}`),
  // Moving servers between compute nodes. A drain reads every server (the API pages with `marker`).
  liveMigrateServer: (id, host) => request('POST', `/compute/servers/${id}/live-migrate`, host ? { host } : {}),
  migrateServer: (id) => request('POST', `/compute/servers/${id}/migrate`, {}),
  getComputeServices: () => request('GET', '/compute/os-services'),
  setComputeService: (host, b) => request('PUT', `/compute/os-services/${host}`, b),
  getAllServers: async () => {
    const items = []
    let marker = null
    for (let page = 0; page < 50; page++) {
      const data = await request('GET', `/compute/servers?limit=1000${marker ? `&marker=${encodeURIComponent(marker)}` : ''}`)
      const got = data?.items || []
      items.push(...got)
      if (got.length < 1000) break
      marker = got[got.length - 1].id
    }
    return { items }
  },
  serverAction: (id, action, body={}) => request('POST', `/compute/servers/${id}/${action}`, body),
  getServerLogs: (id) => request('POST', `/compute/servers/${id}/logs`, {}),

  // Compute — Console (noVNC)
  getRemoteConsole: (id) => request('POST', `/compute/servers/${id}/remote-consoles`, {
    remote_console: { type: 'novnc', protocol: 'vnc' }
  }),

  // Compute — Shelve / Unshelve
  shelveServer: (id) => request('POST', `/compute/servers/${id}/shelve`, {}),
  unshelveServer: (id) => request('POST', `/compute/servers/${id}/unshelve`, {}),

  // Compute — Instance monitoring (EC2-style "Monitoring" tab)
  getServerMetrics: (id, timeRange = '1h') => request('GET', `/compute/servers/${id}/metrics?time_range=${timeRange}`),

  // Compute — Host capacity & cluster allocation trend (Overview page)
  getHost: () => request('GET', '/compute/host'),
  getAllocationHistory: (hours = 24) => request('GET', `/compute/allocation-history?hours=${hours}`),

  // Compute — Resize confirm / revert
  confirmResize: (id) => request('POST', `/compute/servers/${id}/confirmResize`, {}),
  revertResize: (id) => request('POST', `/compute/servers/${id}/revertResize`, {}),

  // Compute — Flavors
  getFlavors: () => request('GET', '/compute/flavors'),
  createFlavor: (b) => request('POST', '/compute/flavors', b),
  deleteFlavor: (id) => request('DELETE', `/compute/flavors/${id}`),

  // Compute — Keypairs
  getKeypairs: () => request('GET', '/compute/keypairs'),
  createKeypair: (b) => request('POST', '/compute/keypairs', b),
  importKeypair: (b) => request('POST', '/compute/keypairs/import', b),
  deleteKeypair: (name) => request('DELETE', `/compute/keypairs/${name}`),

  getAvailabilityZones: () => request('GET', '/compute/os-availability-zone'),

  // Compute — Server Groups
  getServerGroups: () => request('GET', '/compute/server-groups'),
  getServerGroup: (id) => request('GET', `/compute/server-groups/${id}`),
  createServerGroup: (b) => request('POST', '/compute/server-groups', b),
  deleteServerGroup: (id) => request('DELETE', `/compute/server-groups/${id}`),

  // Networking — Networks
  getNetworks: () => request('GET', '/networking/networks'),
  getNetwork: (id) => request('GET', `/networking/networks/${id}`),
  createNetwork: (b) => request('POST', '/networking/networks', b),
  deleteNetwork: (id) => request('DELETE', `/networking/networks/${id}`),

  // Networking — Subnets
  getSubnets: () => request('GET', '/networking/subnets'),
  createSubnet: (b) => request('POST', '/networking/subnets', b),
  deleteSubnet: (id) => request('DELETE', `/networking/subnets/${id}`),

  // Networking — Ports
  getPorts: () => request('GET', '/networking/ports'),

  // Networking — Trunks
  getTrunks: () => request('GET', '/networking/trunks'),
  getTrunk: (ref) => request('GET', `/networking/trunks/${ref}`),
  createTrunk: (b) => request('POST', '/networking/trunks', b),
  deleteTrunk: (ref) => request('DELETE', `/networking/trunks/${ref}`),
  addTrunkSubports: (ref, b) => request('PUT', `/networking/trunks/${ref}/add_subports`, b),
  removeTrunkSubports: (ref, b) => request('PUT', `/networking/trunks/${ref}/remove_subports`, b),

  // Networking — Routers
  getRouters: () => request('GET', '/networking/routers'),
  getRouter: (id) => request('GET', `/networking/routers/${id}`),
  createRouter: (b) => request('POST', '/networking/routers', b),
  deleteRouter: (id) => request('DELETE', `/networking/routers/${id}`),
  setRouterGateway: (id, b) => request('POST', `/networking/routers/${id}/gateway`, b),
  addRouterInterface: (id, b) => request('POST', `/networking/routers/${id}/interfaces`, b),

  // Networking — Floating IPs
  getFloatingIPs: () => request('GET', '/networking/floating-ips'),
  createFloatingIP: (b) => request('POST', '/networking/floating-ips', b),
  deleteFloatingIP: (id) => request('DELETE', `/networking/floating-ips/${id}`),
  associateFloatingIP: (id, b) => request('POST', `/networking/floating-ips/${id}/associate`, b),
  disassociateFloatingIP: (id) => request('POST', `/networking/floating-ips/${id}/disassociate`, {}),

  // Networking — Security Groups
  getSecurityGroups: () => request('GET', '/networking/security-groups'),
  getSecurityGroup: (id) => request('GET', `/networking/security-groups/${id}`),
  getSecurityGroupPresets: () => request('GET', '/networking/security-groups/presets'),
  applySecurityGroupPreset: (id, preset) => request('POST', `/networking/security-groups/${id}/apply-preset`, { preset }),
  createSecurityGroup: (b) => request('POST', '/networking/security-groups', b),
  deleteSecurityGroup: (id) => request('DELETE', `/networking/security-groups/${id}`),
  createSecurityGroupRule: (id, b) => request('POST', `/networking/security-groups/${id}/rules`, b),
  deleteSecurityGroupRule: (ruleId) => request('DELETE', `/networking/security-group-rules/${ruleId}`),

  // Networking — QoS Policies
  getQosPolicies: () => request('GET', '/networking/qos/policies'),
  createQosPolicy: (b) => request('POST', '/networking/qos/policies', b),
  deleteQosPolicy: (id) => request('DELETE', `/networking/qos/policies/${id}`),
  createQosBwRule: (policyId, b) => request('POST', `/networking/qos/policies/${policyId}/bandwidth_limit_rules`, b),
  deleteQosBwRule: (policyId, ruleId) => request('DELETE', `/networking/qos/policies/${policyId}/bandwidth_limit_rules/${ruleId}`),
  createQosDscpRule: (policyId, b) => request('POST', `/networking/qos/policies/${policyId}/dscp_marking_rules`, b),
  deleteQosDscpRule: (policyId, ruleId) => request('DELETE', `/networking/qos/policies/${policyId}/dscp_marking_rules/${ruleId}`),
  updatePort: (id, b) => request('PATCH', `/networking/ports/${id}`, b),
  updateNetwork: (id, b) => request('PATCH', `/networking/networks/${id}`, b),
  updateRouter: (id, b) => request('PATCH', `/networking/routers/${id}`, b),
  clearRouterGateway: (id) => request('DELETE', `/networking/routers/${id}/gateway`),
  updateFloatingIP: (id, b) => request('PATCH', `/networking/floating-ips/${id}`, b),

  // Networking — Address scopes, segments, RBAC policies
  getAddressScopes: () => request('GET', '/networking/address-scopes'),
  createAddressScope: (b) => request('POST', '/networking/address-scopes', b),
  deleteAddressScope: (id) => request('DELETE', `/networking/address-scopes/${id}`),
  getSegments: (network) => request('GET', `/networking/segments${network ? `?network=${encodeURIComponent(network)}` : ''}`),
  createSegment: (b) => request('POST', '/networking/segments', b),
  deleteSegment: (id) => request('DELETE', `/networking/segments/${id}`),
  getRbacPolicies: () => request('GET', '/networking/rbac-policies'),
  createRbacPolicy: (b) => request('POST', '/networking/rbac-policies', b),
  deleteRbacPolicy: (id) => request('DELETE', `/networking/rbac-policies/${id}`),

  // Networking — Subnet Pools
  getSubnetPools: () => request('GET', '/networking/subnetpools'),
  createSubnetPool: (b) => request('POST', '/networking/subnetpools', b),
  deleteSubnetPool: (id) => request('DELETE', `/networking/subnetpools/${id}`),

  // Network Topology (aggregated client-side)
  async getNetworkTopology() {
    const [networks, subnets, routers, ports, floatingIPs, servers] = await Promise.allSettled([
      request('GET', '/networking/networks'),
      request('GET', '/networking/subnets'),
      request('GET', '/networking/routers'),
      request('GET', '/networking/ports'),  // may 404 if no port list endpoint
      request('GET', '/networking/floating-ips'),
      request('GET', '/compute/servers'),
    ])
    return {
      networks: networks.status === 'fulfilled' ? (networks.value.items || networks.value.networks || []) : [],
      subnets: subnets.status === 'fulfilled' ? (subnets.value.items || subnets.value.subnets || []) : [],
      routers: routers.status === 'fulfilled' ? (routers.value.items || routers.value.routers || []) : [],
      ports: ports.status === 'fulfilled' ? (ports.value.items || ports.value.ports || []) : [],
      floatingIPs: floatingIPs.status === 'fulfilled' ? (floatingIPs.value.items || floatingIPs.value.floating_ips || []) : [],
      servers: servers.status === 'fulfilled' ? (servers.value.items || []) : [],
    }
  },

  // Images
  // The image list comes in pages (50 by default, then `next_marker`): read them all so a page of images or a select
  // does not stop at the first 50. An API that sends no next_marker is read once; the bound stops a marker that never ends.
  getImages: async () => {
    const items = []
    let marker = null
    for (let page = 0; page < 50; page++) {
      const data = await request('GET', `/image/images?limit=100${marker ? `&marker=${encodeURIComponent(marker)}` : ''}`)
      items.push(...(data?.items || []))
      marker = data?.next_marker
      if (!marker) break
    }
    return { items }
  },
  getImage: (id) => request('GET', `/image/images/${id}`),
  deleteImage: (id) => request('DELETE', `/image/images/${id}`),
  deactivateImage: (id) => request('POST', `/image/images/${id}/deactivate`, {}),
  reactivateImage: (id) => request('POST', `/image/images/${id}/reactivate`, {}),
  updateImage: (id, b) => request('PATCH', `/image/images/${id}`, b),
  convertImage: (id, diskFormat) => request('POST', `/image/images/${id}/convert`, { disk_format: diskFormat }),

  // Image Tasks (async image import)
  createImageTask: (b) => request('POST', '/image/v2/tasks', b),
  getImageTask: (id) => request('GET', `/image/v2/tasks/${id}`),
  getImageTasks: () => request('GET', '/image/v2/tasks'),

  // Block Store — Volumes
  getVolumes: () => request('GET', '/block-store/volumes'),
  getVolume: (id) => request('GET', `/block-store/volumes/${id}`),
  createVolume: (b) => request('POST', '/block-store/volumes', b),
  deleteVolume: (id) => request('DELETE', `/block-store/volumes/${id}`),
  extendVolume: (id, b) => request('POST', `/block-store/volumes/${id}/extend`, b),
  retypeVolume: (id, b) => request('POST', `/block-store/volumes/${id}/action`, { 'os-retype': b }),
  migrateVolume: (id, backend) => request('POST', `/block-store/volumes/${id}/action`,
    { 'os-migrate_volume': { host: `block_store@${backend}#${backend}`, backend } }),
  cancelVolumeMigration: (id) => request('POST', `/block-store/volumes/${id}/action`, { 'os-migrate_volume_cancel': {} }),
  setVolumeBootable: (id, bootable) => request('POST', `/block-store/volumes/${id}/action`, { 'os-set_bootable': { bootable } }),
  attachVolume: (id, b) => request('POST', `/block-store/volumes/${id}/attach`, b),
  detachVolume: (id) => request('POST', `/block-store/volumes/${id}/detach`, {}),
  enableReplication: (id, b) => request('POST', `/block-store/volumes/${id}/enable-replication`, b),
  setReplication: (id, b) => request('POST', `/block-store/volumes/${id}/set-replication`, b),
  syncReplication: (id, full = false) => request('POST', `/block-store/volumes/${id}/sync-replication`, { full }),
  failoverVolume: (id, force = false) => request('POST', `/block-store/volumes/${id}/failover${force ? '?force=true' : ''}`),
  disableReplication: (id) => request('POST', `/block-store/volumes/${id}/disable-replication`),
  getStoragePools: () => request('GET', '/block-store/scheduler-stats/get_pools'),

  // Block Store — Snapshots
  getSnapshots: () => request('GET', '/block-store/snapshots'),
  getSnapshot: (id) => request('GET', `/block-store/snapshots/${id}`),
  createSnapshot: (volId, b) => request('POST', `/block-store/volumes/${volId}/snapshots`, b),
  deleteSnapshot: (id) => request('DELETE', `/block-store/snapshots/${id}`),

  // Block Store — Volume backups to object storage (Phase 5)
  getVolumeBackups: () => request('GET', '/block-store/backups'),
  createVolumeBackup: (volId, b) => request('POST', `/block-store/volumes/${volId}/backup`, b),
  deleteVolumeBackup: (id) => request('DELETE', `/block-store/backups/${id}`),
  restoreVolumeBackup: (id, b) => request('POST', `/block-store/backups/${id}/restore`, b),

  // Block Store — Volume Types
  getVolumeTypes:    () => request('GET', '/block-store/volume-types'),
  createVolumeType:  (b) => request('POST', '/block-store/volume-types', b),
  updateVolumeType:  (ref, b) => request('PATCH', `/block-store/volume-types/${ref}`, b),
  deleteVolumeType:  (ref) => request('DELETE', `/block-store/volume-types/${ref}`),

  // Block Store — Volume groups, group types (admin) and group snapshots
  getGroupTypes:     () => request('GET', '/block-store/group-types'),
  createGroupType:   (b) => request('POST', '/block-store/group-types', b),
  updateGroupType:   (ref, b) => request('PATCH', `/block-store/group-types/${ref}`, b),
  deleteGroupType:   (ref) => request('DELETE', `/block-store/group-types/${ref}`),
  getVolumeGroups:   () => request('GET', '/block-store/groups'),
  createVolumeGroup: (b) => request('POST', '/block-store/groups', b),
  volumeGroupAction: (ref, b) => request('POST', `/block-store/groups/${ref}/action`, b),
  deleteVolumeGroup: (ref, deleteVolumes) => request('DELETE', `/block-store/groups/${ref}${deleteVolumes ? '?delete_volumes=true' : ''}`),
  getGroupSnapshots: () => request('GET', '/block-store/group-snapshots'),
  createGroupSnapshot: (b) => request('POST', '/block-store/group-snapshots', b),
  deleteGroupSnapshot: (ref) => request('DELETE', `/block-store/group-snapshots/${ref}`),

  // Object Store
  getBuckets: () => request('GET', '/object-store/buckets'),
  getBucket: (name) => request('GET', `/object-store/buckets/${name}`),
  createBucket: (b) => request('POST', '/object-store/buckets', b),
  updateBucket: (name, b) => request('PATCH', `/object-store/buckets/${name}`, b),
  deleteBucket: (name, force = false) => request('DELETE', `/object-store/buckets/${name}${force ? '?force=true' : ''}`),
  getSharedBuckets: () => request('GET', '/object-store/buckets?shared=true'),
  getObjectUsage: () => request('GET', '/object-store/usage'),
  getBucketObjects: (name, params = {}) => request('GET', `/object-store/buckets/${name}/objects${qs(params)}`),
  getBucketVersions: (name, params = {}) => request('GET', `/object-store/buckets/${name}/versions${qs(params)}`),
  restoreVersion: (name, version) => request('POST', `/object-store/buckets/${name}/versions/${version}/restore`),
  getBucketLifecycle: (name) => request('GET', `/object-store/buckets/${name}/lifecycle`),
  setBucketLifecycle: (name, rules) => request('PUT', `/object-store/buckets/${name}/lifecycle`, { rules }),
  getBucketAcl: (name) => request('GET', `/object-store/buckets/${name}/acl`),
  setBucketAcl: (name, acl) => request('PUT', `/object-store/buckets/${name}/acl`, acl),
  createSignedUrl: (name, b) => request('POST', `/object-store/buckets/${name}/signed-urls`, b),
  cancelSignedUrls: (name) => request('DELETE', `/object-store/buckets/${name}/signed-urls`),
  startUpload: (name, b) => request('POST', `/object-store/buckets/${name}/uploads`, b),
  uploadPart: (name, id, number, blob) => request('PUT', `/object-store/buckets/${name}/uploads/${id}/parts/${number}`, blob, {}, true),
  completeUpload: (name, id, b) => request('POST', `/object-store/buckets/${name}/uploads/${id}/complete`, b),
  abortUpload: (name, id) => request('DELETE', `/object-store/buckets/${name}/uploads/${id}`),
  uploadObject: (name, key, file) => request('PUT', `/object-store/buckets/${name}/objects/${objectPath(key)}`, file, {}, true),
  deleteObject: (name, key, version) => request('DELETE', `/object-store/buckets/${name}/objects/${objectPath(key)}${qs({ version_id: version })}`),
  getBucketTypes: () => request('GET', '/object-store/admin/bucket-types'),
  createBucketType: (b) => request('POST', '/object-store/admin/bucket-types', b),
  updateBucketType: (ref, b) => request('PATCH', `/object-store/admin/bucket-types/${ref}`, b),
  deleteBucketType: (ref) => request('DELETE', `/object-store/admin/bucket-types/${ref}`),

  // Messaging (queues and topics, by id)
  getQueues: () => request('GET', '/messaging/queues'),
  getQueueStats: (n) => request('GET', `/messaging/queues/${n}/stats`),
  getQueue: (n) => request('GET', `/messaging/queues/${n}`),
  createQueue: (n, b) => request('PUT', `/messaging/queues/${encodeURIComponent(n)}`, b),
  updateQueue: (n, b) => request('PATCH', `/messaging/queues/${n}`, b),
  deleteQueue: (n) => request('DELETE', `/messaging/queues/${n}`),
  purgeQueue: (n) => request('POST', `/messaging/queues/${n}/purge`),
  getMessages: (n, p) => request('GET', `/messaging/queues/${n}/messages${qs(p)}`),
  postMessage: (n, m) => request('POST', `/messaging/queues/${n}/messages`, { messages: [m] }),
  deleteMessages: (n, ids) => request('DELETE', `/messaging/queues/${n}/messages${qs({ ids: ids.join(',') })}`),
  getTopics: () => request('GET', '/messaging/topics'),
  getTopic: (t) => request('GET', `/messaging/topics/${t}`),
  createTopic: (n, b) => request('PUT', `/messaging/topics/${encodeURIComponent(n)}`, b),
  deleteTopic: (t) => request('DELETE', `/messaging/topics/${t}`),
  publish: (t, body) => request('POST', `/messaging/topics/${t}/messages`, { messages: [{ body }] }),
  getSubscriptions: (t) => request('GET', `/messaging/topics/${t}/subscriptions`),
  subscribe: (t, b) => request('POST', `/messaging/topics/${t}/subscriptions`, b),
  unsubscribe: (t, id) => request('DELETE', `/messaging/topics/${t}/subscriptions/${id}`),
  getDeliveries: (t, id, p) => request('GET', `/messaging/topics/${t}/subscriptions/${id}/deliveries${qs(p)}`),
  getLeases: () => request('GET', '/reservation/leases'),
  createLease: (b) => request('POST', '/reservation/leases', b),
  updateLease: (id, b) => request('PATCH', `/reservation/leases/${id}`, b),
  deleteLease: (id) => request('DELETE', `/reservation/leases/${id}`),
  getContainers: () => request('GET', '/container/containers'),
  createContainer: (b) => request('POST', '/container/containers', b),
  updateContainer: (id, b) => request('PATCH', `/container/containers/${id}`, b),
  containerAction: (id, a) => request('POST', `/container/containers/${id}/${a}`),
  deleteContainer: (id, force) => request('DELETE', `/container/containers/${id}${force ? '?force=true' : ''}`),
  getContainerLogs: (id) => request('GET', `/container/containers/${id}/logs`),
  execInContainer: (id, b) => request('POST', `/container/containers/${id}/exec`, b),
  getRegistries: () => request('GET', '/container/registries'),
  createRegistry: (b) => request('POST', '/container/registries', b),
  changeRegistryLogin: (id, b) => request('PUT', `/container/registries/${id}/login`, b),
  deleteRegistry: (id) => request('DELETE', `/container/registries/${id}`),
  getDatabases: () => request('GET', '/database/instances'),
  createDatabase: (b) => request('POST', '/database/instances', b),
  databaseAction: (id, a) => request('POST', `/database/instances/${id}/${a}`),
  deleteDatabase: (id) => request('DELETE', `/database/instances/${id}`),
  getDatabase: (id) => request('GET', `/database/instances/${id}`),
  changeDatabase: (id, b) => request('PATCH', `/database/instances/${id}`, b),
  resetDatabasePassword: (id) => request('POST', `/database/instances/${id}/reset-password`, {}),
  getDatabaseSettings: (id) => request('GET', `/database/instances/${id}/settings`),
  changeDatabaseSettings: (id, settings) => request('PATCH', `/database/instances/${id}/settings`, { settings }),
  getDatabaseSchemas: (id) => request('GET', `/database/instances/${id}/databases`),
  createDatabaseSchema: (id, name) => request('POST', `/database/instances/${id}/databases`, { name }),
  deleteDatabaseSchema: (id, name) => request('DELETE', `/database/instances/${id}/databases/${name}`),
  getDatabaseUsers: (id) => request('GET', `/database/instances/${id}/users`),
  createDatabaseUser: (id, b) => request('POST', `/database/instances/${id}/users`, b),
  deleteDatabaseUser: (id, name) => request('DELETE', `/database/instances/${id}/users/${name}`),
  setDatabaseUserPassword: (id, name) => request('POST', `/database/instances/${id}/users/${name}/password`, {}),
  grantDatabase: (id, name, db) => request('PUT', `/database/instances/${id}/users/${name}/databases/${db}`),
  revokeDatabase: (id, name, db) => request('DELETE', `/database/instances/${id}/users/${name}/databases/${db}`),
  getDatabaseBackups: () => request('GET', '/database/backups'),
  createDatabaseBackup: (id, name) => request('POST', `/database/instances/${id}/backups`, { name }),
  restoreDatabaseBackup: (id, b) => request('POST', `/database/backups/${id}/restore`, b),
  enableDatabasePitr: (id, keep_days) => request('PUT', `/database/instances/${id}/pitr`, { keep_days }),
  disableDatabasePitr: (id) => request('DELETE', `/database/instances/${id}/pitr`),
  getDatabaseRestorable: (id) => request('GET', `/database/instances/${id}/restorable`),
  restoreDatabaseToTime: (id, b) => request('POST', `/database/instances/${id}/restore-to-time`, b),
  getDatabaseReplicas: (id) => request('GET', `/database/instances/${id}/replicas`),
  createDatabaseReplica: (id, b) => request('POST', `/database/instances/${id}/replicas`, b),
  promoteDatabase: (id, accept_loss) => request('POST', `/database/instances/${id}/promote`, { accept_loss }),
  rebuildDatabaseReplica: (id) => request('POST', `/database/instances/${id}/rebuild`, {}),
  deleteDatabaseBackup: (id) => request('DELETE', `/database/backups/${id}`),
  getHaHosts: () => request('GET', '/ha/hosts'),
  resetHaHost: (h) => request('POST', `/ha/hosts/${h}/reset`),
  getHaProtected: () => request('GET', '/ha/protected'),
  protectServer: (id) => request('PUT', `/ha/protected/${id}`),
  unprotectServer: (id) => request('DELETE', `/ha/protected/${id}`),
  getHaRecoveries: () => request('GET', '/ha/recoveries'),
  retryHaRecovery: (id) => request('POST', `/ha/recoveries/${id}/retry`),
  updateHaHost: (h, d) => request('PATCH', `/ha/hosts/${h}`, d),
  getHaNotifications: () => request('GET', '/ha/notifications'),
  notifyHa: (d) => request('POST', '/ha/notifications', d),
  getHaSegments: () => request('GET', '/ha/segments'),
  createHaSegment: (d) => request('POST', '/ha/segments', d),
  updateHaSegment: (id, d) => request('PATCH', `/ha/segments/${id}`, d),
  deleteHaSegment: (id) => request('DELETE', `/ha/segments/${id}`),
  getShares: () => request('GET', '/file-store/shares'),
  createShare: (b) => request('POST', '/file-store/shares', b),
  extendShare: (id, size_gb) => request('POST', `/file-store/shares/${id}/extend`, { size_gb }),
  deleteShare: (id) => request('DELETE', `/file-store/shares/${id}`),
  getShare: (id) => request('GET', `/file-store/shares/${id}`),
  renameShare: (id, name) => request('PATCH', `/file-store/shares/${id}`, { name }),
  shrinkShare: (id, size_gb) => request('POST', `/file-store/shares/${id}/shrink`, { size_gb }),
  revertShare: (id, snapshot_id) => request('POST', `/file-store/shares/${id}/revert`, { snapshot_id }),
  getShareSnapshots: (id) => request('GET', `/file-store/snapshots?share_id=${id}`),
  createShareSnapshot: (b) => request('POST', '/file-store/snapshots', b),
  deleteShareSnapshot: (id) => request('DELETE', `/file-store/snapshots/${id}`),
  getShareTypes: () => request('GET', '/file-store/share-types'),
  getFileStoreNodes: () => request('GET', '/file-store/nodes'),
  updateFileStoreNode: (host, b) => request('PATCH', `/file-store/nodes/${encodeURIComponent(host)}`, b),
  moveShareNetwork: (id, host) => request('POST', `/file-store/share-networks/${id}/move`, host ? { host } : {}),
  newSharePassword: (id) => request('POST', `/file-store/share-networks/${id}/password`),
  renameShareNetwork: (id, name) => request('PATCH', `/file-store/share-networks/${id}`, { name }),
  getShareNetworks: () => request('GET', '/file-store/share-networks'),
  createShareNetwork: (b) => request('POST', '/file-store/share-networks', b),
  deleteShareNetwork: (id) => request('DELETE', `/file-store/share-networks/${id}`),
  getShareAccess: (id) => request('GET', `/file-store/shares/${id}/access`),
  addShareAccess: (id, b) => request('POST', `/file-store/shares/${id}/access`, b),
  deleteShareAccess: (id, rid) => request('DELETE', `/file-store/shares/${id}/access/${rid}`),
  getZones: () => request('GET', '/dns/zones'),
  getZone: (id) => request('GET', `/dns/zones/${id}`),
  createZone: (b) => request('POST', '/dns/zones', b),
  deleteZone: (id) => request('DELETE', `/dns/zones/${id}`),
  verifyZone: (id) => request('POST', `/dns/zones/${id}/verify`),
  updateZone: (id, b) => request('PATCH', `/dns/zones/${id}`, b),
  exportZone: (id) => request('GET', `/dns/zones/${id}/export`, null, {}, false, (r) => r.text()),
  importZone: (id, b) => request('POST', `/dns/zones/${id}/import`, b),
  refreshZone: (id) => request('POST', `/dns/zones/${id}/refresh`),
  signZone: (id) => request('POST', `/dns/zones/${id}/dnssec`),
  unsignZone: (id) => request('DELETE', `/dns/zones/${id}/dnssec`),
  offerZone: (id, b) => request('POST', `/dns/zones/${id}/transfers`, b),
  getTransfers: () => request('GET', '/dns/transfers'),
  acceptTransfer: (id, key) => request('POST', `/dns/transfers/${id}/accept`, { key }),
  endTransfer: (id) => request('DELETE', `/dns/transfers/${id}`),
  searchRecords: (q) => request('GET', `/dns/recordsets${qs({ q })}`),
  getBlacklists: () => request('GET', '/dns/blacklists'),
  createBlacklist: (b) => request('POST', '/dns/blacklists', b),
  deleteBlacklist: (id) => request('DELETE', `/dns/blacklists/${id}`),
  trustZone: (id, trusted) => request('PATCH', `/dns/zones/${id}`, { trusted }),
  getRecordsets: (zone) => request('GET', `/dns/zones/${zone}/recordsets`),
  createRecordset: (zone, b) => request('POST', `/dns/zones/${zone}/recordsets`, b),
  updateRecordset: (zone, id, b) => request('PUT', `/dns/zones/${zone}/recordsets/${id}`, b),
  deleteRecordset: (zone, id) => request('DELETE', `/dns/zones/${zone}/recordsets/${id}`),
  getSecondaries: (zone) => request('GET', `/dns/zones/${zone}/secondaries`),
  addSecondary: (zone, b) => request('POST', `/dns/zones/${zone}/secondaries`, b),
  deleteSecondary: (zone, id) => request('DELETE', `/dns/zones/${zone}/secondaries/${id}`),
  getLoadBalancers: () => request('GET', '/load-balancer/load-balancers'),
  getLoadBalancer: (id) => request('GET', `/load-balancer/load-balancers/${id}`),
  createLoadBalancer: (b) => request('POST', '/load-balancer/load-balancers', b),
  deleteLoadBalancer: (id) => request('DELETE', `/load-balancer/load-balancers/${id}`),
  getListeners: (lbId) => request('GET', `/load-balancer/load-balancers/${lbId}/listeners`),
  createListener: (lbId, b) => request('POST', `/load-balancer/load-balancers/${lbId}/listeners`, b),
  createPool: (listenerId, b) => request('POST', `/load-balancer/listeners/${listenerId}/pools`, b),
  getPool: (poolId) => request('GET', `/load-balancer/pools/${poolId}`),
  syncPoolMembers: (poolId) => request('POST', `/load-balancer/pools/${poolId}/sync`),
  createHealthMonitor: (poolId, b) => request('POST', `/load-balancer/pools/${poolId}/health-monitors`, b),
  updateLoadBalancer: (id, b) => request('PUT', `/load-balancer/load-balancers/${id}`, b),
  failoverLoadBalancer: (id) => request('POST', `/load-balancer/load-balancers/${id}/failover`),
  getLoadBalancerStats: (id) => request('GET', `/load-balancer/load-balancers/${id}/stats`),
  updateListener: (id, b) => request('PUT', `/load-balancer/listeners/${id}`, b),
  deleteListener: (id) => request('DELETE', `/load-balancer/listeners/${id}`),
  getAllPools: () => request('GET', '/load-balancer/pools'),
  getPools: (lbId) => request('GET', `/load-balancer/pools?load_balancer=${lbId}`),
  updatePool: (id, b) => request('PUT', `/load-balancer/pools/${id}`, b),
  deletePool: (id) => request('DELETE', `/load-balancer/pools/${id}`),
  addPoolMember: (poolId, b) => request('POST', `/load-balancer/pools/${poolId}/members`, b),
  updatePoolMember: (poolId, id, b) => request('PUT', `/load-balancer/pools/${poolId}/members/${id}`, b),
  deletePoolMember: (poolId, id) => request('DELETE', `/load-balancer/pools/${poolId}/members/${id}`),
  updateHealthMonitor: (poolId, b) => request('PUT', `/load-balancer/pools/${poolId}/health-monitors`, b),
  deleteHealthMonitor: (poolId) => request('DELETE', `/load-balancer/pools/${poolId}/health-monitors`),
  getLBCertificates: (lbId) => request('GET', `/load-balancer/load-balancers/${lbId}/certificates`),
  createLBCertificate: (lbId, b) => request('POST', `/load-balancer/load-balancers/${lbId}/certificates`, b),
  updateLBCertificate: (lbId, id, b) => request('PUT', `/load-balancer/load-balancers/${lbId}/certificates/${id}`, b),
  deleteLBCertificate: (lbId, id) => request('DELETE', `/load-balancer/load-balancers/${lbId}/certificates/${id}`),

  // Placement
  getUsages: () => request('GET', '/placement/usages'),
  getProviders: () => request('GET', '/placement/resource-providers'),
  getAllocationCandidates: (resources, opts = {}) => {
    const params = new URLSearchParams({ resources })
    if (opts.required) params.set('required', opts.required)
    if (opts.forbidden) params.set('forbidden', opts.forbidden)
    return request('GET', `/placement/allocation_candidates?${params.toString()}`)
  },
  // Placement — Custom Resource Classes
  getResourceClasses: () => request('GET', '/placement/resource_classes'),
  createResourceClass: (name) => request('PUT', `/placement/resource_classes/${name}`, {}),
  deleteResourceClass: (name) => request('DELETE', `/placement/resource_classes/${name}`),

  // Volume Quotas
  getQuota: (projectId, withUsage = true) =>
    request('GET', `/block-store/os-quota-sets/${projectId}${withUsage ? '?usage=true' : ''}`),
  updateQuota: (projectId, b) => request('PUT', `/block-store/os-quota-sets/${projectId}`, b),

  // XIDE — Cloud IDE workspaces
  getXIDEWorkspaces: () => request('GET', '/xide/workspaces'),
  createXIDEWorkspace: (b) => request('POST', '/xide/workspaces', b),
  deleteXIDEWorkspace: (id) => request('DELETE', `/xide/workspaces/${id}`),

  // Service Catalog
  getServiceCatalog: () => request('GET', '/auth/v3/auth/catalog'),

  // Image upload with progress (returns a Promise that resolves to the image object)
  uploadImageWithProgress(formData, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest()
      xhr.open('POST', `${BASE}/image/images`)
      xhr.withCredentials = true
      xhr.upload.onprogress = (evt) => {
        if (evt.lengthComputable && onProgress) {
          onProgress(Math.round((evt.loaded / evt.total) * 100))
        }
      }
      xhr.onload = () => {
        if (xhr.status === 401) {
          window.dispatchEvent(new CustomEvent('cloudx:session-expired'))
          reject(new Error('Session expired.'))
          return
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          try { resolve(JSON.parse(xhr.responseText)) } catch { resolve({}) }
        } else {
          let detail = `HTTP ${xhr.status}`
          try { detail = errorText(JSON.parse(xhr.responseText).detail) || detail } catch { /* noop */ }
          reject(new Error(detail))
        }
      }
      xhr.onerror = () => reject(new Error('Network error'))
      xhr.send(formData)
    })
  },

  // Managed Kubernetes Engine
  getK8sTemplates: () => request('GET', '/k8s-engine/cluster-templates'),
  createK8sTemplate: (b) => request('POST', '/k8s-engine/cluster-templates', b),
  deleteK8sTemplate: (id) => request('DELETE', `/k8s-engine/cluster-templates/${id}`),
  getK8sClusters: () => request('GET', '/k8s-engine/clusters'),
  getK8sCluster: (id) => request('GET', `/k8s-engine/clusters/${id}`),
  createK8sCluster: (b) => request('POST', '/k8s-engine/clusters', b),
  scaleK8sCluster: (id, b) => request('POST', `/k8s-engine/clusters/${id}/scale`, b),
  deleteK8sCluster: (id, volumes = false) => request('DELETE', `/k8s-engine/clusters/${id}${volumes ? '?volumes=true' : ''}`),
  upgradeK8sCluster: (id, b) => request('POST', `/k8s-engine/clusters/${id}/upgrade`, b),
  replaceK8sNode: (id, node, b) => request('POST', `/k8s-engine/clusters/${id}/nodes/${node}/replace`, b),
  getK8sNodes: (id) => request('GET', `/k8s-engine/clusters/${id}/nodes`),
  getK8sServices: (id) => request('GET', `/k8s-engine/clusters/${id}/services`),
  getK8sVolumes: (id) => request('GET', `/k8s-engine/clusters/${id}/volumes`),
  setK8sAutoscaler: (id, b) => request('PUT', `/k8s-engine/clusters/${id}/autoscaler`, b),
  unsetK8sAutoscaler: (id) => request('DELETE', `/k8s-engine/clusters/${id}/autoscaler`),
  getKubeconfig: (id) => request('GET', `/k8s-engine/clusters/${id}/kubeconfig`),

  // Orchestration & Auto Scaling
  getScalingGroups: () => request('GET', '/orchestration/scaling-groups'),
  getScalingGroup: (id) => request('GET', `/orchestration/scaling-groups/${id}`),
  updateScalingGroup: (id, b) => request('PATCH', `/orchestration/scaling-groups/${id}`, b),
  scaleGroup: (id, n) => request('POST', `/orchestration/scaling-groups/${id}/scale`, { desired_instances: n }),
  getScalingGroupTemplates: (id) => request('GET', `/orchestration/scaling-groups/${id}/templates`),
  refreshGroup: (id, atOnce) => request('POST', `/orchestration/scaling-groups/${id}/refresh`, atOnce ? { at_once: atOnce } : {}),
  cancelGroupRefresh: (id) => request('DELETE', `/orchestration/scaling-groups/${id}/refresh`),
  protectGroupServer: (id, server, on) => request('PUT', `/orchestration/scaling-groups/${id}/instances/${server}`, { protected: on }),
  attachToGroup: (id, server, on) => request('POST', `/orchestration/scaling-groups/${id}/attach`, { server, protected: on }),
  detachFromGroup: (id, server, replace) => request('POST', `/orchestration/scaling-groups/${id}/detach`, { server, replace }),
  createScalingGroup: (b) => request('POST', '/orchestration/scaling-groups', b),
  getGroupSchedules: (id) => request('GET', `/orchestration/scaling-groups/${id}/schedules`),
  createGroupSchedule: (id, b) => request('POST', `/orchestration/scaling-groups/${id}/schedules`, b),
  deleteGroupSchedule: (id, schedule) => request('DELETE', `/orchestration/scaling-groups/${id}/schedules/${schedule}`),
  getGroupWebhooks: (id) => request('GET', `/orchestration/scaling-groups/${id}/webhooks`),
  createGroupWebhook: (id, b) => request('POST', `/orchestration/scaling-groups/${id}/webhooks`, b),
  deleteGroupWebhook: (id, webhook) => request('DELETE', `/orchestration/scaling-groups/${id}/webhooks/${webhook}`),
  deleteScalingGroup: (id, keepServers) => request('DELETE', `/orchestration/scaling-groups/${id}${keepServers ? '?keep_servers=true' : ''}`),
  scaleOutGroup: (id) => request('POST', `/orchestration/scaling-groups/${id}/scale-out`, {}),
  scaleInGroup: (id) => request('POST', `/orchestration/scaling-groups/${id}/scale-in`, {}),
  getScalingGroupInstances: (id) => request('GET', `/orchestration/scaling-groups/${id}/instances`),
  getScalingGroupHistory: (id) => request('GET', `/orchestration/scaling-groups/${id}/history`),

  // Key Manager / Secrets Vault
  getSecrets: () => allPages((_, offset) => request('GET', `/key-manager/secrets${qs({ limit: PAGE, offset })}`)),
  getSecret: (id) => request('GET', `/key-manager/secrets/${id}`),
  createSecret: (b) => request('POST', '/key-manager/secrets', b),
  setSecretPayload: (id, b) => request('PUT', `/key-manager/secrets/${id}`, b),
  deleteSecret: (id, force = false) => request('DELETE', `/key-manager/secrets/${id}${force ? '?force=true' : ''}`),
  setSecretMetadata: (id, metadata) => request('PUT', `/key-manager/secrets/${id}/metadata`, { metadata }),
  getSecretAcl: (id) => request('GET', `/key-manager/secrets/${id}/acl`),
  setSecretAcl: (id, b) => request('PUT', `/key-manager/secrets/${id}/acl`, b),
  deleteSecretAcl: (id) => request('DELETE', `/key-manager/secrets/${id}/acl`),
  getSecretConsumers: (id) => request('GET', `/key-manager/secrets/${id}/consumers`),
  createOrder: (b) => request('POST', '/key-manager/orders', b),
  getSecretContainers: () => allPages((_, offset) => request('GET', `/key-manager/containers${qs({ limit: PAGE, offset })}`)),
  createSecretContainer: (b) => request('POST', '/key-manager/containers', b),
  deleteSecretContainer: (id, force = false) => request('DELETE', `/key-manager/containers/${id}${force ? '?force=true' : ''}`),
  getContainerAcl: (id) => request('GET', `/key-manager/containers/${id}/acl`),
  setContainerAcl: (id, b) => request('PUT', `/key-manager/containers/${id}/acl`, b),
  deleteContainerAcl: (id) => request('DELETE', `/key-manager/containers/${id}/acl`),
  getContainerConsumers: (id) => request('GET', `/key-manager/containers/${id}/consumers`),

  // Advanced Networking — VPC Peering
  getVpcPeerings: () => request('GET', '/networking/vpc-peerings'),
  createVpcPeering: (routerId, b) => request('POST', `/networking/routers/${routerId}/peering`, b),
  deleteVpcPeering: (id) => request('DELETE', `/networking/vpc-peerings/${id}`),

  // Advanced Networking — BGP Peers
  getBgpPeers: () => request('GET', '/networking/bgp-peers'),
  createBgpPeer: (b) => request('POST', '/networking/bgp-peers', b),
  deleteBgpPeer: (id) => request('DELETE', `/networking/bgp-peers/${id}`),
  syncBgpPeerConfig: (id) => request('POST', `/networking/bgp-peers/${id}/sync-config`, {}),

  // Advanced Networking — VPN Gateways & Policies
  getVpnSiteConnections: () => request('GET', '/networking/vpn/site-connections'),
  createVpnSiteConnection: (b) => request('POST', '/networking/vpn/site-connections', b),
  deleteVpnSiteConnection: (id) => request('DELETE', `/networking/vpn/site-connections/${id}`),
  getVpnIkePolicies: () => request('GET', '/networking/vpn/ikepolicies'),
  createVpnIkePolicy: (b) => request('POST', '/networking/vpn/ikepolicies', b),
  deleteVpnIkePolicy: (id) => request('DELETE', `/networking/vpn/ikepolicies/${id}`),
  getVpnIpsecPolicies: () => request('GET', '/networking/vpn/ipsecpolicies'),
  createVpnIpsecPolicy: (b) => request('POST', '/networking/vpn/ipsecpolicies', b),
  deleteVpnIpsecPolicy: (id) => request('DELETE', `/networking/vpn/ipsecpolicies/${id}`),

  // Telemetry & Metrics
  getTelemetryMetrics: (params = {}) => request('GET', `/telemetry/metrics${qs(params)}`),
  getTelemetryStats: (params = {}) => request('GET', `/telemetry/stats${qs(params)}`),
  getTelemetrySeries: (params = {}) => request('GET', `/telemetry/series${qs(params)}`),
  getMetricTypes: () => request('GET', '/telemetry/metric-types'),
  getInstanceStats: (instanceId, params = {}) => request('GET', `/telemetry/instances/${instanceId}/stats${qs(params)}`),

  // Billing & Invoices
  getCosts: (params = {}) => request('GET', `/billing/costs${qs(params)}`),
  getBudgets: () => request('GET', '/billing/budgets'),
  createBudget: (b) => request('POST', '/billing/budgets', b),
  updateBudget: (id, b) => request('PATCH', `/billing/budgets/${id}`, b),
  deleteBudget: (id) => request('DELETE', `/billing/budgets/${id}`),
  getBudgetDeliveries: (id) => request('GET', `/billing/budgets/${id}/deliveries`),
  getBillingSettings: () => request('GET', '/billing/settings'),
  updateBillingSettings: (b) => request('PATCH', '/billing/settings', b),
  getRatingSheets: (params = {}) => request('GET', `/billing/rating-sheets${qs(params)}`),
  createRatingSheet: (b) => request('POST', '/billing/rating-sheets', b),
  updateRatingSheet: (id, b) => request('PATCH', `/billing/rating-sheets/${id}`, b),
  getRates: (id) => request('GET', `/billing/rating-sheets/${id}/rates`),
  deleteRate: (id, rateId) => request('DELETE', `/billing/rating-sheets/${id}/rates/${rateId}`),
  getUsage: (params = {}) => request('GET', `/billing/usage${qs(params)}`),
  getInvoices: (params = {}) => request('GET', `/billing/invoices${qs(params)}`),
  getInvoice: (id) => request('GET', `/billing/invoices/${id}`),
  createInvoice: (b) => request('POST', `/billing/invoices${qs(b || {})}`),
  invoiceStep: (id, step) => request('POST', `/billing/invoices/${id}/${step}`),   // issue, pay, void
  getInvoiceCsv: (id) => request('GET', `/billing/invoices/${id}/csv`, null, {}, false, (r) => r.text()),
  downloadInvoicePdf: (id) => request('POST', `/billing/invoices/${id}/pdf`),

  // Audit Event Logs & Subscriptions
  getEventLogs: (params = {}) => request('GET', `/event/events/logs${qs(params)}`),
  getEventTypes: () => request('GET', '/event/events/types'),
  getEventSubscriptions: (params = {}) => request('GET', `/event/events/subscriptions${qs(params)}`),
  createEventSubscription: (b) => request('POST', '/event/events/subscriptions', b),
  updateEventSubscription: (id, b) => request('PATCH', `/event/events/subscriptions/${id}`, b),
  deleteEventSubscription: (id) => request('DELETE', `/event/events/subscriptions/${id}`),
  getEventDeliveries: (params = {}) => request('GET', `/event/events/deliveries${qs(params)}`),
  retryEventDelivery: (id) => request('POST', `/event/events/deliveries/${id}/retry`),

  // Orchestration - Stacks (Heat-like)
  getStacks: () => request('GET', '/orchestration/stacks'),
  getStack: (id) => request('GET', `/orchestration/stacks/${id}`),
  getStackResources: (id) => request('GET', `/orchestration/stacks/${id}/resources`),
  getStackEvents: (id) => request('GET', `/orchestration/stacks/${id}/events`),
  getStackTemplate: (id) => request('GET', `/orchestration/stacks/${id}/template`),
  previewStack: (b) => request('POST', '/orchestration/stacks/preview', b),
  createStack: (b) => request('POST', '/orchestration/stacks', b),
  updateStack: (id, b) => request('PUT', `/orchestration/stacks/${id}`, b),
  deleteStack: (id) => request('DELETE', `/orchestration/stacks/${id}`),
  previewStackUpdate: (id, b) => request('POST', `/orchestration/stacks/${id}/preview`, b),
  checkStack: id => request('POST', `/orchestration/stacks/${id}/check`),
  stackAction: (id, action) => request('POST', `/orchestration/stacks/${id}/actions`, { [action]: null }),

  // Telemetry - Alarms
  getAlarms: () => request('GET', '/telemetry/alarms'),
  getAlarmHistory: (id) => request('GET', `/telemetry/alarms/${id}/history`),
  getAlarmDeliveries: (id) => request('GET', `/telemetry/alarms/${id}/deliveries`),
  updateAlarm: (id, b) => request('PATCH', `/telemetry/alarms/${id}`, b),
  createAlarm: (b) => request('POST', '/telemetry/alarms', b),
  deleteAlarm: (id) => request('DELETE', `/telemetry/alarms/${id}`),

  // Auth - Role assignments (project x user x role)
  getRoleAssignments: (params = {}) => request('GET', `/auth/role-assignments${qs(params)}`),
  assignRole: (project, user, role) => request('PUT', `/auth/projects/${project}/users/${user}/roles/${role}`),
  unassignRole: (project, user, role) => request('DELETE', `/auth/projects/${project}/users/${user}/roles/${role}`),

  // Load Balancer - L7 policies and rules
  getL7Policies: (listenerId) => request('GET', `/load-balancer/listeners/${listenerId}/l7policies`),
  createL7Policy: (listenerId, b) => request('POST', `/load-balancer/listeners/${listenerId}/l7policies`, b),
  updateL7Policy: (id, b) => request('PUT', `/load-balancer/l7policies/${id}`, b),
  deleteL7Policy: (id) => request('DELETE', `/load-balancer/l7policies/${id}`),
  createL7Rule: (policyId, b) => request('POST', `/load-balancer/l7policies/${policyId}/rules`, b),
  updateL7Rule: (policyId, ruleId, b) => request('PUT', `/load-balancer/l7policies/${policyId}/rules/${ruleId}`, b),
  deleteL7Rule: (policyId, ruleId) => request('DELETE', `/load-balancer/l7policies/${policyId}/rules/${ruleId}`),

  // Hypervisors & Compute Nodes
  getComputeNodes: () => request('GET', '/placement/compute_nodes'),
}



