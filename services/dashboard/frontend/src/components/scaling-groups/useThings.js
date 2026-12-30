import { useEffect, useState } from 'react'
import { api } from '../../api.js'

const list = r => r?.items || r?.flavors || r?.pools || (Array.isArray(r) ? r : [])

/** What the forms of a scaling group offer. What cannot be read is left out. */
export default function useThings() {
  const [things, setThings] = useState({})
  useEffect(() => {
    const ask = {
      images: api.getImages, flavors: api.getFlavors, networks: api.getNetworks, securityGroups: api.getSecurityGroups,
      keypairs: api.getKeypairs, volumeTypes: api.getVolumeTypes, zones: api.getAvailabilityZones, pools: api.getAllPools,
    }
    let here = true
    Promise.allSettled(Object.values(ask).map(f => f())).then(answers => {
      if (!here) return
      const got = Object.fromEntries(Object.keys(ask).map((k, i) => [k, answers[i].status === 'fulfilled' ? answers[i].value : null]))
      setThings({
        ...Object.fromEntries(Object.entries(got).map(([k, v]) => [k, list(v)])),
        networks: list(got.networks).filter(n => !n.external),
        zones: (got.zones?.availabilityZoneInfo || []).map(z => z.zoneName),
      })
    })
    return () => { here = false }
  }, [])
  return things
}
