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
