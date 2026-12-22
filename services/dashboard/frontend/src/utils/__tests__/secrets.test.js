import test from 'node:test'
import assert from 'node:assert/strict'

import {
  parseMetadata, metadataText, parseUsers, expirationIso, containerRefs, CONTAINER_ROLES, orderBody, aclBody,
} from '../secrets.js'

test('metadata is KEY=VALUE per line; the value may hold an equals sign; blank lines are skipped', () => {
  assert.deepEqual(parseMetadata('team=a\n\n env = x=y \n'), { team: 'a', env: 'x=y' })
  assert.deepEqual(parseMetadata(''), {})
  assert.throws(() => parseMetadata('team'), /KEY=VALUE/)
  assert.throws(() => parseMetadata('=v'), /KEY=VALUE/)
  assert.equal(metadataText({ team: 'a', env: 'x=y' }), 'team=a\nenv=x=y')
})

test('users are listed once, whatever separates them', () => {
  assert.deepEqual(parseUsers('u1, u2\nu1  u3\n'), ['u1', 'u2', 'u3'])
  assert.deepEqual(parseUsers('  '), [])
})

test('an expiry from a datetime-local input becomes an ISO time, or nothing', () => {
  assert.equal(expirationIso(''), undefined)
  assert.match(expirationIso('2031-01-01T10:30'), /^2031-01-01T\d\d:30:00\.000Z$/)
  assert.throws(() => expirationIso('not a date'), /expiry/)
})

test('a typed container gets named references and refuses a missing required one', () => {
  assert.deepEqual(containerRefs('rsa', { public_key: 's1', private_key: 's2', private_key_passphrase: '' }),
    [{ name: 'public_key', secret_id: 's1' }, { name: 'private_key', secret_id: 's2' }])
  assert.deepEqual(containerRefs('certificate', { certificate: 's1', intermediates: 's3' }),
    [{ name: 'certificate', secret_id: 's1' }, { name: 'intermediates', secret_id: 's3' }])
  assert.throws(() => containerRefs('rsa', { public_key: 's1' }), /private_key/)
  assert.deepEqual(containerRefs('generic', ['s1', 's2']), ['s1', 's2'])
  assert.deepEqual(CONTAINER_ROLES.rsa.required, ['public_key', 'private_key'])
  assert.deepEqual(CONTAINER_ROLES.generic, undefined)
})

test('an order is a key or an RSA pair, with the pass phrase only when there is one', () => {
  assert.deepEqual(orderBody('key', { name: 'k', bits: 192 }), { type: 'key', meta: { name: 'k', algorithm: 'aes', bit_length: 192 } })
  assert.deepEqual(orderBody('asymmetric', { name: 'p', bits: 3072, passphrase: '' }),
    { type: 'asymmetric', meta: { name: 'p', algorithm: 'rsa', bit_length: 3072 } })
  assert.equal(orderBody('asymmetric', { name: 'p', bits: 2048, passphrase: 'pw' }).meta.pass_phrase, 'pw')
  assert.throws(() => orderBody('key', { name: ' ', bits: 256 }), /name/)
})

test('the ACL body replaces the whole read ACL', () => {
  assert.deepEqual(aclBody('u1 u2', false), { read: { users: ['u1', 'u2'], 'project-access': false } })
  assert.deepEqual(aclBody('', true), { read: { users: [], 'project-access': true } })
})
