// Object store: sizes, access lists, and uploads in parts. No React here, so node can test it.

const UNITS = ['B', 'KiB', 'MiB', 'GiB', 'TiB']

export function sizeText(bytes) {
  if (bytes === null || bytes === undefined) return '-'
  let n = bytes, i = 0
  while (n >= 1024 && i < UNITS.length - 1) { n /= 1024; i++ }
  return `${Math.round(n * 10) / 10} ${UNITS[i]}`
}

// "10G" -> bytes; an empty text is no limit
export function parseLimit(text) {
  if (!text.trim()) return null
  const m = /^(\d+)\s*(?:([kmgt])(?:i?b)?)?$/i.exec(text.trim())
  if (!m) throw new Error('Use a number, with K, M, G or T after it if you like, or leave it empty for no limit.')
  return Number(m[1]) * 1024 ** (m[2] ? 'kmgt'.indexOf(m[2].toLowerCase()) + 1 : 0)
}

// {read: {projects, users}, write: ...} <-> one row per project or user
export function aclRows(acl) {
  const rows = []
  for (const kind of ['project', 'user']) {
    const read = acl.read[`${kind}s`], write = acl.write[`${kind}s`]
    for (const id of [...new Set([...read, ...write])].sort()) rows.push({ kind, id, read: read.includes(id), write: write.includes(id) })
  }
  return rows
}

export function aclBody(rows) {
  const ids = (permission, kind) => rows.filter(r => r[permission] && r.kind === kind).map(r => r.id)
  const of = (permission) => ({ projects: ids(permission, 'project'), users: ids(permission, 'user') })
  return { read: of('read'), write: of('write') }
}

export const PART_SIZE = 64 * 1024 ** 2

export function partRanges(size, step = Math.max(PART_SIZE, Math.ceil(size / 1000))) {
  const ranges = []
  for (let at = 0; at < size; at += step) ranges.push([at, Math.min(size, at + step)])
  return ranges
}

const pause = (seconds) => new Promise(done => setTimeout(done, seconds * 1000))

async function sendPart(api, bucket, upload, number, blob, wait) {
  for (const seconds of [2, 5, null]) {
    try {
      return await api.uploadPart(bucket, upload, number, blob)
    } catch (e) {
      if (seconds === null || (e.status && e.status < 500)) throw e   // no status: the network failed
      await wait(seconds)
    }
  }
}

// A file over PART_SIZE goes in parts; a part that fails is sent again, and a cancelled upload is dropped with its parts.
export async function sendObject(api, bucket, key, file, { onProgress = () => {}, signal, wait = pause } = {}) {
  if (file.size <= PART_SIZE) return api.uploadObject(bucket, key, file)
  const { id } = await api.startUpload(bucket, { key, content_type: file.type || 'application/octet-stream' })
  try {
    const parts = []
    for (const [from, to] of partRanges(file.size)) {
      if (signal?.aborted) throw new Error('The upload was cancelled.')
      const number = parts.length + 1
      const { etag } = await sendPart(api, bucket, id, number, file.slice(from, to), wait)
      parts.push({ number, etag })
      onProgress(Math.floor((to / file.size) * 100))
    }
    return await api.completeUpload(bucket, id, { parts })
  } catch (e) {
    await api.abortUpload(bucket, id).catch(() => {})
    throw e
  }
}
