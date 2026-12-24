// Forms and texts of the DNS pages

export const RECORD_TYPES = [
  { value: 'A', hint: '192.0.2.10' }, { value: 'AAAA', hint: '2001:db8::10' }, { value: 'CNAME', hint: 'www.example.net' },
  { value: 'MX', hint: '10 mail.example.com' }, { value: 'TXT', hint: 'v=spf1 -all' }, { value: 'SRV', hint: '10 5 5060 sip.example.com' },
  { value: 'NS', hint: 'ns1.example.net' }, { value: 'PTR', hint: 'host.example.com' }, { value: 'CAA', hint: '0 issue "letsencrypt.org"' },
  { value: 'HTTPS', hint: '1 . alpn="h2,h3"' }, { value: 'SVCB', hint: '1 svc.example.com. alpn="h2"' }, { value: 'SSHFP', hint: '4 2 <fingerprint>' },
  { value: 'TLSA', hint: '3 1 1 <hash>' }, { value: 'NAPTR', hint: '100 10 "u" "E2U+sip" "!^.*$!sip:info@example.com!" .' }, { value: 'DS', hint: '12345 13 2 <digest>' },
].map(t => ({ ...t, label: t.value }))

export const recordForm = (r) => ({ name: r?.name || '', type: r?.type || 'A', values: (r?.records || []).join('\n'), ttl: r?.ttl ? String(r.ttl) : '', description: r?.description || '' })

/** What the API takes; an empty TTL or description is taken away. */
export const recordBody = (f) => ({
  records: f.values.split('\n').map(s => s.trim()).filter(Boolean),
  ttl: f.ttl.trim() ? Number(f.ttl) : null,
  description: f.description.trim() || null,
})

export const STATUS = { ACTIVE: 'success', PENDING: 'pending', ERROR: 'error', UNPROVEN: 'warning' }

/** The full name of a record. */
export const fullName = (r) => (r.name === '@' ? r.zone_name : `${r.name}.${r.zone_name}`)

/** Only the zones or records with the text. */
export const withText = (items, text, fields) => {
  const t = text.trim().toLowerCase()
  return t ? items.filter(i => fields.some(f => String(i[f] ?? '').toLowerCase().includes(t))) : items
}

/** What an import did, in one line. */
export const importText = (r) => [['created', 'added'], ['updated', 'changed'], ['deleted', 'deleted'], ['unchanged', 'the same']]
  .filter(([k]) => r[k]).map(([k, t]) => `${r[k]} ${t}`).join(', ') || 'The file has no records'

export const ALGORITHMS = ['hmac-sha256', 'hmac-sha384', 'hmac-sha512', 'hmac-sha224', 'hmac-sha1'].map(value => ({ value, label: value }))

/** Text with several values, on lines or with commas between them. */
export const listOf = (text) => text.split(/[\s,]+/).filter(Boolean)

export const zoneForm = (z) => ({
  name: '', scope: 'public', email: z?.email || '', ttl: String(z?.ttl || 300), description: z?.description || '',
  copy: z?.type === 'secondary', masters: (z?.masters || []).join('\n'),
  key: z?.tsig ? 'keep' : 'none', keyName: '', algorithm: 'hmac-sha256', secret: '',
})

/** What the API takes to make a zone, or to change `zone`. A copy has its TTL and contact from the other server. */
export const zoneBody = (f, zone) => {
  const tsig = f.key === 'new' ? { name: f.keyName.trim(), algorithm: f.algorithm, secret: f.secret.trim() } : null
  return {
    ...(zone ? {} : { name: f.name.trim(), scope: f.scope }),
    description: f.description.trim() || null,
    ...(f.copy
      ? { ...(zone ? {} : { type: 'secondary' }), masters: listOf(f.masters), ...(f.key === 'new' || (zone?.tsig && f.key === 'none') ? { tsig } : {}) }
      : { ttl: Number(f.ttl), ...(f.email.trim() ? { email: f.email.trim() } : {}) }),
  }
}

export const zoneReady = (f, zone) => Boolean((zone || f.name.trim()) && (!f.copy || (listOf(f.masters).length && (f.key !== 'new' || (f.keyName.trim() && f.secret.trim())))))
