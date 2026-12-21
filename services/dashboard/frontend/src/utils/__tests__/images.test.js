import test from 'node:test'
import assert from 'node:assert/strict'
import { CONVERT_FORMATS, convertBlocker, imageOptions, isEncrypted } from '../images.js'

const img = (over = {}) => ({ id: '0123456789abcdef', name: 'cirros', status: 'ACTIVE', disk_format: 'qcow2', properties: {}, ...over })

test('an image with a key of its own is encrypted', () => {
  assert.equal(isEncrypted(img({ properties: { cinder_encryption_key_id: 'k' } })), true)
  assert.equal(isEncrypted(img()), false)
  assert.equal(isEncrypted({ id: 'x' }), false)
})

test('the five formats image-api converts between are offered', () => {
  assert.deepEqual(CONVERT_FORMATS.map(f => f.value), ['raw', 'qcow2', 'vmdk', 'vdi', 'vhd'])
})

test('an active plain image can be converted', () => {
  assert.equal(convertBlocker(img()), null)
})

test('what image-api refuses is not offered, with the reason', () => {
  assert.match(convertBlocker(img({ properties: { cinder_encryption_key_id: 'k' } })), /encrypted/)
  assert.match(convertBlocker(img({ protected: true })), /protected/)
  assert.match(convertBlocker(img({ status: 'converting' })), /converting/)
  assert.match(convertBlocker(img({ status: 'deactivated' })), /active/)
  assert.match(convertBlocker(null), /one image/)
})

test('a picker labels an image by its name', () => {
  assert.deepEqual(imageOptions([img()]).map(o => o.label), ['cirros'])
})

test('images of the same name get their short id, so the picker tells them apart', () => {
  const opts = imageOptions([img(), img({ id: 'fedcba9876543210' }), img({ id: 'aaaa', name: 'ubuntu' })])
  assert.deepEqual(opts.map(o => o.label), ['cirros (01234567)', 'cirros (fedcba98)', 'ubuntu'])
  assert.deepEqual(opts.map(o => o.value), ['0123456789abcdef', 'fedcba9876543210', 'aaaa'])
})

test('the description names the format and says when the image is encrypted', () => {
  const [plain, enc] = imageOptions([img(), img({ id: 'b', name: 'enc', disk_format: 'raw', properties: { cinder_encryption_key_id: 'k' } })])
  assert.equal(plain.description, 'qcow2')
  assert.equal(enc.description, 'raw · encrypted')
})

test('a signed image says how, and a convert is not offered for it', async () => {
  const { signatureLabel } = await import('../images.js')
  const signed = img({ properties: { img_signature: 'c2ln', img_signature_hash_method: 'SHA-256',
    img_signature_key_type: 'RSA-PSS', img_signature_certificate_uuid: 'abcdef0123456789' } })
  assert.equal(signatureLabel(signed), 'Signed (RSA-PSS, SHA-256, certificate abcdef01)')
  assert.equal(signatureLabel(img()), 'Not signed')
  assert.match(convertBlocker(signed), /signed/)
})
