// Forms and texts of the file store pages

/** Commands that mount a share, for those that may write or (level 'ro') only read. */
export const mountCommands = (share, net, level = 'rw') => {
  if (!net) return []
  if (net.protocol !== 'smb') return [{ label: 'Linux', command: `sudo mount -t nfs4 -o vers=4.1 ${share.export_location} /mnt` }]
  const at = level === 'ro' ? share.export_location_ro : share.export_location
  return [
    { label: 'Linux', command: `sudo mount -t cifs -o vers=3.1.1,username=${net.username} ${at} /mnt` },
    { label: 'Windows', command: `net use Z: ${at.replaceAll('/', '\\')} /user:${net.username} *` },
  ]
}

export const networkForm = () => ({ name: '', network: null, subnet: null, type: null, protocol: 'nfs' })

export const networkBody = (f) => ({
  name: f.name.trim(), network_id: f.network.value, protocol: f.protocol,
  ...(f.subnet ? { subnet_id: f.subnet.value } : {}), ...(f.type ? { share_type: f.type.value } : {}),
})

/** `snapshot`: the new share starts with its files. */
export const shareForm = (snapshot) => ({ name: '', size: String(snapshot?.size_gb || 1), network: null, snapshot: snapshot?.id })

export const shareBody = (f) => ({ name: f.name.trim(), size_gb: Number(f.size), share_network_id: f.network.value, ...(f.snapshot ? { snapshot_id: f.snapshot } : {}) })

/** The share networks that can take a new share; `from`: that of the share whose snapshot it is a copy of. */
export const copyTargets = (nets, from) => nets.filter(n => n.status === 'active' && (!from || (n.share_type === from.share_type && (n.share_type !== 'lvm' || n.host === from.host))))

export const statusType = (s) => ({ available: 'success', active: 'success', error: 'error' }[s] || 'in-progress')

/** Something is still going on, so the page asks again. */
export const busy = (...lists) => lists.flat().some(x => statusType(x.status) === 'in-progress')

export const typeOptions = (types, protocol) => types.map(t => ({
  value: t.name, label: t.default ? `${t.name} (default)` : t.name, description: t.description, disabled: !t.protocols.includes(protocol),
}))

export const roomText = (room) => Object.entries(room).map(([t, gb]) => `${t} ${gb} GB`).join(', ') || 'None'
