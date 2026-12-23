// Bodies, times and settings of queues and topics

/** What somebody typed: JSON when it parses, else plain text (as in the CLI). */
export function bodyOf(text) {
  try { return JSON.parse(text) } catch { return text }
}

export function bodyText(body, max = 120) {
  const text = JSON.stringify(body)
  return text.length > max ? `${text.slice(0, max)}…` : text
}

const UNITS = [['d', 86400], ['h', 3600], ['min', 60], ['s', 1]]

/** The two largest units: 5400 is "1 h 30 min". */
export function duration(seconds) {
  if (seconds === null || seconds === undefined) return '-'
  const parts = []
  let left = seconds
  for (const [unit, size] of UNITS) {
    const n = Math.floor(left / size)
    left -= n * size
    if (n) parts.push(`${n} ${unit}`)
    else if (parts.length) break
  }
  return parts.slice(0, 2).join(' ') || '0 s'
}

export function originText(origin) {
  if (!origin) return '-'
  if (origin.queue) return `queue ${origin.queue}, claimed ${origin.deliveries} times`
  return `topic ${origin.topic}` + (origin.url ? `, webhook ${origin.url}: ${origin.error}` : '')
}

/** Settings of a queue as the texts of a form. */
export function queueForm(q) {
  return {
    description: q.description || '',
    default_ttl: String(q.default_ttl ?? 3600),
    default_delay: String(q.default_delay ?? 0),
    max_message_bytes: String(q.max_message_bytes ?? 65536),
    dead_letter_queue: q.dead_letter_queue || '',
    max_claims: String(q.max_claims ?? 5),
  }
}

export function queueBody(form) {
  return {
    description: form.description,
    default_ttl: Number(form.default_ttl),
    default_delay: Number(form.default_delay),
    max_message_bytes: Number(form.max_message_bytes),
    dead_letter_queue: form.dead_letter_queue || null,
    max_claims: form.dead_letter_queue ? Number(form.max_claims) : null,
  }
}
