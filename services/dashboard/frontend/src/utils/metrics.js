// Which metrics are drawn together, and how their values are written

export const RANGES = [
  { value: '1', label: 'Last hour' }, { value: '6', label: 'Last 6 hours' }, { value: '24', label: 'Last 24 hours' },
  { value: '168', label: 'Last 7 days' }, { value: '720', label: 'Last 30 days' },
]

export const CHARTS = {
  server: [
    { title: 'CPU', metrics: { cpu_percent: 'CPU' } },
    { title: 'Memory', metrics: { memory_used_mb: 'Used by the guest', memory_total_mb: 'Total' } },
    { title: 'Disk throughput', metrics: { disk_read_bytes: 'Read', disk_write_bytes: 'Write' } },
    { title: 'Disk requests', metrics: { disk_read_iops: 'Read', disk_write_iops: 'Write' } },
    { title: 'Network traffic', metrics: { net_rx_bytes: 'In', net_tx_bytes: 'Out' } },
    { title: 'Network packets', metrics: { net_rx_packets: 'In', net_tx_packets: 'Out' } },
  ],
  volume: [
    { title: 'Throughput', metrics: { volume_read_bytes: 'Read', volume_write_bytes: 'Write' } },
    { title: 'Requests', metrics: { volume_read_iops: 'Read', volume_write_iops: 'Write' } },
  ],
  load_balancer: [
    { title: 'Members', metrics: { lb_members_healthy: 'Healthy', lb_members_total: 'All' } },
    { title: 'HTTP requests', metrics: { lb_requests: 'Requests', lb_errors_5xx: 'Answered with 5xx' } },
    { title: 'Traffic', metrics: { lb_bytes_in: 'From clients', lb_bytes_out: 'To clients' } },
    { title: 'Open connections', metrics: { lb_connections: 'Connections' } },
  ],
  database: [
    { title: 'Answers', metrics: { db_up: '1: yes, 0: no' } },
    { title: 'Open connections', metrics: { db_connections: 'Connections' } },
    { title: 'Use of limits', metrics: { db_disk_percent: 'Disk of the data', db_connections_percent: 'Connections' } },
    { title: 'Behind the primary', metrics: { db_replica_lag: 'Seconds' } },
  ],
}

const short = (n, digits = 2) => Number(n).toLocaleString('en-US', { maximumFractionDigits: digits })

export function fmtValue(v, unit = '') {
  if (!Number.isFinite(v)) return '-'
  if (unit !== 'B/s') return `${short(v)}${unit === '%' ? '%' : unit && unit !== 'count' ? ` ${unit}` : ''}`
  const i = v < 1024 ? 0 : Math.min(3, Math.floor(Math.log2(v) / 10))
  return `${short(v / 1024 ** i, 1)} ${['B/s', 'KiB/s', 'MiB/s', 'GiB/s'][i]}`
}

export const byName = (types) => Object.fromEntries(types.map(t => [t.name, t]))
