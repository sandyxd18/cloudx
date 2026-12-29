/** What is wrong with the form of a new Kubernetes cluster, or ''. */
export function clusterProblem({ name, template, network, worker_count }) {
  if (!name.trim() || !template || !network) return 'Name, Cluster Template and Network are required.'
  if (!/^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$/.test(name.trim())) return 'The name can have lower case letters, digits and - (not first or last), at most 40.'
  if (!/^\d+$/.test(worker_count) || Number(worker_count) > 100) return 'A cluster has 0 to 100 workers.'
  return ''
}

/** The request for a new Kubernetes cluster. */
export function clusterBody({ name, template, network, worker_count, master_count, floating_network }) {
  return {
    name: name.trim(), template_id: template.value, network_id: network.value, worker_count: Number(worker_count),
    master_count: Number(master_count?.value || 1),
    ...(floating_network?.value ? { floating_network: floating_network.value } : {}),
  }
}

const k3s = v => /^v(\d+)\.(\d+)\.(\d+)\+k3s(\d+)$/.exec(v || '')?.slice(1).map(Number)

/** The templates that a cluster can be upgraded to: of a known version, not older, and at most one minor version newer. */
export function upgradeChoices(cluster, templates) {
  const now = k3s(templates.find(t => t.id === cluster.template_id)?.k8s_version)
  return templates.filter(t => {
    const to = k3s(t.k8s_version)
    if (!to || (t.id === cluster.template_id && !cluster.next_template_id)) return false
    if (!now) return true   // the API knows what the nodes run
    const older = to.map((n, i) => n - now[i]).find(d => d !== 0) < 0
    return !older && to[0] === now[0] && to[1] <= now[1] + 1
  })
}
