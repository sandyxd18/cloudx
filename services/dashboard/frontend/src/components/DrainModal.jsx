import { useEffect, useRef, useState } from 'react'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { planDrain, moveOutcome } from '../utils/drain.js'

const POLL_MS = 5000
const POLL_FAILURES = 3      // failed reads in a row before a server's state counts as unknown
const TIMEOUT_MS = 40 * 60 * 1000
const sleep = (ms) => new Promise(r => setTimeout(r, ms))

// Same as `cloudx host drain NODE`: disable the node, then move its servers away one at a time. Shows the plan first.
export default function DrainModal({ node, onDismiss, onDone }) {
  const [plan, setPlan] = useState(null)
  const [rows, setRows] = useState({})       // server id -> {result, reason}
  const [running, setRunning] = useState(false)
  const [finished, setFinished] = useState(false)
  const [error, setError] = useState('')
  const stop = useRef(false)

  useEffect(() => {
    Promise.all([api.getAllServers(), api.getVolumes()])
      .then(([s, v]) => setPlan(planDrain(node, s.items, v?.items || [])))
      .catch(e => setError(`Could not list the servers and volumes: ${e.message}`))
    return () => { stop.current = true }
  }, [node])

  const set = (id, row) => setRows(r => ({ ...r, [id]: row }))

  const waitFor = async (entry) => {
    const started = Date.now()
    let failures = 0
    while (!stop.current) {
      await sleep(POLL_MS)
      try {
        const out = moveOutcome(node, entry.action, await api.getServer(entry.id))
        failures = 0
        if (out.done) return out
      } catch (e) {
        if (++failures >= POLL_FAILURES) return { result: 'unknown', reason: `could not read the server ${failures} times in a row (${e.message})` }
      }
      if (Date.now() - started > TIMEOUT_MS) return { result: 'failed', reason: 'timed out after 40 minutes' }
    }
    return { result: 'unknown', reason: 'the dialog was closed while the move ran' }
  }

  const start = async () => {
    setRunning(true); setError('')
    try { await api.setComputeService(node, { disabled: true, disabled_reason: 'drain' }) }
    catch (e) { setError(`Could not disable ${node}: ${e.message}`); setRunning(false); return }
    let stopped = false
    for (const entry of plan) {
      if (stopped) { set(entry.id, { result: 'not started', reason: 'the drain stopped earlier' }); continue }
      if (entry.action === 'skip') { set(entry.id, { result: 'skipped', reason: entry.reason }); continue }
      set(entry.id, { result: 'moving', reason: entry.action })
      try {
        if (entry.action === 'live-migrate') await api.liveMigrateServer(entry.id)
        else await api.migrateServer(entry.id)
      } catch (e) {
        set(entry.id, { result: 'failed', reason: `the API refused the request: ${e.message}` })
        continue
      }
      const out = await waitFor(entry)
      set(entry.id, out)
      if (out.result === 'unknown') stopped = true  // it may still be moving: a second move would run beside it
      if (stop.current) break
    }
    setRunning(false); setFinished(true); onDone()
  }

  const moved = plan ? plan.filter(e => rows[e.id]?.result === 'migrated').length : 0
  const left = plan ? plan.length - moved : 0

  return (
    <Modal
      visible
      size="large"
      onDismiss={() => { if (!running) onDismiss() }}
      header={`Drain ${node}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={onDismiss} disabled={running}>{finished ? 'Close' : 'Cancel'}</Button>
            {!finished && (
              <Button variant="primary" loading={running} disabled={!plan} onClick={start} data-testid="drain-start">
                {plan && plan.length === 0 ? 'Disable node' : 'Disable node and move servers'}
              </Button>
            )}
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}
        <Box>
          The node is disabled, then each server on it is moved away one at a time: running servers live, stopped ones cold. A server
          that cannot move (another status, or a local LVM volume on {node}) is skipped. Keep this dialog open while it runs.
        </Box>
        {finished && (
          <Alert type={left ? 'warning' : 'success'}>
            {left
              ? `${left} of ${plan.length} server(s) were skipped or failed and are still on ${node}.`
              : `All ${plan.length} server(s) moved off ${node}.`}
            {' '}{node} stays disabled; enable it on the Hypervisors page to put it back in service.
          </Alert>
        )}
        <Table
          variant="embedded"
          loading={!plan && !error}
          loadingText="Reading the servers on the node"
          items={plan || []}
          trackBy="id"
          columnDefinitions={[
            { id: 'server', header: 'Server', cell: e => e.server, isRowHeader: true },
            { id: 'action', header: 'Plan', cell: e => e.action },
            { id: 'result', header: 'Result', cell: e => rows[e.id]?.result || '—' },
            { id: 'reason', header: 'Detail', cell: e => rows[e.id]?.reason || e.reason },
          ]}
          empty={<Box textAlign="center" color="text-status-inactive">No servers on {node}</Box>}
        />
      </SpaceBetween>
    </Modal>
  )
}
