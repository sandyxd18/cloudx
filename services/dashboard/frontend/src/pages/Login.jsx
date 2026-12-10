import { useState, useEffect } from 'react'
import { useNavigate } from 'react-router-dom'
import Box from '@cloudscape-design/components/box'
import Button from '@cloudscape-design/components/button'
import Container from '@cloudscape-design/components/container'
import Form from '@cloudscape-design/components/form'
import FormField from '@cloudscape-design/components/form-field'
import Header from '@cloudscape-design/components/header'
import Input from '@cloudscape-design/components/input'
import Alert from '@cloudscape-design/components/alert'
import SpaceBetween from '@cloudscape-design/components/space-between'
import { api } from '../api.js'
import { useAuth, useToast } from '../context.jsx'
import { asksForCode, loginBody, mfaMethods, ssoErrorOf, ssoStartUrl } from '../utils/login.js'
import { signWithKey, webauthnAvailable } from '../utils/webauthn.js'

export default function LoginPage() {
  const [form, setForm] = useState({ username: '', password: '', project: '', totp: '' })
  const [needsCode, setNeedsCode] = useState(false)
  const [methods, setMethods] = useState([])
  const [keyBusy, setKeyBusy] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(() => ssoErrorOf(window.location.search))
  const [providers, setProviders] = useState([])
  const { checkSession } = useAuth()
  const toast = useToast()
  const navigate = useNavigate()

  useEffect(() => {
    toast.clear?.()
  }, [toast])

  // identity providers for "Sign in with ..." (none: no buttons; an older auth-api without SSO: none either)
  useEffect(() => {
    fetch('/api/auth/auth/sso/providers', { credentials: 'include' })
      .then(r => (r.ok ? r.json() : { items: [] }))
      .then(d => setProviders(d?.items || []))
      .catch(() => setProviders([]))
  }, [])

  const handleSubmit = async (e) => {
    e?.preventDefault?.()
    setError('')
    toast.clear?.()
    setLoading(true)
    try {
      const res = await api.login(loginBody(form))
      await signedIn(res)
    } catch (err) {
      if (asksForCode(err)) {
        setNeedsCode(true)
        setMethods(mfaMethods(err))
        setForm(f => ({ ...f, totp: '' }))
      } else {
        setError(err.message || 'Sign-in failed')
      }
    } finally {
      setLoading(false)
    }
  }

  const signedIn = async (res) => {
    await checkSession()
    if (res?.mfa_enrolment_required) {
      toast('Your project requires a second factor. Set one up, then sign in again.', 'warning')
      navigate('/security')
    } else {
      toast('Signed in successfully', 'success')
      navigate('/')
    }
  }

  const signInWithKey = async () => {
    setError('')
    setKeyBusy(true)
    try {
      const body = loginBody({ ...form, totp: '' })
      const begin = await api.webauthnLoginBegin(body)
      const credential = await signWithKey(begin.options)
      await signedIn(await api.webauthnLoginFinish({ challenge_id: begin.challenge_id, credential }))
    } catch (err) {
      setError(err?.name === 'NotAllowedError' ? 'The security key was not used (cancelled or timed out).' : (err.message || 'Sign-in failed'))
    } finally {
      setKeyBusy(false)
    }
  }

  const codeAllowed = methods.length === 0 || methods.includes('totp') || methods.includes('recovery')
  const keyAllowed = methods.includes('webauthn')

  return (
    <Box padding={{ top: 'xxxl' }}>
      <Box margin={{ top: 'xxl' }} padding="l">
        <div style={{ maxWidth: 420, margin: '0 auto' }}>
          <SpaceBetween size="l">
            <Box textAlign="center">
              <Box variant="h1">CloudX Console</Box>
              <Box variant="p" color="text-body-secondary">Private cloud management</Box>
            </Box>

            <Container header={<Header variant="h2">Sign in</Header>}>
              <form onSubmit={handleSubmit}>
                <Form
                  actions={
                    <Button variant="primary" loading={loading} formAction="submit" data-testid="login-submit">
                      {loading ? 'Signing in' : 'Sign in'}
                    </Button>
                  }
                >
                  <SpaceBetween size="m">
                    {error && <Alert type="error" statusIconAriaLabel="Error">{error}</Alert>}

                    <FormField label="Username">
                      <Input
                        value={form.username}
                        onChange={({ detail }) => setForm(f => ({ ...f, username: detail.value }))}
                        placeholder="admin"
                        autoFocus
                        controlId="login-username"
                      />
                    </FormField>

                    <FormField label="Password">
                      <Input
                        type="password"
                        value={form.password}
                        onChange={({ detail }) => setForm(f => ({ ...f, password: detail.value }))}
                        placeholder="••••••••"
                        controlId="login-password"
                      />
                    </FormField>

                    {needsCode && keyAllowed && (
                      <SpaceBetween size="xs">
                        <Button onClick={signInWithKey} loading={keyBusy} disabled={!webauthnAvailable()} iconName="key" data-testid="login-security-key">
                          Use security key
                        </Button>
                        {!webauthnAvailable() && <Box color="text-status-error" fontSize="body-s">This browser cannot use security keys here (they need https or localhost).</Box>}
                      </SpaceBetween>
                    )}

                    {needsCode && codeAllowed && (
                      <FormField label="Authentication code" description={methods.includes('totp') ? 'From your authenticator app, or one of your recovery codes' : 'One of your recovery codes'}>
                        <Input
                          value={form.totp}
                          onChange={({ detail }) => setForm(f => ({ ...f, totp: detail.value }))}
                          inputMode="numeric"
                          autoComplete="one-time-code"
                          autoFocus
                          controlId="login-totp"
                        />
                      </FormField>
                    )}

                    <FormField label="Project" description="Optional — defaults to your primary project scope">
                      <Input
                        value={form.project}
                        onChange={({ detail }) => setForm(f => ({ ...f, project: detail.value }))}
                        placeholder="default"
                        controlId="login-project"
                      />
                    </FormField>
                  </SpaceBetween>
                </Form>
              </form>
              {providers.length > 0 && (
                <Box margin={{ top: 'l' }}>
                  <SpaceBetween size="xs">
                    <Box color="text-body-secondary" fontSize="body-s" textAlign="center">or</Box>
                    {providers.map(p => (
                      <Button key={p.name} fullWidth iconName="external" href={ssoStartUrl(p.name, form.project)} data-testid={`login-sso-${p.name}`}>
                        Sign in with {p.display_name}
                      </Button>
                    ))}
                  </SpaceBetween>
                </Box>
              )}
            </Container>

            <Box textAlign="center" color="text-body-secondary" fontSize="body-s">
              CloudX private cloud dashboard
            </Box>
          </SpaceBetween>
        </div>
      </Box>
    </Box>
  )
}
