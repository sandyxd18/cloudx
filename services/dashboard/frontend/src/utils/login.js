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
