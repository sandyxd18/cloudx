/** What is wrong with the form of a new Kubernetes cluster, or ''. */
export function clusterProblem({ name, template, network, worker_count }) {
  if (!name.trim() || !template || !network) return 'Name, Cluster Template and Network are required.'
  if (!/^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$/.test(name.trim())) return 'The name can have lower case letters, digits and - (not first or last), at most 40.'
  if (!/^\d+$/.test(worker_count) || Number(worker_count) > 100) return 'A cluster has 0 to 100 workers.'
  return ''
}

/** The request for a new Kubernetes cluster. */
export function clusterBody({ name, template, network, worker_count }) {
  return { name: name.trim(), template_id: template.value, network_id: network.value, worker_count: Number(worker_count) }
}
