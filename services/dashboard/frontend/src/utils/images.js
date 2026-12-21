// Images in the dashboard: what image-api converts, which images are encrypted, and the options of an image picker.

export const CONVERT_FORMATS = [
  { value: 'raw',   label: 'RAW' },
  { value: 'qcow2', label: 'QCOW2' },
  { value: 'vmdk',  label: 'VMDK' },
  { value: 'vdi',   label: 'VDI' },
  { value: 'vhd',   label: 'VHD' },
]

/** An image of an encrypted volume or server: a LUKS container with its own copy of the key. */
export function isEncrypted(image) {
  return Boolean(image?.properties?.cinder_encryption_key_id)
}

/** An image signed with the img_signature* properties (checked by image-api, and again where it is used). */
export function signatureLabel(image) {
  const p = image?.properties || {}
  if (!p.img_signature) return 'Not signed'
  return `Signed (${p.img_signature_key_type}, ${p.img_signature_hash_method}, certificate ${String(p.img_signature_certificate_uuid || '').slice(0, 8)})`
}

/** Why `image` cannot be converted now (image-api would refuse it), or null. */
export function convertBlocker(image) {
  if (!image) return 'Select one image'
  if (isEncrypted(image)) return 'An encrypted image cannot be converted'
  if (image.properties?.img_signature) return 'A signed image cannot be converted: the signature is over its bytes'
  if (image.protected) return 'The image is protected'
  const status = String(image.status || '').toLowerCase()
  if (status === 'converting') return 'The image is already converting'
  if (status !== 'active') return 'Only an active image can be converted'
  return null
}

/** Select options for images. Names are unique per project only, so images that share a name show their short id. */
export function imageOptions(images) {
  const count = {}
  for (const im of images) count[im.name] = (count[im.name] || 0) + 1
  return images.map(im => ({
    value: im.id,
    label: count[im.name] > 1 ? `${im.name} (${String(im.id).slice(0, 8)})` : im.name,
    description: [im.disk_format, isEncrypted(im) ? 'encrypted' : null].filter(Boolean).join(' · '),
  }))
}
