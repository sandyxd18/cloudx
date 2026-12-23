/**
 * useEventStream: what happens in the user's project, as it happens (WebSocket /ws/events).
 *
 *   const { lastEvent } = useEventStream()
 *   useEffect(() => { if (lastEvent?.type?.startsWith('server.')) load() }, [lastEvent, load])
 *
 * Reconnects with a growing delay, except when the dashboard says that there is no login (4401) or that this page is not
 * its own (4403). Switching the project opens a new connection.
 */
import { useState, useEffect } from 'react'
import { useAuth } from '../context.jsx'

const WS_URL = `${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/ws/events`
const FINAL = [4401, 4403]

export default function useEventStream() {
  const [lastEvent, setLastEvent] = useState(null)
  const [connected, setConnected] = useState(false)
  const { user } = useAuth()
  const project = user?.project_id

  useEffect(() => {
    let ws, timer, delay = 1000, stopped = false

    const connect = () => {
      ws = new WebSocket(WS_URL)
      ws.onopen = () => setConnected(true)
      ws.onmessage = (event) => {
        delay = 1000
        try { setLastEvent(JSON.parse(event.data)) } catch { /* not an event */ }
      }
      ws.onclose = ({ code }) => {
        if (stopped) return
        setConnected(false)
        if (FINAL.includes(code)) return
        timer = setTimeout(connect, delay)
        delay = Math.min(delay * 1.5, 30000)
      }
    }
    connect()
    return () => { stopped = true; clearTimeout(timer); ws.close() }
  }, [project])

  return { lastEvent, connected }
}
