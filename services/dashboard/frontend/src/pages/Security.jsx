import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import Alert from '@cloudscape-design/components/alert'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import ContentLayout from '@cloudscape-design/components/content-layout'
import CopyToClipboard from '@cloudscape-design/components/copy-to-clipboard'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs'
import Modal from '@cloudscape-design/components/modal'
import SpaceBetween from '@cloudscape-design/components/space-between'
import Table from '@cloudscape-design/components/table'
import { api } from '../api.js'
import { useAuth, useToast } from '../context.jsx'
import { createKey, webauthnAvailable } from '../utils/webauthn.js'

// The caller's own second factors: an authenticator app (TOTP) and security keys (WebAuthn).
// With an enrolment session (mfa_required and no factor yet) this is the only page that works.
export default function SecurityPage() {
  const toast = useToast()
  const navigate = useNavigate()
  const { user, logout } = useAuth()
  const enrolment = !!user?.mfa_enrolment
  const [status, setStatus] = useState(null)
  const [keys, setKeys] = useState([])
  const [loading, setLoading] = useState(true)
  const [totpSetup, setTotpSetup] = useState(null)   // {secret, uri} while waiting for the first code
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState('')
  const [recovery, setRecovery] = useState(null)      // recovery codes, shown once
  const [disableOpen, setDisableOpen] = useState(false)
  const [keyName, setKeyName] = useState('')
  const [removeKey, setRemoveKey] = useState(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [s, k] = await Promise.all([api.getMfa(), api.getWebauthnKeys().catch(() => ({ items: [] }))])
      setStatus(s)
      setKeys(k?.items || [])
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setLoading(false)
    }
  }, [toast])

  useEffect(() => { load() }, [load])

  const afterFirstFactor = (codes) => {
    if (codes?.length) setRecovery(codes)
  }

  const startTotp = async () => {
    setBusy('totp')
    try {
      setTotpSetup(await api.totpEnrol())
      setCode('')
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setBusy('')
    }
  }

  const confirmTotp = async () => {
    setBusy('confirm')
    try {
      const res = await api.totpConfirm(code.replace(/\s+/g, ''))
      setTotpSetup(null)
      afterFirstFactor(res?.recovery_codes)
      toast('Authenticator app is on', 'success')
      load()
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setBusy('')
    }
  }

  const disableTotp = async () => {
    setBusy('disable')
    try {
      await api.totpDisable(code.replace(/\s+/g, ''))
      setDisableOpen(false)
      toast('Authenticator app is off', 'success')
      load()
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setBusy('')
    }
  }

  const addKey = async () => {
    setBusy('key')
    try {
      const begin = await api.webauthnRegisterBegin()
      const credential = await createKey(begin.options)
      const res = await api.webauthnRegisterFinish({ challenge_id: begin.challenge_id, credential, name: keyName.trim() || 'security key' })
      afterFirstFactor(res?.recovery_codes)
      setKeyName('')
      toast(`Security key "${res.name}" added`, 'success')
      load()
    } catch (e) {
      toast(e?.name === 'NotAllowedError' ? 'The security key was not used (cancelled or timed out).' : e.message, 'error')
    } finally {
      setBusy('')
    }
  }

  const confirmRemoveKey = async () => {
    setBusy('remove')
    try {
      await api.deleteWebauthnKey(removeKey.id)
      setRemoveKey(null)
      toast('Security key removed', 'success')
      load()
    } catch (e) {
      toast(e.message, 'error')
    } finally {
      setBusy('')
    }
  }

  const signInAgain = async () => {
    await logout()
    navigate('/login')
  }

  const hasFactor = !!status?.enabled || keys.length > 0

  return (
    <ContentLayout header={<Header variant="h1" description="Second factors for signing in: an authenticator app or security keys">Security</Header>}>
      <SpaceBetween size="l">
        {enrolment && (
          <Alert type="warning" header="A second factor is required"
            action={hasFactor ? <Button onClick={signInAgain}>Sign in again</Button> : null}>
            Your project or domain requires a second factor. Set one up below, then sign in again. Until then this session can only manage your second factors.
          </Alert>
        )}

        {recovery && (
          <Alert type="info" header="Recovery codes" dismissible onDismiss={() => setRecovery(null)}>
            <SpaceBetween size="s">
              <Box>Each code works once, when you cannot use your app or key. They are shown only now: keep them somewhere safe.</Box>
              <Box variant="code">{recovery.join('  ')}</Box>
              <CopyToClipboard variant="button" textToCopy={recovery.join('\n')} copyButtonText="Copy codes" copySuccessText="Copied" copyErrorText="Copy failed" />
            </SpaceBetween>
          </Alert>
        )}

        <Container header={<Header variant="h2" description="A six-digit code from an app such as Google Authenticator or FreeOTP"
          actions={status?.enabled
            ? <Button onClick={() => { setCode(''); setDisableOpen(true) }}>Turn off</Button>
            : <Button onClick={startTotp} loading={busy === 'totp'} disabled={!!totpSetup}>Set up</Button>}>Authenticator app</Header>}>
          {totpSetup ? (
            <SpaceBetween size="m">
              <Box>Add this account to your app (paste the link, or type the secret), then enter the code it shows.</Box>
              <KeyValuePairs columns={1} items={[
                { label: 'Secret', value: <CopyToClipboard variant="inline" textToCopy={totpSetup.secret} copySuccessText="Copied" copyErrorText="Copy failed" /> },
                { label: 'Link (otpauth)', value: <CopyToClipboard variant="inline" textToCopy={totpSetup.uri} copySuccessText="Copied" copyErrorText="Copy failed" /> },
              ]} />
              <FormField label="Code from the app">
                <Input value={code} onChange={({ detail }) => setCode(detail.value)} inputMode="numeric" autoComplete="one-time-code" />
              </FormField>
              <SpaceBetween direction="horizontal" size="xs">
                <Button variant="primary" onClick={confirmTotp} loading={busy === 'confirm'} disabled={!code.trim()}>Turn on</Button>
                <Button variant="link" onClick={() => setTotpSetup(null)}>Cancel</Button>
              </SpaceBetween>
            </SpaceBetween>
          ) : (
            <Box color="text-body-secondary">{loading ? 'Loading…' : status?.enabled ? `On. Recovery codes left: ${status.recovery_codes_left}.` : 'Off.'}</Box>
          )}
        </Container>

        <Table
          loading={loading}
          items={keys}
          trackBy="id"
          variant="container"
          header={<Header variant="h2" counter={`(${keys.length})`} description="A USB, NFC or built-in key (Windows Hello, Touch ID). Works on the dashboard only; the CLI uses the app."
            actions={
              <SpaceBetween direction="horizontal" size="xs">
                <Input value={keyName} onChange={({ detail }) => setKeyName(detail.value)} placeholder="Name, e.g. yubikey" ariaLabel="Key name" />
                <Button onClick={addKey} loading={busy === 'key'} disabled={!webauthnAvailable()} data-testid="add-security-key">Add security key</Button>
              </SpaceBetween>
            }>Security keys</Header>}
          columnDefinitions={[
            { id: 'name', header: 'Name', cell: k => k.name },
            { id: 'created', header: 'Added', cell: k => new Date(k.created_at + 'Z').toLocaleString() },
            { id: 'used', header: 'Last used', cell: k => k.last_used_at ? new Date(k.last_used_at + 'Z').toLocaleString() : '-' },
            { id: 'actions', header: '', cell: k => <Button variant="inline-link" onClick={() => setRemoveKey(k)}>Remove</Button> },
          ]}
          empty={<Box textAlign="center" color="text-body-secondary">{webauthnAvailable() ? 'No security key yet.' : 'This browser cannot use security keys here (they need https or localhost).'}</Box>}
        />

        <Modal visible={disableOpen} onDismiss={() => setDisableOpen(false)} header="Turn off the authenticator app"
          footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setDisableOpen(false)}>Cancel</Button>
            <Button variant="primary" onClick={disableTotp} loading={busy === 'disable'} disabled={!code.trim()}>Turn off</Button>
          </SpaceBetween></Box>}>
          <FormField label="A current code or a recovery code">
            <Input value={code} onChange={({ detail }) => setCode(detail.value)} autoComplete="one-time-code" />
          </FormField>
        </Modal>

        <Modal visible={!!removeKey} onDismiss={() => setRemoveKey(null)} header="Remove security key"
          footer={<Box float="right"><SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={() => setRemoveKey(null)}>Cancel</Button>
            <Button variant="primary" onClick={confirmRemoveKey} loading={busy === 'remove'}>Remove</Button>
          </SpaceBetween></Box>}>
          Remove "{removeKey?.name}"? You will not be able to sign in with it any more.
        </Modal>
      </SpaceBetween>
    </ContentLayout>
  )
}
