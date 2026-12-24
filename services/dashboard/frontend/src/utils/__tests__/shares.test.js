import test from 'node:test'
import assert from 'node:assert/strict'
import { busy, copyTargets, mountCommands, networkBody, networkForm, roomText, shareBody, shareForm, statusType, typeOptions } from '../shares.js'

const nfs = { id: 'n1', name: 'sn', protocol: 'nfs', share_type: 'lvm', host: 'a', status: 'active', ip: '10.0.0.9' }
const smb = { ...nfs, id: 'n2', protocol: 'smb', username: 'fs-1234abcd' }

test('how a share of NFS is mounted', () => {
  assert.deepEqual(mountCommands({ export_location: '10.0.0.9:/s1' }, nfs), [{ label: 'Linux', command: 'sudo mount -t nfs4 -o vers=4.1 10.0.0.9:/s1 /mnt' }])
})

test('how a share of SMB is mounted, and by those that only read', () => {
  const s = { export_location: '//10.0.0.9/s1', export_location_ro: '//10.0.0.9/s1-ro' }
  assert.deepEqual(mountCommands(s, smb), [
    { label: 'Linux', command: 'sudo mount -t cifs -o vers=3.1.1,username=fs-1234abcd //10.0.0.9/s1 /mnt' },
    { label: 'Windows', command: 'net use Z: \\\\10.0.0.9\\s1 /user:fs-1234abcd *' },
  ])
  assert.equal(mountCommands(s, smb, 'ro')[0].command, 'sudo mount -t cifs -o vers=3.1.1,username=fs-1234abcd //10.0.0.9/s1-ro /mnt')
  assert.deepEqual(mountCommands(s, undefined), [])   // its network is not loaded yet
})

test('only what was chosen is sent', () => {
  const f = { ...networkForm(), name: ' sn ', network: { value: 'net' } }
  assert.deepEqual(networkBody(f), { name: 'sn', network_id: 'net', protocol: 'nfs' })
  assert.deepEqual(networkBody({ ...f, subnet: { value: 's' }, type: { value: 'ceph' }, protocol: 'smb' }), { name: 'sn', network_id: 'net', protocol: 'smb', subnet_id: 's', share_type: 'ceph' })
  assert.deepEqual(shareBody({ ...shareForm(), name: 'a', size: '5', network: { value: 'n1' } }), { name: 'a', size_gb: 5, share_network_id: 'n1' })
  assert.deepEqual(shareBody({ ...shareForm({ id: 'x', size_gb: 3 }), name: 'a', network: { value: 'n1' } }), { name: 'a', size_gb: 3, share_network_id: 'n1', snapshot_id: 'x' })
})

test('where a copy of a snapshot can go', () => {
  const nets = [nfs, { ...smb, host: 'b' }, { ...nfs, id: 'n3', share_type: 'ceph', host: 'a' }, { ...nfs, id: 'n4', status: 'creating' }, { ...nfs, id: 'n5', share_type: 'ceph', host: 'b' }]
  assert.deepEqual(copyTargets(nets, nfs).map(n => n.id), ['n1'])   // the disks of lvm are on one node
  assert.deepEqual(copyTargets(nets, nets[2]).map(n => n.id), ['n3', 'n5'])
  assert.deepEqual(copyTargets(nets).map(n => n.id), ['n1', 'n2', 'n3', 'n5'])
})

test('states', () => {
  assert.deepEqual(['available', 'active', 'error', 'moving'].map(statusType), ['success', 'success', 'error', 'in-progress'])
  assert.equal(busy([{ status: 'available' }], [{ status: 'moving' }]), true)
  assert.equal(busy([{ status: 'available' }], [{ status: 'error' }]), false)
})

test('types that no node offers for the protocol cannot be chosen', () => {
  const types = [{ name: 'lvm', default: true, protocols: ['nfs'], description: 'x' }, { name: 'ceph', default: false, protocols: ['nfs', 'smb'], description: 'y' }]
  assert.deepEqual(typeOptions(types, 'smb').map(o => [o.value, o.disabled]), [['lvm', true], ['ceph', false]])
  assert.equal(typeOptions(types, 'nfs')[0].label, 'lvm (default)')
  assert.equal(roomText({ lvm: 80, ceph: 70 }), 'lvm 80 GB, ceph 70 GB')
  assert.equal(roomText({}), 'None')
})
