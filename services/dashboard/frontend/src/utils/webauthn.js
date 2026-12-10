// Security keys (WebAuthn): auth-api sends the options as JSON with base64url strings, the browser wants bytes, and
// the answer goes back as JSON again. These helpers do the conversions; the pages call navigator.credentials.

export function b64urlToBuf(text) {
  const b64 = text.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (text.length % 4)) % 4)
  const bin = atob(b64)
  const out = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i)
  return out.buffer
}

export function bufToB64url(buf) {
  const bytes = new Uint8Array(buf)
  let bin = ''
  for (const b of bytes) bin += String.fromCharCode(b)
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

const descriptors = (list) => (list || []).map(c => ({ ...c, id: b64urlToBuf(c.id) }))

export function creationOptions(json) {
  return { ...json, challenge: b64urlToBuf(json.challenge), user: { ...json.user, id: b64urlToBuf(json.user.id) },
    excludeCredentials: descriptors(json.excludeCredentials) }
}

export function requestOptions(json) {
  return { ...json, challenge: b64urlToBuf(json.challenge), allowCredentials: descriptors(json.allowCredentials) }
}

export function credentialJSON(cred) {
  const response = {}
  for (const [key, value] of Object.entries(cred.response)) {
    if (typeof value === 'function') continue
    response[key] = value instanceof ArrayBuffer ? bufToB64url(value) : value
  }
  // a real AuthenticatorResponse keeps its fields on the prototype: read the ones WebAuthn defines
  for (const key of ['clientDataJSON', 'attestationObject', 'authenticatorData', 'signature', 'userHandle']) {
    if (key in cred.response && !(key in response)) {
      const value = cred.response[key]
      response[key] = value instanceof ArrayBuffer ? bufToB64url(value) : value
    }
  }
  return { id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type, response }
}

export const webauthnAvailable = () => typeof window !== 'undefined' && !!window.PublicKeyCredential && !!navigator.credentials

export async function createKey(optionsJSON) {
  return credentialJSON(await navigator.credentials.create({ publicKey: creationOptions(optionsJSON) }))
}

export async function signWithKey(optionsJSON) {
  return credentialJSON(await navigator.credentials.get({ publicKey: requestOptions(optionsJSON) }))
}
