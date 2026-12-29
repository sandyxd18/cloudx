import test from 'node:test'
import assert from 'node:assert/strict'

// api.js reads localStorage and window on every request
globalThis.localStorage = { getItem: () => null, removeItem() {} }
globalThis.window = { location: { pathname: '/' }, dispatchEvent() {} }
const calls = []
globalThis.fetch = async (url, cfg) => {
  calls.push([cfg.method, url, cfg.body ? JSON.parse(cfg.body) : null])
  return { ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => ({}), text: async () => '{}' }
}
const { api } = await import('../../api.js')

// each call the v0.7.20/21 pages make must hit a route the backend serves
const cases = [
  [() => api.previewStack({ name: 's' }), 'POST', '/api/orchestration/stacks/preview'],
  [() => api.updateStack('s1', { template: 't' }), 'PUT', '/api/orchestration/stacks/s1'],
  [() => api.getStackTemplate('s1'), 'GET', '/api/orchestration/stacks/s1/template'],
  [() => api.createL7Policy('l1', {}), 'POST', '/api/load-balancer/listeners/l1/l7policies'],
  [() => api.updateL7Policy('p1', {}), 'PUT', '/api/load-balancer/l7policies/p1'],
  [() => api.deleteL7Policy('p1'), 'DELETE', '/api/load-balancer/l7policies/p1'],
  [() => api.updateLoadBalancer('b', {}), 'PUT', '/api/load-balancer/load-balancers/b'],
  [() => api.failoverLoadBalancer('b'), 'POST', '/api/load-balancer/load-balancers/b/failover'],
  [() => api.getLoadBalancerStats('b'), 'GET', '/api/load-balancer/load-balancers/b/stats'],
  [() => api.updateListener('l', {}), 'PUT', '/api/load-balancer/listeners/l'],
  [() => api.deleteListener('l'), 'DELETE', '/api/load-balancer/listeners/l'],
  [() => api.getPools('b'), 'GET', '/api/load-balancer/pools?load_balancer=b'],
  [() => api.updatePool('p', {}), 'PUT', '/api/load-balancer/pools/p'],
  [() => api.deletePool('p'), 'DELETE', '/api/load-balancer/pools/p'],
  [() => api.addPoolMember('p', {}), 'POST', '/api/load-balancer/pools/p/members'],
  [() => api.updatePoolMember('p', 'm', {}), 'PUT', '/api/load-balancer/pools/p/members/m'],
  [() => api.deletePoolMember('p', 'm'), 'DELETE', '/api/load-balancer/pools/p/members/m'],
  [() => api.updateHealthMonitor('p', {}), 'PUT', '/api/load-balancer/pools/p/health-monitors'],
  [() => api.deleteHealthMonitor('p'), 'DELETE', '/api/load-balancer/pools/p/health-monitors'],
  [() => api.getLBCertificates('b'), 'GET', '/api/load-balancer/load-balancers/b/certificates'],
  [() => api.createLBCertificate('b', {}), 'POST', '/api/load-balancer/load-balancers/b/certificates'],
  [() => api.updateLBCertificate('b', 'c', {}), 'PUT', '/api/load-balancer/load-balancers/b/certificates/c'],
  [() => api.deleteLBCertificate('b', 'c'), 'DELETE', '/api/load-balancer/load-balancers/b/certificates/c'],
  [() => api.getK8sVolumes('c'), 'GET', '/api/k8s-engine/clusters/c/volumes'],
  [() => api.deleteK8sCluster('c'), 'DELETE', '/api/k8s-engine/clusters/c'],
  [() => api.deleteK8sCluster('c', true), 'DELETE', '/api/k8s-engine/clusters/c?volumes=true'],
  [() => api.getZones(), 'GET', '/api/dns/zones'],
  [() => api.importZone('z1', {}), 'POST', '/api/dns/zones/z1/import'],
  [() => api.offerZone('z1', {}), 'POST', '/api/dns/zones/z1/transfers'],
  [() => api.acceptTransfer('t1', 'k'), 'POST', '/api/dns/transfers/t1/accept'],
  [() => api.searchRecords('a b'), 'GET', '/api/dns/recordsets?q=a+b'],
  [() => api.deleteBlacklist('b1'), 'DELETE', '/api/dns/blacklists/b1'],
  [() => api.verifyZone('z1'), 'POST', '/api/dns/zones/z1/verify'],
  [() => api.trustZone('z1', true), 'PATCH', '/api/dns/zones/z1'],
  [() => api.createRecordset('z1', {}), 'POST', '/api/dns/zones/z1/recordsets'],
  [() => api.updateRecordset('z1', 'r1', {}), 'PUT', '/api/dns/zones/z1/recordsets/r1'],
  [() => api.deleteSecondary('z1', 's1'), 'DELETE', '/api/dns/zones/z1/secondaries/s1'],
  [() => api.getDomains(), 'GET', '/api/auth/v3/domains'],
  [() => api.createProject({ name: 'p', domain_id: 'd1' }), 'POST', '/api/auth/projects'],
  [() => api.liveMigrateServer('s1', 'comp02'), 'POST', '/api/compute/servers/s1/live-migrate'],
  [() => api.migrateServer('s1'), 'POST', '/api/compute/servers/s1/migrate'],
  [() => api.getComputeServices(), 'GET', '/api/compute/os-services'],
  [() => api.setComputeService('comp01', { disabled: true }), 'PUT', '/api/compute/os-services/comp01'],
  [() => api.getAllServers(), 'GET', '/api/compute/servers?limit=1000'],
  [() => api.setSecretPayload('s1', { payload: 'x' }), 'PUT', '/api/key-manager/secrets/s1'],
  [() => api.setSecretMetadata('s1', { a: 'b' }), 'PUT', '/api/key-manager/secrets/s1/metadata'],
  [() => api.getSecretAcl('s1'), 'GET', '/api/key-manager/secrets/s1/acl'],
  [() => api.setSecretAcl('s1', {}), 'PUT', '/api/key-manager/secrets/s1/acl'],
  [() => api.deleteSecretAcl('s1'), 'DELETE', '/api/key-manager/secrets/s1/acl'],
  [() => api.getContainerAcl('c1'), 'GET', '/api/key-manager/containers/c1/acl'],
  [() => api.setContainerAcl('c1', {}), 'PUT', '/api/key-manager/containers/c1/acl'],
  [() => api.deleteContainerAcl('c1'), 'DELETE', '/api/key-manager/containers/c1/acl'],
  [() => api.getSecretConsumers('s1'), 'GET', '/api/key-manager/secrets/s1/consumers'],
  [() => api.getContainerConsumers('c1'), 'GET', '/api/key-manager/containers/c1/consumers'],
  [() => api.createOrder({ type: 'key' }), 'POST', '/api/key-manager/orders'],
  [() => api.deleteSecret('s1', true), 'DELETE', '/api/key-manager/secrets/s1?force=true'],
  [() => api.deleteSecret('s1'), 'DELETE', '/api/key-manager/secrets/s1'],
  [() => api.deleteSecretContainer('c1', true), 'DELETE', '/api/key-manager/containers/c1?force=true'],
  [() => api.deleteBucket('b'), 'DELETE', '/api/object-store/buckets/b'],
  [() => api.deleteBucket('b', true), 'DELETE', '/api/object-store/buckets/b?force=true'],
  [() => api.uploadObject('b', 'a/b c#1.txt', '"data"'), 'PUT', '/api/object-store/buckets/b/objects/a/b%20c%231.txt'],
  [() => api.getBucketObjects('b', { prefix: 'a/', delimiter: '/', marker: '' }), 'GET', '/api/object-store/buckets/b/objects?prefix=a%2F&delimiter=%2F'],
  [() => api.getBucketVersions('b', { limit: 100 }), 'GET', '/api/object-store/buckets/b/versions?limit=100'],
  [() => api.restoreVersion('b', 'v'), 'POST', '/api/object-store/buckets/b/versions/v/restore'],
  [() => api.setBucketAcl('b', {}), 'PUT', '/api/object-store/buckets/b/acl'],
  [() => api.setBucketLifecycle('b', []), 'PUT', '/api/object-store/buckets/b/lifecycle'],
  [() => api.createSignedUrl('b', {}), 'POST', '/api/object-store/buckets/b/signed-urls'],
  [() => api.cancelSignedUrls('b'), 'DELETE', '/api/object-store/buckets/b/signed-urls'],
  [() => api.uploadPart('b', 'u', 2, '"x"'), 'PUT', '/api/object-store/buckets/b/uploads/u/parts/2'],
  [() => api.updateBucketType('t', {}), 'PATCH', '/api/object-store/admin/bucket-types/t'],
  [() => api.deleteObject('b', 'k', 'v1'), 'DELETE', '/api/object-store/buckets/b/objects/k?version_id=v1'],
  [() => api.deleteObject('b', 'x?y'), 'DELETE', '/api/object-store/buckets/b/objects/x%3Fy'],
]

for (const [fn, method, url] of cases) {
  test(`${method} ${url}`, async () => {
    calls.length = 0
    await fn()
    assert.deepEqual(calls[0].slice(0, 2), [method, url])
  })
}

test('a refused field is named in the error, not shown as [object Object]', async () => {
  const before = globalThis.fetch
  const answer = (detail) => { globalThis.fetch = async () => ({ ok: false, status: 422, json: async () => ({ detail }) }) }
  try {
    answer([{ loc: ['body', 'dns_domain'], msg: 'Value error, a zone needs at least one dot' }, { loc: ['body'], msg: 'Field required' }])
    await assert.rejects(api.updateNetwork('n', {}), { message: 'dns_domain: a zone needs at least one dot; Field required' })
    answer('port already exists')
    await assert.rejects(api.updateNetwork('n', {}), { message: 'port already exists' })
  } finally { globalThis.fetch = before }
})
