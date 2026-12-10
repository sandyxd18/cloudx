// The sign-in of a user with MFA is two steps: auth-api answers 401 "mfa_required" to a password alone, and the page then asks for a code.
export const asksForCode = (err) => err?.message === 'mfa_required'

export const loginBody = (form) => {
  const body = { username: form.username, password: form.password }
  const project = form.project?.trim()
  if (project) body.project = project
  const code = (form.totp || '').replace(/\s+/g, '')
  if (code) body.totp = code
  return body
}

// The second factors the user can answer with (auth-api names them; an older auth-api names none: a code then).
export const mfaMethods = (err) => err?.data?.methods?.length ? err.data.methods : ['totp']
