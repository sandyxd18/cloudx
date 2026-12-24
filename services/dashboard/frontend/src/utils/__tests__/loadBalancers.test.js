import test from 'node:test'
import assert from 'node:assert/strict'
import {
  STATUS, addressOf, algorithms, balancerFields, bodyOf, certificateFields, createAll, flatPool, initial, isPending, keep, listenerFields, memberFields, missing, monitorFields, monitors,
  poolBody, poolFields, protocols, statRows,
} from '../loadBalancers.js'

const values = options => options.map(o => o.value)

test('an NLB is offered only what OVN does', () => {
  assert.deepEqual(values(protocols('NLB')), ['TCP', 'UDP'])
  assert.deepEqual(values(algorithms('NLB')), ['ROUND_ROBIN', 'SOURCE_IP'])
  assert.deepEqual(values(monitors('NLB', 'TCP')), ['TCP'])
  assert.deepEqual(values(monitors('NLB', 'UDP')), ['UDP'])
})

test('an ALB is checked with TCP unless one chooses HTTP', () => {
  assert.deepEqual(values(monitors('ALB', 'HTTP')), ['TCP', 'HTTP', 'HTTPS'])
  assert.deepEqual(algorithms('ALB')[1], { value: 'LEAST_CONNECTIONS', label: 'Least Connections' })
})

test('a choice stays when it is still possible', () => {
  assert.equal(keep(protocols('ALB'), { value: 'TCP' }).value, 'TCP')
  assert.equal(keep(protocols('ALB'), { value: 'UDP' }).value, 'HTTP')
  assert.equal(keep(protocols('NLB'), undefined).value, 'TCP')
})

test('what is still going on', () => {
  for (const s of ['PENDING_CREATE', 'PENDING_UPDATE', 'PENDING_DELETE']) {
    assert.equal(isPending({ provisioning_status: s }), true)
    assert.equal(STATUS[s], 'in-progress')
  }
  for (const lb of [null, { provisioning_status: 'ACTIVE' }, { provisioning_status: 'ERROR' }]) assert.equal(isPending(lb), false)
})

test('the address of a server', () => {
  assert.equal(addressOf({ ip_address: '10.0.0.1' }), '10.0.0.1')
  assert.equal(addressOf({ addresses: { n: [{ addr: '10.0.0.2' }] } }), '10.0.0.2')
  assert.equal(addressOf({ addresses: {} }), null)
})

const fake = (refuses = {}) => {
  const calls = []
  const answer = (name, value) => async (...args) => {
    calls.push([name, ...args])
    if (refuses[name]) throw new Error(refuses[name])
    return value
  }
  return {
    calls, createLoadBalancer: answer('lb', { id: 'lb1' }), createListener: answer('listener', { id: 'ls1' }), createPool: answer('pool', { id: 'p1' }),
    createLBCertificate: answer('certificate', { id: 'c1' }), createHealthMonitor: answer('monitor', {}), deleteLoadBalancer: answer('delete', null),
  }
}

test('createAll makes every part', async () => {
  const api = fake()
  assert.deepEqual(await createAll(api, { lb: 1, listener: 2, pool: 3, monitor: 4 }), { id: 'lb1' })
  assert.deepEqual(api.calls, [['lb', 1], ['listener', 'lb1', 2], ['pool', 'ls1', 3], ['monitor', 'p1', 4]])
})

test('createAll leaves nothing when a part is refused, and says why', async () => {
  const api = fake({ monitor: 'no', delete: 'other' })
  await assert.rejects(createAll(api, { monitor: {} }), /^Error: no$/)
  assert.deepEqual(api.calls.at(-1), ['delete', 'lb1'])
})

test('createAll gives the listener the certificate that it made', async () => {
  const api = fake()
  await createAll(api, { lb: 1, certificate: { name: 'c' }, listener: { protocol: 'HTTPS' }, pool: 3 })
  assert.deepEqual(api.calls.slice(1, 3), [['certificate', 'lb1', { name: 'c' }], ['listener', 'lb1', { protocol: 'HTTPS', certificate_id: 'c1' }]])
})

const shown = (fields, v) => fields.filter(f => !f.when || f.when(v)).map(f => f.key)

test('a listener shows what its protocol has', () => {
  const alb = listenerFields({ type: 'ALB', certificates: [{ id: 'c1', name: 'www', dns_names: ['a.test'] }] })
  assert.deepEqual(shown(listenerFields({ type: 'NLB' }), { protocol: 'TCP' }), ['name', 'protocol', 'protocol_port'])
  assert.ok(!shown(alb, { protocol: 'TCP' }).includes('insert_headers') && shown(alb, { protocol: 'HTTP' }).includes('insert_headers'))
  assert.ok(!shown(alb, { protocol: 'HTTP' }).includes('certificate_id') && shown(alb, { protocol: 'HTTPS' }).includes('certificate_id'))
  assert.ok(shown(alb, { protocol: 'HTTPS', client_authentication: 'MANDATORY' }).includes('client_ca_pem'))
  assert.equal(alb.find(f => f.key === 'certificate_id').options[1].label, 'www (a.test)')
  assert.ok(!shown(listenerFields({ type: 'ALB', edit: true }), { protocol: 'HTTP' }).includes('protocol_port'))   // of its life
})

test('only what was filled in is sent for a new one', () => {
  const fields = listenerFields({ type: 'ALB' })
  const v = { ...initial(fields), name: ' web ', protocol_port: '8080', allowed_cidrs: '10.0.0.0/8\n\n 192.0.2.0/24, 198.51.100.0/24 ', tls_ciphers: 'X' }
  assert.deepEqual(bodyOf(fields, v), { name: 'web', protocol: 'HTTP', protocol_port: 8080, allowed_cidrs: ['10.0.0.0/8', '192.0.2.0/24', '198.51.100.0/24'] })
  assert.deepEqual(bodyOf(fields, { ...initial(fields), name: 'x', protocol: 'HTTPS', http2: false }), 
    { name: 'x', protocol: 'HTTPS', protocol_port: 80, http2: false, tls_min_version: '1.2', client_authentication: 'NONE' })
})

test('only what was changed is sent for one that is there, null for what was emptied', () => {
  const row = { name: 'web', protocol: 'HTTPS', certificate_id: 'c1', client_authentication: 'NONE', connection_limit: 100, timeout_client: null, allowed_cidrs: ['10.0.0.0/8'],
    insert_headers: null, sni_certificate_ids: ['c2'], tls_min_version: '1.2', http2: true }
  const fields = listenerFields({ type: 'ALB', edit: true })
  const v = initial(fields, row)
  assert.deepEqual(bodyOf(fields, v, row), {})
  assert.deepEqual(bodyOf(fields, { ...v, connection_limit: '', allowed_cidrs: '', timeout_client: '60', http2: false, sni_certificate_ids: [] }, row),
    { connection_limit: null, allowed_cidrs: null, timeout_client: 60, http2: false, sni_certificate_ids: null })
})

test('a PEM text is never shown, and empty means the one that is there', () => {
  const fields = listenerFields({ type: 'ALB', edit: true })
  const row = { protocol: 'HTTPS', client_authentication: 'OPTIONAL' }
  const v = initial(fields, row)
  assert.equal(v.client_ca_pem, '')
  assert.deepEqual(bodyOf(fields, { ...v, client_ca_pem: 'PEM' }, row), { client_ca_pem: 'PEM' })
})

test('session persistence is one thing for the API', () => {
  const row = { name: 'p', lb_algorithm: 'ROUND_ROBIN', protocol_port: 80, session_persistence: { type: 'SOURCE_IP', timeout: 60 }, member_tls: false }
  const fields = poolFields({ type: 'ALB', protocol: 'HTTP' })
  const v = initial(fields, flatPool(row))
  assert.equal(v.persistence, 'SOURCE_IP')
  assert.deepEqual(poolBody(fields, v, row), {})
  assert.deepEqual(poolBody(fields, { ...v, persistence_timeout: '90' }, row), { session_persistence: { type: 'SOURCE_IP', timeout: 90 } })
  assert.deepEqual(poolBody(fields, { ...v, persistence: 'COOKIE', cookie_name: 'SID' }, row), { session_persistence: { type: 'COOKIE', cookie_name: 'SID' } })
  assert.deepEqual(poolBody(fields, { ...v, persistence: '' }, row), { session_persistence: null })
  assert.deepEqual(poolBody(fields, { ...initial(fields), name: 'n' }), { name: 'n', lb_algorithm: 'ROUND_ROBIN', protocol_port: 80 })
  assert.deepEqual(shown(poolFields({ type: 'NLB', protocol: 'TCP' }), {}), ['name', 'lb_algorithm', 'protocol_port'])
  assert.ok(fields.find(f => f.key === 'persistence').options.some(o => o.value === 'COOKIE'))
  assert.ok(!poolFields({ type: 'ALB', protocol: 'TCP' }).find(f => f.key === 'persistence').options.some(o => o.value === 'COOKIE'))
})

test('members and monitors of an NLB have what OVN does', () => {
  assert.deepEqual(shown(memberFields({ type: 'NLB' }), {}), ['address', 'protocol_port', 'name', 'weight'])
  assert.deepEqual(shown(memberFields({ type: 'ALB', edit: true }), {}), ['name', 'weight', 'backup', 'monitor_address', 'monitor_port'])
  assert.ok(!shown(monitorFields({ type: 'ALB', protocol: 'HTTP' }), { type: 'TCP' }).includes('url_path'))
  assert.ok(shown(monitorFields({ type: 'ALB', protocol: 'HTTP' }), { type: 'HTTP' }).includes('expected_codes'))
})

test('from HTTP back to TCP a monitor forgets its path', () => {
  const row = { type: 'HTTP', delay: 5, timeout: 5, max_retries: 3, url_path: '/health', http_method: 'HEAD', expected_codes: '200' }
  const fields = monitorFields({ type: 'ALB', protocol: 'HTTP' })
  assert.deepEqual(bodyOf(fields, { ...initial(fields, row), type: 'TCP' }, row), { type: 'TCP', url_path: '/', http_method: 'GET', expected_codes: null })
})

test('a certificate is pasted or comes from key-manager', () => {
  const fields = certificateFields({ containers: [{ id: 'k1', name: 'www', container_type: 'certificate' }, { id: 'k2', name: 'x', container_type: 'generic' }] })
  const v = initial(fields)
  assert.deepEqual(missing(fields, v), ['Name of the certificate', 'Certificate', 'Private key'])
  assert.deepEqual(bodyOf(fields, { ...v, source: 'container', container_id: 'k1' }), { container_id: 'k1' })
  assert.deepEqual(fields.find(f => f.key === 'container_id').options.map(o => o.value), ['', 'k1'])
  assert.deepEqual(bodyOf(fields, { ...v, name: 'n', certificate_pem: 'C', private_key_pem: 'K' }), { name: 'n', certificate_pem: 'C', private_key_pem: 'K' })
  const edit = certificateFields({ edit: true })
  assert.deepEqual(missing(edit, initial(edit, { name: 'n' })), [])   // a new name alone
})

test('what of a load balancer can change', () => {
  assert.deepEqual(balancerFields({ lb_type: 'NLB' }).map(f => f.key), ['name'])
  assert.deepEqual(balancerFields({ lb_type: 'ALB', managed_security_group: true }).map(f => f.key), ['name', 'topology'])
  assert.deepEqual(balancerFields({ lb_type: 'ALB', managed_security_group: false }).map(f => f.key), ['name', 'topology', 'managed_security_group'])
})

test('statistics as rows', () => {
  const n = { requests: 1 }
  const rows = statRows({ id: 'lb', ...n, listeners: [{ id: 'l', name: 'http', protocol_port: 80, ...n }], members: [{ id: 'm', name: null, pool_id: 'p', address: '10.0.0.7', protocol_port: 81, ...n }] }, [{ id: 'p', name: 'web' }])
  assert.deepEqual(rows.map(r => [r.kind, r.label, r.requests]), [['Load balancer', 'Total', 1], ['Listener', 'http (:80)', 1], ['Member', '10.0.0.7 (:81) in web', 1]])
  assert.equal(STATUS.DEGRADED, 'warning')
})
