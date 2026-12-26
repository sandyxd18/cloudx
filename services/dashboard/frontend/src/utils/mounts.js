// Volumes and shares of a container: what can be chosen, what the API is sent, and how they are listed.
const volumeNote = v => (v.used_by === 'server' ? ', used by a server: refused unless the operator allows it' : '')

export function mountOptions(volumes = [], shares = []) {
  const free = volumes.filter(v => v.status === 'available' && ['lvm', 'ceph'].includes(v.backend || 'lvm') && !v.multiattach && !v.bootable)
  const nfs = shares.filter(s => s.status === 'available' && s.protocol === 'NFS')
  return [
    ...(free.length ? [{ label: 'Volumes', options: free.map(v => ({ value: `volume:${v.id}`, label: v.name, description: `${v.size_gb || v.size} GiB${volumeNote(v)}` })) }] : []),
    ...(nfs.length ? [{ label: 'Shares', options: nfs.map(s => ({ value: `share:${s.id}`, label: s.name, description: `${s.size_gb} GiB` })) }] : []),
  ]
}

export function mountsBody(rows) {
  if (!rows.length) return {}
  return {
    mounts: rows.map(({ source, path, readOnly }) => {
      const [kind, id] = source.value.split(':')
      return { [kind]: id, path, read_only: readOnly }
    }),
  }
}

export const mountsText = (mounts = []) => mounts.map(m => m.path + (m.read_only ? ' (read-only)' : '')).join(', ') || '-'
