// Database instances: what the pages say, and what the forms send

const HEALTH = { up: ['success', 'Answers'], down: ['error', 'Does not answer'], unknown: ['warning', 'Not known'], restarting: ['in-progress', 'Restarting'] }

/** [type, text] of a status indicator for the database itself; null when there is nothing to say (a container, or one that is stopped). */
export const healthOf = i => HEALTH[i.health] || null

/** Users, databases and settings need the agent, which only an instance on a server has. */
export const canManage = i => Boolean(i.agent) && i.status === 'active'

export const usedPercent = disk => (disk?.size ? Math.round(100 * disk.used / disk.size) : null)

/** What is wrong with the name of a user or a database, or ''. */
export function objectNameProblem(name) {
  return /^[a-z][a-z0-9_]{0,31}$/.test(name) ? '' : 'Lower case letters, digits and _, a letter first, at most 32.'
}

/** What is wrong with the form for another size, or ''. */
export function resizeProblem(instance, { flavor, size }) {
  if (instance.storage === 'block' && size !== '' && !(/^\d+$/.test(size) && Number(size) >= instance.size_gb)) return `The volume can only grow: ${instance.size_gb} GB or more.`
  return Object.keys(resizeBody(instance, { flavor, size })).length ? '' : 'Choose another flavor or a larger volume.'
}

export function resizeBody(instance, { flavor, size }) {
  return {
    ...(flavor && flavor !== instance.flavor ? { flavor } : {}),
    ...(instance.storage === 'block' && Number(size) > instance.size_gb ? { size_gb: Number(size) } : {}),
  }
}

/** The settings as text for the fields of the form: '' is the default of the engine. */
export const settingsForm = s => Object.fromEntries(s.available.map(a => [a.name, s.settings[a.name] === undefined ? '' : String(s.settings[a.name])]))

/** What is wrong with one field, or ''. */
export function settingProblem({ min, max, unit }, text) {
  if (text === '') return ''
  return /^-?\d+$/.test(text) && Number(text) >= min && Number(text) <= max ? '' : `A whole number from ${min} to ${max}${unit ? ` ${unit}` : ''}.`
}

/** Only what differs from what is set; null goes back to the default. */
export function settingsChange(s, form) {
  const before = settingsForm(s)
  return Object.fromEntries(Object.entries(form).filter(([k, v]) => v !== before[k]).map(([k, v]) => [k, v === '' ? null : Number(v)]))
}

/** A point in time needs the logs of the engine, which only an instance with an agent and a volume sends. */
export const canPitr = i => Boolean(i.agent) && i.backend === 'vm' && i.storage === 'block'

export const daysProblem = text => (/^\d+$/.test(text) && Number(text) >= 1 && Number(text) <= 35 ? '' : 'A whole number from 1 to 35.')

const pad = n => String(n).padStart(2, '0')

/** A UTC time of the API as the value of a datetime-local field with seconds: the time of this browser. */
export function timeField(utc) {
  const d = new Date(utc)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

/** What is wrong with the chosen time, or ''. There can be a gap between two ranges. */
export function timeProblem(ranges, field) {
  const t = new Date(field).getTime()
  if (Number.isNaN(t)) return 'Choose a date and a time.'
  return ranges.some(r => new Date(r.from).getTime() <= t && t <= new Date(r.until).getTime()) ? '' : 'This time cannot be restored.'
}

const REPLICATION = {
  ok: ['success', 'Follows'], promoting: ['in-progress', 'Becomes the primary'], connecting: ['in-progress', 'Connecting'],
  error: ['error', 'Stopped'], rebuild: ['error', 'Has to be rebuilt'], unknown: ['warning', 'Not known'],
}

/** [type, text] of the replication of a replica; null while it is made or deleted. */
export function replicationOf(i) {
  const [type, text] = REPLICATION[i.replication] || []
  if (!type) return null
  return [type, i.replication === 'ok' ? `${text}, ${i.lag ? `${i.lag} s behind` : 'up to date'}` : text]
}

/** Where the programs connect: [label, address] for each endpoint. */
export function endpointsOf(i) {
  if (!i.host) return []
  if (!i.read_port) return [['Endpoint', `${i.host}:${i.port}`]]
  return [['Endpoint', `${i.host}:${i.port}`], ['Endpoint for reading', `${i.host}:${i.read_port}`]]
}

/** What a promotion costs, as `may_lose` of the replica says it. '' when nothing is lost. */
export function lossText(seconds) {
  if (seconds === 0) return ''
  return `The primary does not answer. Its server is powered off, and its last changes are lost: those of ${seconds == null ? 'an unknown time' : `up to ${seconds} seconds`}.`
}
