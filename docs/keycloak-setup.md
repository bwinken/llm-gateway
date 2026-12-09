# Keycloak setup, step by step

[繁體中文](keycloak-setup.zh-TW.md)

From the first button in Keycloak's admin console to the day of the switch. Afterwards:

- the web pages (dashboard, admin) sign in through Keycloak instead of AuthCenter;
- the gateway asks Keycloak every hour who left and who changed department.

API users notice nothing: they use API keys, and accounts, keys, limits and usage stay as they are.

> Menu names are those of the admin console of Keycloak 19 and later; wording differs a little between versions. These steps were not run against your Keycloak, so run the preflight (step 7) after each part and let it say whether it is right.

## The whole of it

Two **clients** in Keycloak, for two purposes. Don't share one:

| Client | For | Who holds its secret | Permissions |
|---|---|---|---|
| `llm_gateway` | people signing in | oauth2-proxy (`deploy/.env`) | two client roles: `read`, `admin` |
| `llm-gateway-offboarding` | asking who is disabled and who moved, and the preflight | the gateway (`.env`) | read-only: `view-users` |

**Suggested order**: set Keycloak up in one go (steps 1 to 6), get the preflight clean, then go live in two moves.

1. The leaver check first (step 8). It does not touch sign-in, nobody notices it, and it proves the connection and the usernames with real data.
2. Then sign-in (step 9). Everyone signs in once more, and it can be undone at any time (step 10).

With no `FAIL` in the preflight both can be done on one day; doing them apart only leaves one thing less to go wrong at the switch.

## 1. Before you start

| Confirm | Why |
|---|---|
| The realm URL: `https://<keycloak>/realms/<realm>` | Every setting is this value, letter for letter what a token carries in `iss` |
| A person's **username** at Keycloak equals their gateway account name | Accounts are found by username. A name that differs signs in to a new, empty account |
| A person who leaves is **disabled** at Keycloak (Enabled off), not deleted | The leaver check acts on "disabled" only |
| Who signed Keycloak's certificate (a public CA, or the company's own) | With an internal CA the gateway and oauth2-proxy each need the CA's certificate |

Keycloak lower-cases usernames. Look for accounts with capitals first:

```sql
SELECT username FROM users WHERE username <> lower(username) AND NOT is_service_account;
```

They must be renamed before the switch (the preflight lists them too).

## 2. The sign-in client

*Clients* → *Create client*

| Page | Field | Value |
|---|---|---|
| General settings | Client type | `OpenID Connect` |
| | Client ID | `llm_gateway` |
| Capability config | Client authentication | **On** |
| | Authorization | Off |
| | Standard flow | **ticked** |
| | Direct access grants | **unticked** |
| | every other flow | unticked |
| Login settings | Valid redirect URIs | `https://<the gateway's domain>/oauth2/callback` |
| | Web origins | empty |

After saving, copy the **Client secret** from the *Credentials* tab: it is `OAUTH2_CLIENT_SECRET` in `deploy/.env` on the day of the switch.

- Write the one callback URL, never `*`: a wildcard lets another site receive the sign-in.
- Direct access grants off: it lets a program trade a person's password for a token, which nothing here uses.

## 3. Two client roles

*Clients* → `llm_gateway` → *Roles* → *Create role*, twice:

| Role name | Means | Description (worth filling in) |
|---|---|---|
| `read` | may sign in to the dashboard and trade a sign-in for their own API key from a terminal tool | `LLM Gateway: sign in to the dashboard` |
| `admin` | may open the admin pages | `LLM Gateway: administer accounts, limits and models` |

**Exactly these names**: the gateway reads the roles called `read` and `admin` of this client.

### Should the role names be more formal?

No, and renaming them is not advised:

- They are **client roles**: their full name in Keycloak is already `llm_gateway` / `read`, so they cannot be confused with another system's. Realm roles are the ones that need a naming scheme.
- The gateway deliberately reads **no realm role**: a realm-wide `admin` is another system's permission and must not open the gateway's admin pages.

What deserves formality is **how they are given**, not what they are called:

| Advice | How |
|---|---|
| Assign through groups, not person by person | Groups `llm-gateway-users` and `llm-gateway-admins`, with the role on the group |
| Keep the admin group small and named | Two or three people. An admin can see anyone's API key and change anyone's limit |
| Fill in the description of every role and group | An access review can then tell what a permission is |
| Changes go through a request | Who joined the admin group is in Keycloak's admin events (Realm settings → Events must be on) |

If your Keycloak enforces a naming rule for roles (a prefix, say), the gateway can be given a setting that maps your names; you need not bend to it.

### Putting a role on a group

*Groups* → *Create group* → `llm-gateway-admins` → open it → *Role mapping* → *Assign role* → change the filter to *Filter by clients* → search `llm_gateway` → tick `admin` → *Assign*. Then add the administrators under *Members*.

`read` can be given two ways; pick one:

| To whom | How |
|---|---|
| **Those who ask** | A group `llm-gateway-users` with `read`; add people to it |
| **Everyone** | *Realm settings* → *User registration* → *Default roles* → *Assign role* → *Filter by clients* → `read` of `llm_gateway`. Everyone in the realm then has it |

With everyone, anybody's first sign-in creates their gateway account (with the default daily limit). Check that this is what AuthCenter does today.

An admin needs no `read` as well: `admin` includes it.

## 4. The department in the token (optional, advised)

The gateway uses the org code for IP allowlist rules by department and for whether an owner still sees a service account that belongs to a department. It is read from the token at sign-in.

*Clients* → `llm_gateway` → *Client scopes* → `llm_gateway-dedicated` → *Add mapper* → *By configuration* → *User Attribute*

| Field | Value |
|---|---|
| Name | `org code` |
| User Attribute | the user attribute that holds the org code |
| Token Claim Name | `org_code` |
| Claim JSON Type | `String` |
| Add to access token | **On** |
| Add to ID token / userinfo | Off |

Not sure what the attribute is called? Skip this, and after step 7 run `uv run python scripts/offboarding_check.py --everyone`: it lists the attribute names users have.

Its value must be the same kind of code the gateway shows today (the Users table), or everyone's department changes at their next sign-in.

## 5. Two realm switches

*Realm settings* → *Login*:

| Setting | Value | Why |
|---|---|---|
| User registration | **Off** | Whoever can register can choose a username |
| Edit username | **Off** | Whoever can change their username can take another person's account name, and with it that person's API key |

*Realm settings* → *Tokens*: note the **Access Token Lifespan** (5 minutes by default). oauth2-proxy must refresh sooner than that.

With users synchronised from AD / LDAP both are usually off already.

## 6. The checking client

*Clients* → *Create client*

| Page | Field | Value |
|---|---|---|
| General settings | Client ID | `llm-gateway-offboarding` |
| Capability config | Client authentication | **On** |
| | Service accounts roles | **ticked** |
| | Standard flow, Direct access grants | **unticked** |

After saving:

1. *Credentials* → copy the client secret.
2. *Service accounts roles* → *Assign role* → client roles (*Filter by clients* in the dialog; in newer consoles *Assign role* is a menu with *Client roles*) → search for the **role's name**, `view-users` (the search does not find a client's name; the row shows it belongs to `realm-management`, or to `master-realm` when you work in the `master` realm), and tick:

| Role | For | When it can go |
|---|---|---|
| `view-users` | reading the users (who is disabled, departments) | never: the check needs it |
| `view-clients` | the preflight's look at the sign-in client | after the switch |
| `view-realm` | the preflight's look at the token lifespan and the realm switches | after the switch |

All three only read. Without the last two the preflight marks those checks `skip`, never as passed.

## 7. Settings, and the preflight

In the gateway's `.env` (**leave `SSO_PROVIDER` alone**: sign-in stays with AuthCenter):

```bash
# Sign-in (takes effect on the day of the switch)
KEYCLOAK_ISSUER_URL=https://<keycloak>/realms/<realm>
KEYCLOAK_CLIENT_ID=llm_gateway

# The leaver and department check
OFFBOARDING_KEYCLOAK_URL=https://<keycloak>/realms/<realm>
OFFBOARDING_KEYCLOAK_CLIENT_ID=llm-gateway-offboarding
OFFBOARDING_KEYCLOAK_CLIENT_SECRET=<the secret from step 6>
```

Then (it only reads; no restart is needed):

```bash
uv run python scripts/keycloak_preflight.py
```

| Part | What it checks |
|---|---|
| Settings | the values are there and shaped right |
| Keycloak's certificate | whether this host trusts it, and if not, which CA signed it |
| The realm | the realm's issuer is letter for letter the setting; the signing keys can be read |
| oauth2-proxy | what `deploy/.env` must say at the switch |
| Accounts | accounts with capitals, accounts Keycloak does not know, people already disabled there |
| The sign-in client | its settings, the redirect URI, the two roles, who has `admin`, the org-code mapper |
| A real token | see below |

A line is `ok`; `FAIL` (must be fixed); `WARN` (have a look); `todo` (to do on the day of the switch); or `skip` (could not be checked, with the reason: **not a pass**).

### Do the signing keys (JWKS) need setting up?

No. Every realm publishes its public signing keys at `<realm URL>/protocol/openid-connect/certs`; the gateway reads them itself and follows a key rotation by itself. There is no key file to copy (AuthCenter's `keys/public.pem` is no longer read after the switch).

The one case with something to set: the gateway reaches Keycloak at another address than the one in the tokens' `iss` (public `login.company.com`, internal address for the gateway). Then `KEYCLOAK_ISSUER_URL` is the one in the token and `KEYCLOAK_JWKS_URL` the one the gateway can reach. The preflight's *The realm* part says whether you need it.

### A certificate from an internal CA

The preflight then prints something like:

```
[ FAIL ] TLS to keycloak.company.com:443: not trusted (unable to get local issuer certificate): ...
         → This host does not trust that CA. Save the certificate of CN=Company Root CA as a PEM file ...
```

1. Ask whoever runs the CA for that CA's certificate, as PEM. From a `.cer` / `.der`: `openssl x509 -inform der -in ca.cer -out ca.pem`.
2. Put it on the gateway host, e.g. `/etc/ssl/company-ca.pem`, and set `KEYCLOAK_CA_FILE=/etc/ssl/company-ca.pem` in `.env`. The leaver check uses the same file.
3. Run the preflight again. It inspects the file (PEM, a CA, not expired, no private key in it) and whether Keycloak verifies with it.

If the CA's certificate cannot be had, the ones the server presents can be saved:

```bash
uv run python scripts/keycloak_preflight.py --save-ca keycloak-ca.pem
```

They are **not verified**. The command prints each one's SHA-256, which must be confirmed with whoever runs the CA before the file is used.

Two results worth knowing:

- **"the CA is trusted, but a certificate in the chain is refused"**: the CA is right, the certificate itself does not follow RFC 5280 (usually a missing key identifier). Python 3.13 and later refuse it by default, and so does the gateway. The certificate must be reissued; another CA file changes nothing.
- **"None of them is a CA"**: the file holds the server's own certificate, not the CA that signed it. It works until that certificate is renewed.

### One real person's token, as the last check

Whether it is all right is best answered by giving a real person's access token to the gateway's own check.

Without anyone signing in: *Clients* → `llm_gateway` → *Client scopes* → *Evaluate* → pick a user → *Generated access token*, and save the JSON shown to a file:

```bash
uv run python scripts/keycloak_preflight.py --token payload.json
```

It says which account that person would be, whether they are an admin, their department, and whether the account exists here. Try at least one ordinary user and one admin.

A really signed access token goes the same way, and then the signature and the expiry are checked too (a token lives minutes: run it at once). Give the token as a file or with `--token -` on stdin, never on the command line.

## 8. The leaver and department check

Once the preflight's *Accounts* part is fine, add to `.env` and restart the gateway:

```bash
OFFBOARDING_MODE=monitor
# OFFBOARDING_KEYCLOAK_ORG_ATTR=<the attribute>    # only to update people who changed department
```

The admin page's *Needs attention* then lists people whose sign-in is disabled and whose account still works; you disable them. Switch to `enforce` once the list has been right for a while. More in [deploy/README.md](../deploy/README.md#accounts-of-people-who-left).

This has nothing to do with sign-in and can be done days before the switch.

## 9. Switching sign-in

Before:

- [ ] no `FAIL` in the preflight, and every `skip` read
- [ ] `--token` tried for one ordinary user and one admin
- [ ] the accounts with capitals and the ones Keycloak does not know are dealt with
- [ ] at least one account you can sign in with has `admin`
- [ ] users told: sign in once more after the switch; API keys are not affected
- [ ] anyone signing in from a terminal tool (`POST /auth/api-key`): the tool must get its token from Keycloak from then on

**(1) oauth2-proxy: `deploy/.env`**

```bash
OIDC_ISSUER_URL=https://<keycloak>/realms/<realm>
OAUTH2_CLIENT_ID=llm_gateway
OAUTH2_CLIENT_SECRET=<the secret from step 2>
# Shorter than the Access Token Lifespan, or every page turns 401 once the first token expires
OAUTH2_COOKIE_REFRESH=4m
# Logout ends the Keycloak session too (write {id_token} as it is: oauth2-proxy fills it in)
OAUTH2_PROXY_BACKEND_LOGOUT_URL=https://<keycloak>/realms/<realm>/protocol/openid-connect/logout?id_token_hint={id_token}
```

Why the last line: *Logout* (`/oauth2/sign_out`) deletes oauth2-proxy's cookie, on the gateway's domain. Keycloak's own session is a cookie on Keycloak's domain, which the gateway cannot touch, so the next page goes to Keycloak, which signs the person straight back in without a password: Logout looks as if it did nothing. With the line, oauth2-proxy also calls Keycloak's logout endpoint from the server, with the session's ID token, and Keycloak ends that session (and with it every other application signed in through it in that browser). It trusts Keycloak's certificate the same way as the sign-in (the CA below). Nothing to set in Keycloak's console. The preflight gives the line for your realm (*oauth2-proxy* → *Logout*).

With an internal CA oauth2-proxy must be given it too. Its container sees only the public CAs, **not this host's trust store**, so a company CA this host trusts is still unknown to it. Without it oauth2-proxy does not start (`x509: certificate signed by unknown authority` in `docker logs llm-gateway-oauth2-proxy`) and every page answers 500. In `deploy/.env`, the absolute path of the CA's PEM on this host:

```bash
OAUTH2_PROXY_PROVIDER_CA_FILES=/etc/ssl/company-ca.pem
```

`deploy/docker-compose.yml` mounts that one file into the container under the same path and passes the variable on. The file must be readable by others (`chmod 644`): the container does not run as root. When this host already trusts the CA, its own bundle works as the file (`/etc/ssl/certs/ca-certificates.crt` on Debian / Ubuntu, `/etc/pki/tls/certs/ca-bundle.crt` on RHEL). To stop using it, remove the line; don't leave it empty.

The preflight tells you beforehand whether you need this (*oauth2-proxy* → *Keycloak's CA*), and tries the file you give.

**nginx: larger buffers for the two `/oauth2` locations.** Keycloak's session does not fit one cookie (oauth2-proxy logs *Multiple cookies are required for this session as it exceeds the 4kb cookie limit*), and nginx's default buffers are too small for it. In the site's file, add to **both** `location /oauth2/` and `location = /oauth2/auth` (the example file has them):

```nginx
        proxy_buffer_size       16k;
        proxy_buffers           8 16k;
        proxy_busy_buffers_size 32k;
```

In the same site's `server` block (the one with `listen 443`), let a request carry those cookies back (the default is 8k a header, and the browser sends them in one `Cookie` header; without it nginx answers `400 Request Header Or Cookie Too Large`):

```nginx
    large_client_header_buffers 4 32k;
```

Then `sudo nginx -t` and `sudo systemctl reload nginx`. Without the buffers the sign-in itself works at Keycloak, but coming back the browser gets a 502 from `/oauth2/callback` (error log: `upstream sent too big header`), no cookie is set, and the next request is asked to sign in again. With only the first location done, sign-in works and every page after it is a 500.

**(2) The gateway: `.env`**

```bash
SSO_PROVIDER=keycloak
```

**(3) Apply both** (the pages answer 401 for the seconds in between)

```bash
docker compose -f deploy/docker-compose.yml up -d    # container hosts: bash deploy/migration/compose.sh up -d
systemctl --user restart llm-gateway
```

**(4) Check**

- [ ] the dashboard opens under your own account, with the same API key
- [ ] `/admin` opens for an account with `admin` and answers 403 for one without
- [ ] wait longer than the Access Token Lifespan and reload: still signed in
- [ ] *Logout*, then open the dashboard again: Keycloak asks for the password
- [ ] an API request works as before
- [ ] `scripts/keycloak_preflight.py` once more: `SSO_PROVIDER` says `keycloak` and the oauth2-proxy part is all `ok`

Errors and what they mean are at the end of [deploy/README.md](../deploy/README.md#switching-sso-to-keycloak).

Afterwards `view-clients` and `view-realm` can be taken off the checking client (step 6).

## 10. Going back to AuthCenter

1. Remove `SSO_PROVIDER=keycloak` from `.env` (the `KEYCLOAK_*` values may stay).
2. Put AuthCenter's values back in `deploy/.env` (`OIDC_ISSUER_URL`, `OAUTH2_CLIENT_ID`, `OAUTH2_CLIENT_SECRET`) and remove `OAUTH2_COOKIE_REFRESH` and `OAUTH2_PROXY_BACKEND_LOGOUT_URL`.
3. Apply with the same two commands.

Neither the switch nor going back changes an account, a key or usage. The leaver check is not affected and can stay on.

## 11. API tokens (optional)

Not part of the switch, and nothing above depends on it. It lets a program send a **short-lived Keycloak access token where the API key goes**: on the model API (`/v1/*`, `/azure/v1/*`, `/aws/v1/*`) and on the account endpoints (`/v1/me` ...). API keys keep working beside it. It needs sign-in on Keycloak already (step 9).

The request is the person's own account's, exactly as with their key: the same daily limit, cloud access, IP allowlist and bill. What changes is the credential: it expires by itself in minutes, and the program renews it at Keycloak.

**If the MCP gateway's clients exist already** (`gateway-mcp`, `mcp-cli` and the `mcp` client scope of [design/mcp-gateway.md](design/mcp-gateway.md)), nothing new is needed in Keycloak. Use them for the API too:

```bash
API_TOKEN_ENABLED=true
API_TOKEN_KEYCLOAK_CLIENT_ID=gateway-mcp   # the same client as MCP_KEYCLOAK_CLIENT_ID
API_TOKEN_ALLOWED_CLIENTS=mcp-cli          # optional
```

One token a program obtained with `mcp-cli` then opens the model API, the account endpoints and `POST /mcp`. Restart, and go to step 6 below. The price of the shortcut: a token meant for one is good for the other, so a program trusted with MCP can also spend the person's budget, and the other way round. Both are the same person's own programs and the token lasts minutes; if you want them apart all the same, make the clients below.

**Otherwise**, two more clients and one client scope, in the same realm. The sign-in client (`llm_gateway`) is not touched:

| What | Kind | For |
|---|---|---|
| `gateway-api` | a client that signs nobody in | stands for the API: the **audience** a token must name |
| `gateway-cli` | a public client | what a tool signs a person in with |
| `llm-api` | a client scope on `gateway-cli` | puts `gateway-api` into the token's `aud`, and the person's `read` / `admin` role into it |

They are separate from `llm_gateway` on purpose. A browser's session is a token of `llm_gateway`; were that an API token, a page in the browser could call a model with the cookie alone. And a token that passes as a web sign-in can be traded for the permanent API key at `POST /auth/api-key`. So the gateway refuses (403) an API token whose `aud` also names `llm_gateway`, or that `llm_gateway` itself obtained.

1. **`gateway-api`**: *Clients* → *Create client*. Client authentication **On**, every flow **unticked**. Nothing signs in with it and the gateway does not need its secret.
2. **The client scope `llm-api`**: *Client scopes* → *Create client scope*, type *Default*.
   - *Mappers* → *Configure a new mapper* → *Audience*: Included Client Audience = `gateway-api`, Add to access token **On**.
   - *Mappers* → *User Client Role*: Token Claim Name = `resource_access.${client_id}.roles`, Multivalued **On**, Add to access token **On**.
   - *Scope* tab → *Assign role*: `llm_gateway`'s `read` and `admin`. Who may use the dashboard may use a token; nobody else.
   - If the sign-in client has the department mapper of step 4, add the same mapper here, so a first request by token creates the account with its department.
3. **`gateway-cli`**: *Clients* → *Create client*. Client authentication **Off** (it runs on people's machines and can keep no secret). Standard flow ticked, with *Proof Key for Code Exchange Code Challenge Method* `S256` (Advanced tab), and Valid redirect URIs `http://localhost/callback` and `http://127.0.0.1/callback`; or *OAuth 2.0 Device Authorization Grant* for a tool on a machine without a browser. *Client scopes*: add `llm-api` (Default) and **remove `roles`**; keep `profile` (it carries `preferred_username`, the account's name). *Dedicated scope* → Full scope allowed **Off**.
   - Removing `roles` is what keeps `llm_gateway` out of `aud`: that scope's *audience resolve* mapper adds every client the person has a role in.
4. **Look at a token**: `gateway-cli` → *Client scopes* → *Evaluate*, pick a test user, *Generated access token*. `aud` must be `gateway-api` and must **not** contain `llm_gateway`; `resource_access` has `llm_gateway: ["read"]`; `preferred_username` is the person's gateway username.
5. **Switch it on**, in `.env`, and restart the gateway:

   ```bash
   API_TOKEN_ENABLED=true
   # API_TOKEN_KEYCLOAK_CLIENT_ID=gateway-api   # the default
   API_TOKEN_ALLOWED_CLIENTS=gateway-cli        # optional: only tokens these programs obtained
   ```

   The log says `API tokens: accepted | audience=gateway-api ...` at startup, or why none is accepted. nginx needs no change: the token arrives where the key does.
6. **Try it** with a real token of a test user:

   ```bash
   curl https://<the gateway>/v1/me -H "Authorization: Bearer $ACCESS_TOKEN"
   ```

   `200` with the person's budget. `401`: expired, or `aud` does not name `gateway-api`. `403`: the message says which: no `read` role, a program not in `API_TOKEN_ALLOWED_CLIENTS`, a token that would also pass as a web sign-in (step 3's `roles` scope is still on), a disabled account, or an address the IP allowlist refuses.

Things to know:

- How long a token lasts is the realm's *Access Token Lifespan* (5 minutes by default; `gateway-cli` → *Advanced* can set its own). The gateway verifies a token against the realm's signing keys without asking Keycloak, so one already issued works until it expires after a person is disabled at Keycloak. An account disabled at the gateway is refused at once.
- A request already streaming is not cut when its token expires: the token is checked when the request starts.
- It is for people. A client-credentials token names no person and opens nothing; programs keep their service account's API key.
- To switch it off, remove `API_TOKEN_ENABLED` and restart. Keys are unaffected either way.
