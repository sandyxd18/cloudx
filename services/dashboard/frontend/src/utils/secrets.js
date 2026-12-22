// Pure helpers of the Key Manager page: what the forms send to key-manager (docs/key-manager.md)

export function parseMetadata(text) {
  const out = {}
  for (const raw of (text || '').split('\n')) {
    const line = raw.trim()
    if (!line) continue
    const at = line.indexOf('=')
    const key = at > 0 ? line.slice(0, at).trim() : ''
    if (!key) throw new Error(`"${line}" is not KEY=VALUE`)
    out[key] = line.slice(at + 1).trim()
  }
  return out
}

export const metadataText = (metadata) => Object.entries(metadata || {}).map(([k, v]) => `${k}=${v}`).join('\n')

export const parseUsers = (text) => [...new Set((text || '').split(/[\s,]+/).filter(Boolean))]

// value of <input type="datetime-local"> (local time) -> ISO time in UTC; empty -> no expiry
export function expirationIso(local) {
  if (!local) return undefined
  const moment = new Date(local)
  if (Number.isNaN(moment.getTime())) throw new Error('The expiry is not a date')
  return moment.toISOString()
}

// the names a typed container takes; a generic one takes ids in any order
export const CONTAINER_ROLES = {
  rsa: { required: ['public_key', 'private_key'], optional: ['private_key_passphrase'] },
  certificate: { required: ['certificate'], optional: ['private_key', 'private_key_passphrase', 'intermediates'] },
}

export function containerRefs(type, picks) {
  const roles = CONTAINER_ROLES[type]
  if (!roles) return [...picks]
  const missing = roles.required.filter(role => !picks[role])
  if (missing.length) throw new Error(`A ${type} container needs ${missing.join(', ')}`)
  return [...roles.required, ...roles.optional].filter(role => picks[role]).map(role => ({ name: role, secret_id: picks[role] }))
}

export function orderBody(kind, { name, bits, passphrase }) {
  if (!name || !name.trim()) throw new Error('The order needs a name')
  const meta = { name: name.trim(), algorithm: kind === 'key' ? 'aes' : 'rsa', bit_length: Number(bits) }
  if (kind === 'asymmetric' && passphrase) meta.pass_phrase = passphrase
  return { type: kind, meta }
}

export const aclBody = (usersText, projectAccess) => ({ read: { users: parseUsers(usersText), 'project-access': projectAccess } })
