# Identity: token scopes, application credential rotation and trusts

These are the `auth-api` calls added after the basic login, access keys and application credentials. Examples use `curl` against the auth API (port 8005 on the controller; set `AUTH=http://<controller>:8005`) and a token in `$TOKEN`. The tables in [feature-comparison.md](feature-comparison.md) list the other Identity endpoints. Two migrations belong to this page (`auth_0008`, `auth_0009`): run `cloudx-manage db sync` after upgrading.

## Token scopes

`POST /auth/tokens` takes an optional `scope` with exactly one of `project`, `domain` or `system`:

```bash
# project scope (the same as the older top-level "project" field)
curl -s -X POST $AUTH/auth/tokens -H 'Content-Type: application/json' \
  -d '{"username": "alice", "password": "...", "scope": {"project": "web"}}'

# domain scope
curl -s -X POST $AUTH/auth/tokens -H 'Content-Type: application/json' \
  -d '{"username": "bob", "password": "...", "scope": {"domain": "d1"}}'

# system scope
curl -s -X POST $AUTH/auth/tokens -H 'Content-Type: application/json' \
  -d '{"username": "admin", "password": "...", "scope": {"system": true}}'
```

`scope.domain` is a domain name or id. The top-level `domain` field is a different thing: it only picks between users of the same name in several domains.

| Scope | Who may ask | The token |
|---|---|---|
| `project` | a member of that project, or an admin (as before) | `scope_type` `project`, the project's id and name |
| `domain` | a domain admin of that domain, or an admin | `scope_type` `domain`, `domain_id` set, `domain_admin` true, **no project** (`project_id` is empty); `role` is the user's own |
| `system` | an admin | `scope_type` `system`, `role` `admin`, the user's home project |

The domain response has `"scope": {"type": "domain", "domain_id": "..."}`; the system response has `"scope": {"type": "system", ...}` next to the usual `project`.

Errors:

- 400: `scope` with none or more than one of the three fields; a top-level `project` together with a domain or system scope; a top-level `project` that differs from `scope.project`.
- 403: a domain scope from a user who is neither admin nor domain admin of that domain. A domain admin who names a domain that does not exist gets the same 403 as for another domain, so the answer does not show which domains exist. An admin gets 404 for an unknown domain. A disabled domain gives 403. A system scope from a non-admin gives 403.

A domain-scoped token has no project. Every service accepts it:

- Lists show the resources of every project in the domain, and only that domain, also when the token belongs to an admin (an admin's role still allows admin-only actions).
- Showing, changing, deleting and actions (`POST /servers/{id}/reboot` and the like) work on resources of those projects; a resource of another domain is 404.
- Creating needs a project-scoped token: a `POST` or `PUT` on a collection (`POST /servers`, `POST /buckets`) answers `400 creating a resource needs a project-scoped token`, and so does any other request that would write a resource without a project.
- object-store finds a bucket by name in the domain's projects; when two projects of the domain use the same name the answer is `409`, and a project-scoped token is needed.
- On `auth-api`, `POST /groups` and `POST /access-keys` refuse it. `billing-api` accepts it fully (`ACCEPT_DOMAIN_SCOPE=true`, set by billing itself). A service started with `ACCEPT_DOMAIN_SCOPE=false` refuses domain tokens with `403 project-scoped token required`.

From the CLI: `cloudx auth login --scope domain:<ref>` (or `system`, or `project:<ref>`) keeps the scoped token in `~/.cloudx/credentials` instead of making an access key, and `CLOUDX_USERNAME`/`CLOUDX_PASSWORD` logins take the same values in `CLOUDX_SCOPE`. A token lives `AUTH_TOKEN_EXPIRE_HOURS` (default 24); log in again after that.

## Roles of an application credential

The `roles` of an application credential must be a non-empty list without duplicates from `admin`, `member` and `reader` (400 otherwise), and the credential's user must hold every one of them in their project (403 otherwise; `admin` covers `member` and `reader`). When an admin creates a credential for another user, the roles are checked against that user, not against the admin. If `roles` is left out, the credential gets `["member"]`, or the user's own role when they do not hold `member`.

The check is made again at every login: the token carries only the credential's roles that the user still holds at that moment, and the login answers 401 when none is left. A credential therefore loses power when its user is demoted, and credentials created by an older version with roles the user never held give no more than the user has.

## Rotating an application credential

```bash
curl -s -X POST $AUTH/v3/users/alice/application_credentials/ci/rotate \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"grace_seconds": 300}'
```

`grace_seconds` is optional (0 to 86400, default 0). The user (name or id) and the credential (name or id) come from the path; a user can rotate their own credentials, an admin anyone's. The answer is the credential as in `GET`, plus the new `secret`, which is shown only here:

```json
{"id": "...", "name": "ci", "user_id": "...", "roles": ["member"], "enabled": true, "secret": "...", ...}
```

During the grace period `POST /auth/tokens/application-credential` accepts the new secret and the one just replaced. With the default 0 the old secret stops working at once. Rotating again inside a grace period ends the older window: only the secret that was current at that moment keeps working.

CLI:

```bash
cloudx auth appcred rotate alice ci --grace-seconds 300
```

It prints the new secret once. This is the only `appcred` command; creating, listing and deleting credentials go through the API (`/v3/users/{user}/application_credentials`).

## Trusts

A trust lets one user (the trustor) hand some of their roles in one project to another user (the trustee). The trustee exchanges it for a token that acts as the trustor.

Create a trust as the trustor:

```bash
curl -s -X POST $AUTH/v3/OS-TRUST/trusts -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"trustee_user_id": "bob", "project_id": "web", "roles": ["member"],
       "expires_at": "2026-12-01T00:00:00Z", "remaining_uses": 5}'
```

| Field | Meaning |
|---|---|
| `trustee_user_id` | user id or username of the trustee |
| `project_id` | project name or id; defaults to the project of the caller's token |
| `roles` | non-empty list without duplicates from `admin`, `member`, `reader`; the first becomes the `role` of the issued token |
| `expires_at` | optional, ISO 8601, in the future |
| `remaining_uses` | optional, at least 1; each exchange uses one. Left out, the trust can be used any number of times |

The answer (201) holds `id`, `trustor_user_id`, `trustee_user_id`, `project_id`, `roles`, `expires_at`, `remaining_uses` and `created_at`.

Rules at creation:

- The trustor is the caller. The caller must be a member of the project, or be an admin (the user's own `role` is `admin`).
- Every role in the list must be one the trustor holds in that project (`reader` < `member` < `admin`): 403 otherwise.
- The trustee must be another, enabled user in the trustor's domain; an admin may name a user of any domain.

The trustee exchanges the trust with their own token:

```bash
curl -s -X POST $AUTH/auth/tokens/trust -H "Authorization: Bearer $TRUSTEE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"trust_id": "<id>"}'
```

The answer (201) is `{"token": "...", "expires_in": ..., "method": "trust"}`. In the token, `sub` is the trustor and the claims `trust_id` and `trustee_id` name the trust and the trustee. The roles are those of the trust that the trustor still holds when the exchange happens; the trustor's domain-admin right is not carried over.

| Answer | When |
|---|---|
| 403 | the caller is not the trustee |
| 401 | the trust id is unknown, or the trust is revoked, expired or out of uses, or the trustor or project is disabled, or the trustor left the project or lost every role of the trust |

Every successful exchange writes an audit entry `trust.token` with the trustor's and the trustee's user ids (`GET /audit-logs`). A request that fails a check does not use up a use.

What a trust token can do:

- On other services it works as the trustor within the delegated roles.
- On `auth-api` it is read-only. Any call other than `GET`, `HEAD` or `OPTIONS` answers `403 trust tokens cannot modify identity`, except logout (`DELETE /auth/tokens/current`). A trust token therefore cannot create trusts, change users, roles or credentials, or exchange another trust.
- compute's `PUT /os-quota-sets/{project}` forwards the caller's token to auth-api's `PUT /projects/{p}/quota`, so a trust token gets `403 trust tokens cannot modify identity` there.
- A trust can be redeemed by a trustee whose token has the reader role or comes from an application credential, because `/auth/tokens*` is exempt from the reader check. The token that is issued carries only the trust's roles.

Other calls:

```bash
curl -s $AUTH/v3/OS-TRUST/trusts -H "Authorization: Bearer $TOKEN"                # trusts you gave or received (an admin sees all)
curl -s $AUTH/v3/OS-TRUST/trusts/<id> -H "Authorization: Bearer $TOKEN"           # trustor, trustee or admin
curl -s -X DELETE $AUTH/v3/OS-TRUST/trusts/<id> -H "Authorization: Bearer $TOKEN" # trustor or admin; 204
```

`DELETE` revokes the trust: it no longer shows in the list and cannot be exchanged, and tokens already issued from it stop working: auth-api answers `401 trust revoked` at once, the other services within 30 seconds (they cache the answer of `/auth/tokens/validate` that long; with `REVOCATION_CHECK=false`, or while auth-api cannot be reached, they do not ask). The same happens when the trust expires or its row is deleted. A token issued from a trust expires no later than the trust does (and no later than `AUTH_TOKEN_EXPIRE_HOURS`, default 24, after it was issued), and `expires_in` in the answer is the real remaining lifetime. To bound the damage of a leaked token, give the trust a short life and a small `remaining_uses`.

## Fernet tokens

auth-api issues JWTs (signed with `auth_secret_key`) unless `auth_token_format = fernet` is set in `cloudx.conf`. A Fernet token carries the same claims, encrypted, so a client cannot read them, and its keys can be rotated without logging anybody out.

Set up once, on one node, as root:

```bash
sudo cloudx-manage fernet setup        # /etc/cloudx/fernet-keys: 0 (staged) and 1 (primary), mode 0600, owner cloudx
```

Copy the directory to every node that runs an API service (each service reads the keys to check tokens), then set `auth_token_format = fernet` on the auth-api nodes and restart auth-api:

```bash
for n in ctl02 ctl03 comp01 comp02; do sudo rsync -a --delete /etc/cloudx/fernet-keys/ root@$n:/etc/cloudx/fernet-keys/; done
```

Rotation, as in Keystone: `0` is the staged key (accepted, not yet used to issue), the highest number is the primary key (issues tokens), the others are kept so tokens issued before a rotation stay valid.

```bash
sudo cloudx-manage fernet rotate                  # staged -> new primary, new staged key, keeps 3 keys (--max-active)
```

Rotate on one node and copy the directory to the others right after. A node that has not got the new files yet still accepts the new tokens, because their key was its staged key; that is why the staged key exists. Keep `--max-active` large enough that a key is not removed while tokens made with it are still valid: with the default 24-hour tokens and a daily rotation, 3 is enough.

- Both formats are always accepted, whatever `auth_token_format` says, so switching does not log anybody out; JWTs keep working until they expire.
- `auth_fernet_key_repository` moves the directory (default `/etc/cloudx/fernet-keys`); the services read it within 2 seconds of a change.
- With `auth_token_format = fernet` and no primary key, a login answers `503 token keys are not available` rather than falling back to a JWT.
- The console tokens of the noVNC proxy stay JWTs signed with a key derived from `auth_secret_key`.

## Second factor (TOTP and security keys)

A user can add a second factor to the password: an authenticator app (any RFC 6238 app: 30 seconds, 6 digits, SHA-1), one or more security keys (WebAuthn: USB/NFC keys, Windows Hello, Touch ID), or both. It is off until the user adds one. An admin can also make it compulsory for a project or a domain.

```bash
cloudx auth mfa enable      # shows a secret and an otpauth:// URI, asks for the first code, then prints 10 recovery codes
cloudx auth mfa status      # app on/off, number of security keys, recovery codes left
cloudx auth mfa disable     # needs a code from the app or a recovery code
cloudx auth mfa reset USER  # admin (a domain admin for its own domain): removes the app, every key and the recovery codes
```

Security keys are added, listed and removed on the dashboard (user menu, **Security (MFA)**), which also sets up the app. The CLI cannot use a key: a user who has only keys signs in on the CLI with a recovery code, and a user with neither app nor recovery codes left is told to sign in on the dashboard.

API:

- App: `POST /auth/mfa/totp` makes the secret (still off), `POST /auth/mfa/totp/confirm {"code"}` switches it on, `POST /auth/mfa/totp/disable {"code"}`.
- Keys: `POST /auth/mfa/webauthn/register/begin` gives `{challenge_id, options}` for `navigator.credentials.create()`, `POST /auth/mfa/webauthn/register/finish {challenge_id, credential, name}` stores the key, `GET /auth/mfa/webauthn/credentials`, `DELETE /auth/mfa/webauthn/credentials/{id}`.
- `GET /auth/mfa` (`enabled`, `recovery_codes_left`, `webauthn_credentials`), and `DELETE /users/{user}/mfa` for the admin reset.
- The first factor a user adds, app or key, returns the 10 recovery codes **once**. Later factors share the same codes.

- **Login with a code.** For a user with a second factor, `POST /auth/tokens` without `totp` answers `401 {"detail": "mfa_required"}` with the headers `X-Cloudx-MFA: required` and `X-Cloudx-MFA-Methods` (`totp`, `webauthn`, `recovery`: what this user can answer with), and no token. With `"totp": "<code or recovery code>"` it works as before, scopes included. `cloudx auth login` asks for the code when it gets `mfa_required` (`--totp` gives it up front), the dashboard login page shows a code field, and a script that signs in with `CLOUDX_USERNAME`/`CLOUDX_PASSWORD` gives the code in `CLOUDX_TOTP`.
- **Login with a key.** `POST /auth/tokens/webauthn/begin` takes the same body as `/auth/tokens` (password, project or scope) and gives `{challenge_id, options}` for `navigator.credentials.get()`. `POST /auth/tokens/webauthn/finish {challenge_id, credential}` checks the key's signature and returns the token. A challenge lasts 5 minutes and works once. The dashboard shows **Use security key** when the methods include `webauthn`.
- **Key settings.** Keys need `auth_webauthn_rp_id` in `cloudx.conf` (the host name users open the dashboard on, e.g. `cloud.example.org`) and, if the dashboard is not on `https://<rp_id>`, `auth_webauthn_origins` (comma-separated, e.g. `https://cloud.example.org:8443`). Without `auth_webauthn_rp_id` the key routes answer 503. Browsers allow keys on https pages and on `http://localhost` only. A key is bound to the rp id: changing it later makes every stored key useless.
- **Where the secrets are.** The app secret is in key-manager, as a secret that auth makes through `/internal/secrets`; the TOTP key is the first 20 bytes of it. The auth database holds only the id of that secret, the SHA-256 of each unused recovery code, counters, and the public key and signature counter of each security key. If key-manager cannot be reached, a login with the app is refused (502), never let through on the password alone. Turning the app off deletes the secret.
- **A code works once.** A code of a step that was already used is refused, so a code that was watched over a shoulder cannot be replayed. The window is one step (30 s) either way. Each recovery code also works once. A key whose signature counter goes backwards is refused (a cloned key).
- **Lockout.** Five wrong codes in a row lock the MFA login of that user for 5 minutes (429, even for a right code); a right code resets the count.

### MFA required per project or domain

```bash
cloudx auth project set PROJECT --mfa-required      # admin, or a domain admin for its own domain
cloudx auth domain set DOMAIN --mfa-required        # admin: every project of the domain
cloudx auth project set PROJECT --no-mfa-required
```

The dashboard has **Require MFA** buttons on the Projects and Domains tabs (Identity). API: `"mfa_required": true` in `PUT /projects/{id}` or `PATCH /v3/domains/{id}`.

- A user who signs in to such a project (or a project of such a domain) and has a second factor is asked for it as usual.
- A user who has **none** still gets a token, but an **enrolment token**: it lasts 15 minutes, the login answer says `"mfa_enrolment_required": true`, and it works only for the MFA routes above, `GET /auth/tokens/validate` and logout. Every other route of auth and every other service refuses it with 403. The dashboard sends that user to the Security page, the CLI saves the token and says to run `cloudx auth mfa enable`. After adding a factor the user signs in again.
- Switching into such a project with an existing token (`POST /session/switch-project`, the dashboard's project switcher) is refused with 403 when the user has no second factor.
- While a project or domain requires MFA, a user there cannot switch off the app or remove the last key (409).
- Setting the flag does not end tokens already issued; they stay valid until they expire.

- **Not covered by MFA:** access keys and application credentials (as in OpenStack), so `cloudx auth login` still saves an access key for later commands after the code was given once; `mfa_required` does not apply to them either. Trust tokens are not affected by `mfa_required`.
- **Upgrade.** `cloudx-manage db sync` adds the columns and tables (migrations `auth_0010`, `auth_0012` for `mfa_required`, `auth_0013` for security keys); every user starts with MFA off, and no project or domain requires it.

## Single sign-on (OpenID Connect)

Users of a domain can sign in through an external identity provider (IdP) that speaks OpenID Connect, such as Keycloak. auth-api is the OIDC client: it holds the client secret (in key-manager), talks to the provider, checks the id_token and issues an ordinary CloudX token. For SAML providers see [the next section](#single-sign-on-saml).

**At the provider** (Keycloak as the example): a confidential client (client authentication on) with the standard flow and the OAuth 2.0 device authorization grant enabled, PKCE method S256, the dashboard callback `https://<dashboard>/api/auth/session/sso/callback` as a valid redirect URI, and a "Group Membership" mapper that puts the user's groups in a `groups` claim of the id_token (full group path off, or map the paths).

**In CloudX** (an admin registers the provider; the admin or the domain admin maps groups):

```bash
cloudx auth idp create kc --domain acme --issuer https://sso.example.org/realms/acme \
    --client-id cloudx --redirect-uri https://cloud.example.org/api/auth/session/sso/callback \
    --display-name "Acme SSO"                                     # asks for the client secret
cloudx auth idp mapping add kc --group developers --project web --role member
cloudx auth idp mapping add kc --group auditors --project web --role reader
cloudx auth idp mapping add kc --group '*' --project sandbox --role member   # every user of the provider
cloudx auth idp list | show kc | set kc --disable | delete kc
cloudx auth idp mapping list kc | remove kc MAPPING_ID
```

API: `GET|POST /identity-providers`, `GET|PATCH|DELETE /identity-providers/{ref}`, `GET|POST /identity-providers/{ref}/mappings`, `DELETE /identity-providers/{ref}/mappings/{id}` (policy actions `identity:idp:*`, see [policy.md](policy.md)). The client secret is write-only: it goes to key-manager and is never returned.

**Signing in.** The dashboard login page shows a "Sign in with ..." button for each enabled provider (`GET /auth/sso/providers`, no token needed). On the CLI:

```bash
cloudx auth login --sso kc [--project web]
# Open this link in a browser and sign in: https://sso.example.org/realms/acme/device?user_code=ABCD-EFGH
```

- **Browser:** the dashboard asks auth-api for the authorization URL (`POST /auth/sso/{idp}/authorize {redirect_uri, project}`), which uses PKCE (S256), a random `state` and a `nonce`. The state is also kept in an HttpOnly cookie of that browser, so a code brought back by another browser is refused. The provider sends the browser back to the callback; the dashboard gives the code to `POST /auth/sso/callback` and opens the session. Errors come back to the login page.
- **CLI:** device code. `POST /auth/sso/{idp}/device` gives a `request_id`, a user code and a link; the CLI polls `POST /auth/sso/device/token {request_id}` (`authorization_pending`, `slow_down` until the user approves). The CLI saves the token, not an access key, so the user signs in again when it expires.
- A login request lasts 10 minutes and works once.
- **What is checked:** the discovery document must name exactly the registered issuer; the id_token must be signed with a key from the provider's JWKS (RS/ES/PS algorithms only), with that issuer, the client id as audience, a valid expiry (60 s leeway), the login's nonce, and a subject.
- **Users and roles:** the first login makes a user in the provider's domain (the username from `preferred_username`, the email if no one else uses it). The user has no password. At every login the mappings that match the user's groups are applied: one role assignment per mapped project (the highest role if several match), and assignments that no longer match are removed. The home project is the first matching mapping; `--project` (or the project field of the login page) picks another mapped project. No matching group: `403`, and no user is made. A local user with the same name in the domain is never taken over (`409`).
- **Roles:** a mapping gives `member` or `reader` only. A project admin role is a cloud-wide admin in auth-api today, so a provider group must not be able to grant it; give it by hand if needed.
- **MFA:** where `mfa_required` is set, an SSO login is accepted only if the provider is registered with `--mfa-trusted` (it does the second factor itself); otherwise `403`. Local TOTP and security keys are not used for SSO users.
- **Disabling and deleting:** a disabled provider cannot be used. Deleting it removes its mappings and pending logins; its users stay but are disabled.
- **Not done:** logout at the provider (dashboard logout ends the CloudX session only); a dashboard page to manage providers (CLI and API only).
- **Settings:** `dashboard_public_url` in `cloudx.conf` when the dashboard is behind a proxy that does not pass `X-Forwarded-Proto`/`X-Forwarded-Host`: it decides the callback URL sent to the provider. auth-api must reach the provider's discovery, JWKS and token endpoints.
- **Upgrade.** Migration `auth_0014` (providers, mappings, pending logins, two columns of `auth_users`); key-manager must be upgraded too (it now stores a given value under `/internal/secrets`).

## Single sign-on (SAML)

A provider can also speak SAML 2.0 (Keycloak, ADFS, Shibboleth ...). Group mappings, users made on first login, roles, `mfa_trusted`, disabling and deleting work exactly as for OpenID Connect above; this section only lists what differs. SAML is a browser login: `cloudx auth login --sso` needs an OpenID Connect provider.

auth-api is the service provider (SP). It does not sign its requests and does not take encrypted assertions (there is no SP key to keep). The provider's answer must be signed, on the Response or on the Assertion, with the certificate of the provider's metadata. Signatures are checked with the `xmlsec1` tool: the `cloudx-auth-api` package recommends it, so apt installs it by default. Without it the SAML routes answer `503` (OpenID Connect is not affected); `auth_saml_xmlsec_binary` in `cloudx.conf` points to another path.

**At the provider** (Keycloak as the example): a client with protocol SAML whose client ID is CloudX's entity ID (for example `https://cloud.example.org/saml`), with:
- the ACS URL `https://<dashboard>/api/auth/session/sso/saml/acs` as a valid redirect URI and as "Assertion Consumer Service POST Binding URL";
- "Client signature required" off (CloudX does not sign requests); "Sign documents" or "Sign assertions" on (the default); "Encrypt assertions" off;
- "Name ID format" persistent or username (a transient NameID is refused: the user would be a new one at every login);
- mappers that send the username, the email and the groups as attributes named like the provider's `--username-claim`, `email` and `--groups-claim` (for example a "User Property" mapper `username` -> `preferred_username` and a "Group list" mapper `groups`, full path off).

The SP metadata is at `GET /auth/sso/{idp}/saml/metadata` (no token needed), for providers that import it.

**In CloudX:**

```bash
cloudx auth idp create ks --protocol saml --domain acme \
    --issuer https://sso.example.org/realms/acme \
    --metadata-url https://sso.example.org/realms/acme/protocol/saml/descriptor \
    --client-id https://cloud.example.org/saml \
    --redirect-uri https://cloud.example.org/api/auth/session/sso/saml/acs --display-name "Acme SSO (SAML)"
cloudx auth idp mapping add ks --group developers --project web --role member
cloudx auth idp set ks --metadata-url https://sso.example.org/realms/acme/protocol/saml/descriptor
```

`--issuer` is the provider's entity ID, `--client-id` CloudX's entity ID at the provider, `--redirect-uri` the ACS URL(s). There is no client secret, scopes or discovery URL.

**Signing in.** The login page shows the same "Sign in with ..." button:
- the dashboard asks auth-api for the AuthnRequest (`POST /auth/sso/{idp}/authorize {redirect_uri, acs_url, project}`, HTTP-Redirect binding, the login's id as RelayState) and keeps that id in the HttpOnly state cookie;
- the provider POSTs its answer to the dashboard's ACS. That POST comes from another site, so it carries no cookie; the dashboard hands the answer to `POST /auth/sso/saml/acs {saml_response, relay_state, acs_url}`, auth-api checks it and keeps the identity on the pending login with a one-time code;
- the dashboard sends the browser (303) to its callback with that code. That GET does carry the state cookie, which must match, as for OpenID Connect; then `POST /auth/sso/callback` turns the identity into a token.

**What is checked:** the metadata must describe the registered entity ID with a redirect sign-on service; the answer must be signed with a certificate of that metadata, come from that issuer, answer this login's AuthnRequest (`InResponseTo`; unsolicited answers are refused), be addressed to CloudX's entity ID (audience), arrive at the ACS the login started with, be within its validity time (60 s skew) and carry a persistent or username NameID. The NameID is the user's subject; the attributes are the claims (one value as a string, several as a list). The answer and the code work once; a refused answer ends the login. The metadata is fetched by auth-api and kept 5 minutes.

**Upgrade.** Migration `auth_0015` (a `claims` column on pending logins); `apt install xmlsec1` on the controllers if Recommends are not installed.

## Trusts to a service

A job that lasts longer than its process, such as a stack, goes on in another process. That one has no token of the user, so the service holds a trust while the job runs. You see it in the list of your trusts, with `service` instead of `trustee_user_id`, and can revoke it; the job then ends at the next takeover.

| Route (services only, with `X-Internal-Token`) | |
|---|---|
| `POST /internal/trusts` `{"service": "orchestration"}`, with the user's token as well | a trust with the project and the roles of that token, for 24 hours |
| `POST /internal/trusts/{id}/token` | a token of the user, with the roles of the trust that the user still holds; 401 when the user, the project or the role is gone |
| `DELETE /internal/trusts/{id}` | the job is done; tokens of the trust die with it |

An admin token does not open these routes. A token that came from a trust gives no further trust.
