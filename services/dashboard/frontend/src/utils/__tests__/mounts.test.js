import test from 'node:test'
import assert from 'node:assert/strict'
import { mountOptions, mountsBody, mountsText } from '../mounts.js'

const volume = (over) => ({ id: 'v1', name: 'data', status: 'available', backend: 'lvm', size_gb: 5, ...over })

test('only what a container can have is offered', () => {
  const volumes = [volume(), volume({ status: 'in-use' }), volume({ backend: 'nfs' }), volume({ bootable: true }), volume({ multiattach: true })]
  const share = { id: 's1', name: 'photos', status: 'available', protocol: 'NFS', size_gb: 1 }
  const options = mountOptions(volumes, [share, { ...share, id: 's2', protocol: 'SMB' }])
  assert.deepEqual(options.map(g => g.options.map(o => o.value)), [['volume:v1'], ['share:s1']])
  assert.deepEqual(mountOptions(), [])
})

test('a volume that a server has had says so', () => {
  assert.match(mountOptions([volume({ used_by: 'server' })])[0].options[0].description, /used by a server/)
})

test('each row is sent as a volume or a share', () => {
  assert.deepEqual(mountsBody([]), {})
  assert.deepEqual(mountsBody([{ source: { value: 'volume:v1' }, path: '/a', readOnly: false }, { source: { value: 'share:s1' }, path: '/b', readOnly: true }]),
    { mounts: [{ volume: 'v1', path: '/a', read_only: false }, { share: 's1', path: '/b', read_only: true }] })
})

test('the paths are listed', () => {
  assert.equal(mountsText([{ path: '/a' }, { path: '/b', read_only: true }]), '/a, /b (read-only)')
  assert.equal(mountsText(), '-')
})
