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
