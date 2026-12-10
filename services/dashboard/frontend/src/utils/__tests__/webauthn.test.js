import test from 'node:test'
import assert from 'node:assert/strict'
import { b64urlToBuf, bufToB64url, creationOptions, requestOptions, credentialJSON } from '../webauthn.js'
import { mfaMethods } from '../login.js'

const bytes = (...b) => new Uint8Array(b).buffer

test('base64url round trip, without padding', () => {
  const buf = bytes(251, 255, 0, 1, 2)
  assert.equal(bufToB64url(buf), '-_8AAQI')
  assert.deepEqual(new Uint8Array(b64urlToBuf('-_8AAQI')), new Uint8Array(buf))
})

test('creation options: challenge, user id and excluded keys become bytes', () => {
  const o = creationOptions({ challenge: 'AAEC', rp: { id: 'localhost', name: 'CloudX' }, user: { id: 'dTE', name: 'u1', displayName: 'u1' },
    pubKeyCredParams: [{ type: 'public-key', alg: -7 }], excludeCredentials: [{ id: 'AwQ', type: 'public-key' }] })
  assert.deepEqual(new Uint8Array(o.challenge), new Uint8Array([0, 1, 2]))
  assert.deepEqual(new Uint8Array(o.user.id), new Uint8Array([117, 49]))
  assert.deepEqual(new Uint8Array(o.excludeCredentials[0].id), new Uint8Array([3, 4]))
  assert.equal(o.rp.id, 'localhost')
})

test('request options: challenge and allowed keys become bytes', () => {
  const o = requestOptions({ challenge: 'AAEC', rpId: 'localhost', allowCredentials: [{ id: 'AwQ', type: 'public-key' }] })
  assert.deepEqual(new Uint8Array(o.allowCredentials[0].id), new Uint8Array([3, 4]))
  assert.equal(o.rpId, 'localhost')
})

test('a credential becomes JSON with base64url fields', () => {
  const attestation = { id: 'AwQ', rawId: bytes(3, 4), type: 'public-key',
    response: { clientDataJSON: bytes(1), attestationObject: bytes(2) } }
  assert.deepEqual(credentialJSON(attestation), { id: 'AwQ', rawId: 'AwQ', type: 'public-key',
    response: { clientDataJSON: 'AQ', attestationObject: 'Ag' } })
  const assertion = { id: 'AwQ', rawId: bytes(3, 4), type: 'public-key',
    response: { clientDataJSON: bytes(1), authenticatorData: bytes(5), signature: bytes(6), userHandle: null } }
  assert.deepEqual(credentialJSON(assertion).response, { clientDataJSON: 'AQ', authenticatorData: 'BQ', signature: 'Bg', userHandle: null })
})

test('the methods of an mfa_required answer, totp when the answer names none', () => {
  const err = Object.assign(new Error('mfa_required'), { data: { detail: 'mfa_required', methods: ['webauthn', 'recovery'] } })
  assert.deepEqual(mfaMethods(err), ['webauthn', 'recovery'])
  assert.deepEqual(mfaMethods(new Error('mfa_required')), ['totp'])
})
