import test from 'node:test'
import assert from 'node:assert/strict'
import { asksForCode, loginBody } from '../login.js'

test('mfa_required is the sign-in asking for a code, not a failure', () => {
  assert.equal(asksForCode(new Error('mfa_required')), true)
  assert.equal(asksForCode(new Error('invalid mfa code')), false)
  assert.equal(asksForCode(new Error('invalid credentials')), false)
  assert.equal(asksForCode(null), false)
})

test('the body has the project only when one is typed, and the code only when there is one', () => {
  assert.deepEqual(loginBody({ username: 'u', password: 'p', project: ' ', totp: '' }), { username: 'u', password: 'p' })
  assert.deepEqual(loginBody({ username: 'u', password: 'p', project: ' demo ', totp: ' 123 456 ' }),
    { username: 'u', password: 'p', project: 'demo', totp: '123456' })
})

test('the SSO start link carries the provider and the project typed, nothing else', async () => {
  const { ssoStartUrl, ssoErrorOf } = await import('../login.js')
  assert.equal(ssoStartUrl('kc', ''), '/api/auth/session/sso/kc/start')
  assert.equal(ssoStartUrl('kc', ' demo '), '/api/auth/session/sso/kc/start?project=demo')
  assert.equal(ssoStartUrl('a/b', 'x&y'), '/api/auth/session/sso/a%2Fb/start?project=x%26y')
  assert.equal(ssoErrorOf('?sso_error=no+project+mapping'), 'no project mapping')
  assert.equal(ssoErrorOf(''), '')
})
