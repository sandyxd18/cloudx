/* What a load balancer can do depends on its type: an NLB is OVN, which only passes packets on; an ALB is HAProxy. */

export const STATUS = {
  ACTIVE: 'success', PENDING_CREATE: 'in-progress', PENDING_UPDATE: 'in-progress', PENDING_DELETE: 'in-progress', ERROR: 'error',
  ONLINE: 'success', OFFLINE: 'stopped', DEGRADED: 'warning',
}

export const isPending = lb => !!lb?.provisioning_status?.startsWith('PENDING_')

const pick = labels => value => ({ value, label: labels[value] || value })
const algorithm = pick({ ROUND_ROBIN: 'Round Robin', LEAST_CONNECTIONS: 'Least Connections', SOURCE_IP: 'Source IP' })
const plain = pick({})

/* The first of each list is the default. */
export const protocols = type => (type === 'ALB' ? ['HTTP', 'HTTPS', 'TCP'] : ['TCP', 'UDP']).map(plain)
export const algorithms = type => (type === 'ALB' ? ['ROUND_ROBIN', 'LEAST_CONNECTIONS', 'SOURCE_IP'] : ['ROUND_ROBIN', 'SOURCE_IP']).map(algorithm)
export const monitors = (type, protocol) => (type === 'ALB' ? ['TCP', 'HTTP', 'HTTPS'] : [protocol === 'UDP' ? 'UDP' : 'TCP']).map(plain)

/* `chosen` when the list has it, else the default: after a change of the type or the protocol. */
export const keep = (options, chosen) => options.find(o => o.value === chosen?.value) || options[0]

export const addressOf = server => server.ip_address || (server.addresses && Object.values(server.addresses)[0]?.[0]?.addr) || null

/* All of it or nothing: when a part is refused, the load balancer goes again, so that a second try does not leave two. */
export async function createAll(api, { lb, certificate, listener, pool, monitor }) {
  const made = await api.createLoadBalancer(lb)
  try {
    const cert = certificate && await api.createLBCertificate(made.id, certificate)
    const ls = await api.createListener(made.id, cert ? { ...listener, certificate_id: cert.id } : listener)
    const p = await api.createPool(ls.id, pool)
    if (monitor) await api.createHealthMonitor(p.id, monitor)
  } catch (e) {
    await api.deleteLoadBalancer(made.id).catch(() => {})
    throw e
  }
  return made
}

/* ── Forms ─────────────────────────────────────────────────────────────────────
   A form is a list of fields: {key, label, kind, options, hint, required, start, when(values)}. Kinds: text, number, select, many, lines, pem, bool.
   The values of a form are texts, lists and booleans; `bodyOf` makes the request of them. */

const HTTP = ['HTTP', 'HTTPS']
const isHttp = v => HTTP.includes(v.protocol)
const isTls = v => v.protocol === 'HTTPS'
const none = label => ({ value: '', label })
const named = certs => certs.map(c => ({ value: c.id, label: c.dns_names?.length ? `${c.name} (${c.dns_names[0]})` : c.name }))

export const TOPOLOGIES = [
  { value: 'ACTIVE_STANDBY', label: 'Two nodes', description: 'The standby has the address 3 to 4 seconds after a node is lost' },
  { value: 'SINGLE', label: 'One node', description: 'Starts on another node after 30 seconds' },
]

export function balancerFields(lb) {
  const name = { key: 'name', label: 'Name', required: true }
  if (lb.lb_type !== 'ALB') return [name]
  return [name,
    { key: 'topology', label: 'Topology', kind: 'select', options: TOPOLOGIES, hint: 'A change interrupts the load balancer for up to 10 seconds.' },
    ...(lb.managed_security_group ? [] : [{ key: 'managed_security_group', label: 'Let the security group follow the listeners', kind: 'bool', hint: 'There is no way back. Two nodes need it.' }]),
  ]
}

export function listenerFields({ type, certificates = [], pools = [], edit = false }) {
  const life = edit ? [] : [
    { key: 'protocol', label: 'Protocol', kind: 'select', options: protocols(type) },
    { key: 'protocol_port', label: 'Port', kind: 'number', start: '80', required: true },
  ]
  const target = edit ? [{ key: 'default_pool_id', label: 'Default pool', kind: 'select', options: [none('None'), ...pools.map(p => ({ value: p.id, label: p.name }))] }] : []
  const fields = [{ key: 'name', label: 'Name', required: true }, ...life, ...target]
  if (type !== 'ALB') return fields
  const seconds = usual => ({ kind: 'number', constraint: `1 to 86400 seconds. Empty: ${usual}` })
  const certs = named(certificates)
  return [...fields,
    { key: 'certificate_id', label: 'Certificate', kind: 'select', options: [none('Choose a certificate'), ...certs], when: isTls, required: true, hint: 'Add one on the Certificates tab first.' },
    { key: 'sni_certificate_ids', label: 'Certificates for other names', kind: 'many', options: certs, when: isTls },
    { key: 'tls_min_version', label: 'Oldest TLS version', kind: 'select', options: ['1.2', '1.3'].map(plain), when: isTls },
    { key: 'http2', label: 'Offer HTTP/2', kind: 'bool', start: true, when: isTls },
    { key: 'tls_ciphers', label: 'Ciphers', kind: 'lines', when: isTls, hint: 'One on each line. Empty: those of OpenSSL.' },
    { key: 'client_authentication', label: 'Client certificates', kind: 'select', options: ['NONE', 'OPTIONAL', 'MANDATORY'].map(pick({ NONE: 'Not asked for', OPTIONAL: 'Optional', MANDATORY: 'Mandatory' })), when: isTls },
    { key: 'client_ca_pem', label: 'CA of the clients', kind: 'pem', when: v => isTls(v) && v.client_authentication !== 'NONE' },
    { key: 'client_crl_pem', label: 'Revoked client certificates (CRL)', kind: 'pem', when: v => isTls(v) && v.client_authentication !== 'NONE' },
    { key: 'allowed_cidrs', label: 'Who may connect', kind: 'lines', hint: 'CIDRs, one on each line. Empty: everybody.' },
    { key: 'insert_headers', label: 'Headers for the members', kind: 'many', options: ['X-Forwarded-Proto', 'X-Forwarded-Port'].map(plain), when: isHttp },
    { key: 'connection_limit', label: 'Connections at a time', kind: 'number', constraint: '1 to 100000. Empty: 4096' },
    { key: 'timeout_client', label: 'Client timeout', ...seconds(30) },
    { key: 'timeout_server', label: 'Member timeout', ...seconds(30) },
    { key: 'timeout_connect', label: 'Connect timeout', ...seconds(5) },
  ]
}

export function poolFields({ type, protocol }) {
  const fields = [
    { key: 'name', label: 'Name', required: true },
    { key: 'lb_algorithm', label: 'Algorithm', kind: 'select', options: algorithms(type) },
    { key: 'protocol_port', label: 'Port of new members', kind: 'number', start: '80', required: true },
  ]
  if (type !== 'ALB') return fields
  return [...fields,
    { key: 'persistence', label: 'A client stays on its member', kind: 'select', options: [none('No'), ...(HTTP.includes(protocol) ? [{ value: 'COOKIE', label: 'By a cookie' }] : []), { value: 'SOURCE_IP', label: 'By its address' }] },
    { key: 'cookie_name', label: 'Name of the cookie', when: v => v.persistence === 'COOKIE', constraint: 'Empty: CLOUDXLB' },
    { key: 'persistence_timeout', label: 'Remembered for', kind: 'number', when: v => v.persistence === 'SOURCE_IP', constraint: 'Seconds. Empty: 1800' },
    { key: 'proxy_protocol', label: 'PROXY protocol', kind: 'select', options: [none('No'), plain('V1'), plain('V2')], hint: 'The members must understand it.' },
    { key: 'member_tls', label: 'TLS to the members', kind: 'bool' },
    { key: 'member_ca_pem', label: 'CA of the members', kind: 'pem', when: v => v.member_tls, hint: 'Without it any certificate is taken.' },
    { key: 'member_tls_name', label: 'Name in their certificates', when: v => v.member_tls },
  ]
}

export const flatPool = pool => ({ ...pool, persistence: pool.session_persistence?.type || '', cookie_name: pool.session_persistence?.cookie_name, persistence_timeout: pool.session_persistence?.timeout })

export function memberFields({ type, edit = false }) {
  const where = edit ? [] : [{ key: 'address', label: 'Address', required: true }, { key: 'protocol_port', label: 'Port', kind: 'number', constraint: 'Empty: the port of the pool' }]
  const fields = [...where, { key: 'name', label: 'Name' }, { key: 'weight', label: 'Weight', kind: 'number', start: '1', required: true, constraint: type === 'ALB' ? '0 to 256; 0 gets no new connections' : '0 or 1; 0 gets no connections' }]
  if (type !== 'ALB') return fields
  return [...fields,
    { key: 'backup', label: 'Only when all others are down', kind: 'bool' },
    { key: 'monitor_address', label: 'Check this address instead' },
    { key: 'monitor_port', label: 'Check this port instead', kind: 'number' },
  ]
}

export function monitorFields({ type, protocol }) {
  const asks = v => HTTP.includes(v.type)
  return [
    { key: 'type', label: 'Type', kind: 'select', options: monitors(type, protocol) },
    { key: 'delay', label: 'Seconds between two checks', kind: 'number', start: '5', required: true },
    { key: 'timeout', label: 'Seconds to answer', kind: 'number', start: '5', required: true, constraint: 'Not longer than the time between two checks' },
    { key: 'max_retries', label: 'Failures until a member is down', kind: 'number', start: '3', required: true },
    { key: 'url_path', label: 'Path', start: '/', when: asks, otherwise: '/' },
    { key: 'http_method', label: 'Method', kind: 'select', options: ['GET', 'HEAD', 'OPTIONS', 'POST', 'PUT'].map(plain), when: asks, otherwise: 'GET' },
    { key: 'expected_codes', label: 'Codes of a healthy member', when: asks, otherwise: null, constraint: 'Such as 200-204,301. Empty: 200 to 399' },
  ]
}

export function certificateFields({ containers = [], edit = false }) {
  const pasted = v => v.source !== 'container'
  const theirs = containers.filter(c => c.container_type === 'certificate').map(c => ({ value: c.id, label: c.name }))
  return [
    { key: 'source', label: 'Where the certificate is', kind: 'select', options: [{ value: 'pem', label: 'Paste PEM texts' }, { value: 'container', label: 'Certificate container of key-manager' }], local: true },
    { key: 'name', label: 'Name of the certificate', required: pasted },
    { key: 'container_id', label: 'Container', kind: 'select', options: [none('Choose a container'), ...theirs], when: v => !pasted(v), required: true },
    { key: 'certificate_pem', label: 'Certificate', kind: 'pem', when: pasted, required: !edit, hint: 'The certificate first, then its chain.' },
    { key: 'private_key_pem', label: 'Private key', kind: 'pem', when: pasted, required: !edit, hint: 'Without a passphrase. It is kept in key-manager and not shown again.' },
  ]
}

/** What a form starts with: of `row`, or empty. */
export function initial(fields, row = {}) {
  return Object.fromEntries(fields.map(f => {
    const has = row[f.key]
    if (f.kind === 'pem') return [f.key, '']
    if (f.kind === 'bool') return [f.key, has ?? f.start ?? false]
    if (f.kind === 'many') return [f.key, has || []]
    if (f.kind === 'lines') return [f.key, (has || []).join('\n')]
    if (f.kind === 'select') return [f.key, has ?? f.start ?? f.options[0]?.value ?? '']
    return [f.key, has === null || has === undefined ? (Object.keys(row).length ? '' : f.start || '') : String(has)]
  }))
}

function valueOf(field, value) {
  if (field.kind === 'bool') return !!value
  const list = field.kind === 'lines' ? value.split(/[\s,]+/).filter(Boolean) : value
  if (Array.isArray(list)) return list.length ? list : null
  const text = String(list ?? '').trim()
  if (!text) return null
  return field.kind === 'number' ? Number(text) : text
}

const visible = (fields, values) => fields.filter(f => !f.when || f.when(values))

/** The labels of what has to be filled in. */
export const missing = (fields, values) => visible(fields, values)
  .filter(f => (typeof f.required === 'function' ? f.required(values) : f.required) && valueOf(f, values[f.key]) === null).map(f => f.label)

/** The request. Without `row`: what was filled in. With it: what differs, and null for what was emptied. */
export function bodyOf(fields, given, row) {
  const values = row ? { ...row, ...given } : given
  const body = {}
  const start = initial(fields, row)
  for (const f of fields) {
    if (f.local) continue
    const seen = !f.when || f.when(values)
    if (!seen && (!row || f.otherwise === undefined)) continue
    const now = seen ? valueOf(f, values[f.key]) : f.otherwise
    if (f.kind === 'pem' || !row) {
      if (now !== null && !(f.kind === 'bool' && now === start[f.key])) body[f.key] = now
    } else if (JSON.stringify(now) !== JSON.stringify(valueOf(f, start[f.key]))) body[f.key] = now
  }
  return body
}

export function poolBody(fields, values, row) {
  const { persistence, cookie_name, persistence_timeout, ...body } = bodyOf(fields, values, row && flatPool(row))
  if ([persistence, cookie_name, persistence_timeout].every(x => x === undefined)) return body
  const name = values.cookie_name.trim()
  const seconds = values.persistence_timeout.trim()
  body.session_persistence = !values.persistence ? null
    : values.persistence === 'COOKIE' ? { type: 'COOKIE', ...(name ? { cookie_name: name } : {}) }
      : { type: 'SOURCE_IP', ...(seconds ? { timeout: Number(seconds) } : {}) }
  return body
}

/** `pools`: for the name of the pool of a member; the same address can be in several. */
export const statRows = (stats, pools = []) => [
  { ...stats, kind: 'Load balancer', label: 'Total' },
  ...stats.listeners.map(l => ({ ...l, kind: 'Listener', label: `${l.name} (:${l.protocol_port})` })),
  ...stats.members.map(m => ({ ...m, kind: 'Member', label: `${m.name || m.address} (:${m.protocol_port})${pools.some(p => p.id === m.pool_id) ? ` in ${pools.find(p => p.id === m.pool_id).name}` : ''}` })),
]
