import { useEffect, useState } from 'react'
import Box from '@cloudscape-design/components/box'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import StatusIndicator from '@cloudscape-design/components/status-indicator'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'
import { api } from '../api.js'

// The first byte of every message says what it is (docs/container.md).
const [INPUT, OUTPUT, ERRORS, END, SIZE] = [0, 1, 2, 3, 4]
const message = (kind, text) => {
  const data = new TextEncoder().encode(text)
  const all = new Uint8Array(data.length + 1)
  all[0] = kind
  all.set(data, 1)
  return all
}

/** A shell in a running container. */
export default function ContainerTerminal({ container, onDismiss }) {
  const [box, setBox] = useState(null) // the window puts it on the page after the first render
  const [state, setState] = useState({ type: 'loading', text: 'Connecting' })

  useEffect(() => {
    if (!box) return
    let gone = false
    let ws = null
    const term = new Terminal({
      cursorBlink: true, fontSize: 13, scrollback: 5000,
      fontFamily: '"JetBrains Mono", "Fira Code", Menlo, Consolas, monospace',
      theme: { background: '#0f1117', foreground: '#d1d5db', cursor: '#7aa2f7' },
    })
    const fit = new FitAddon()
    term.loadAddon(fit)
    term.open(box)
    const send = m => { if (ws?.readyState === WebSocket.OPEN) ws.send(m) }
    const resize = () => {
      try { fit.fit() } catch { return } // it has no size while the window opens
      send(message(SIZE, JSON.stringify({ cols: term.cols, rows: term.rows })))
    }
    const observer = new ResizeObserver(resize)
    observer.observe(box)
    term.onData(d => send(message(INPUT, d)))

    api.execInContainer(container.id, { command: ['sh'], tty: true }).then(({ token }) => {
      if (gone) return
      const scheme = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      let ended = false
      ws = new WebSocket(`${scheme}//${window.location.host}/container-exec/${token}`)
      ws.binaryType = 'arraybuffer'
      ws.onopen = () => { setState({ type: 'success', text: 'Connected' }); resize(); term.focus() }
      ws.onmessage = e => {
        const data = new Uint8Array(e.data)
        if (data[0] === OUTPUT || data[0] === ERRORS) term.write(data.subarray(1))
        if (data[0] === END) {
          ended = true
          setState({ type: 'stopped', text: `The shell ended with code ${JSON.parse(new TextDecoder().decode(data.subarray(1))).exit_code}` })
        }
      }
      ws.onclose = e => { if (!gone && !ended) setState({ type: 'error', text: e.reason || 'The connection ended' }) }
    }).catch(e => { if (!gone) setState({ type: 'error', text: e.message }) })

    return () => {
      gone = true
      observer.disconnect()
      ws?.close()
      term.dispose()
    }
  }, [box, container.id])

  return (
    <Modal visible size="max" onDismiss={onDismiss} header={`Shell: ${container.name}`}>
      <SpaceBetween size="s">
        <StatusIndicator type={state.type}>{state.text}</StatusIndicator>
        <div ref={setBox} aria-label={`Shell in ${container.name}`} style={{ height: '60vh', background: '#0f1117', padding: 8 }} />
        <Box color="text-body-secondary" fontSize="body-s">Runs sh in the container. Closing this window ends the shell.</Box>
      </SpaceBetween>
    </Modal>
  )
}
