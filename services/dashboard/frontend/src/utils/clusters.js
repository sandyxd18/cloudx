const count = text => /^\d+$/.test(text) && Number(text) <= 100
const WORKERS = 'A cluster has 0 to 100 workers.'

/** What is wrong with the limits of the autoscaler, or ''. */
function limitsProblem({ min_workers, max_workers }) {
  if (!count(min_workers)) return WORKERS
  if (!count(max_workers) || Number(max_workers) < 1) return 'The maximum is 1 to 100 workers.'
  return Number(min_workers) > Number(max_workers) ? 'The minimum is more than the maximum.' : ''
}

const limits = f => ({ min_workers: Number(f.min_workers), max_workers: Number(f.max_workers) })
const inside = (n, f) => Number(f.min_workers) <= n && n <= Number(f.max_workers)

/** What is wrong with the form that scales a cluster, or ''. */
export function scaleProblem(cluster, form) {
  if (!form.auto) return count(form.worker_count) ? '' : WORKERS
  return limitsProblem(form) || (inside(cluster.worker_count, form) ? '' : `The cluster has ${cluster.worker_count} workers: scale it first, or choose limits around that.`)
}

/** The requests that make the cluster what the form says: ['set' | 'unset' | 'scale', body]. */
export function scaleSteps(cluster, form) {
  if (form.auto) return [['set', limits(form)]]
  const steps = cluster.max_workers ? [['unset']] : []
  if (!steps.length || Number(form.worker_count) !== cluster.worker_count) steps.push(['scale', { worker_count: Number(form.worker_count) }])
  return steps
}

export const servicePorts = s => s.ports.map(p => `${p.protocol}/${p.port}`).join(', ')

/** What is wrong with the form of a new Kubernetes cluster, or ''. */
export function clusterProblem(form) {
  const { name, template, network, worker_count } = form
  if (!name.trim() || !template || !network) return 'Name, Cluster Template and Network are required.'
  if (!/^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$/.test(name.trim())) return 'The name can have lower case letters, digits and - (not first or last), at most 40.'
  if (!count(worker_count)) return WORKERS
  if (!form.auto) return ''
  return limitsProblem(form) || (inside(Number(worker_count), form) ? '' : 'The first number of workers has to be between the minimum and the maximum.')
}

/** The request for a new Kubernetes cluster. */
export function clusterBody(form) {
  const { name, template, network, worker_count, master_count, floating_network } = form
  return {
    name: name.trim(), template_id: template.value, network_id: network.value, worker_count: Number(worker_count),
    master_count: Number(master_count?.value || 1),
    ...(floating_network?.value ? { floating_network: floating_network.value } : {}),
    ...(form.auto ? limits(form) : {}),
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
