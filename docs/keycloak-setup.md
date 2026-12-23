# Keycloak setup, step by step

[繁體中文](keycloak-setup.zh-TW.md)

From the first button in Keycloak's admin console to the day sign-in goes live there ("the switch" below: the day oauth2-proxy and the gateway are pointed at the realm). Keycloak is the gateway's only SSO provider. Afterwards:

- the web pages (dashboard, admin) sign in through Keycloak;
- the gateway asks Keycloak every hour who left and who changed department.

API users notice nothing: they use API keys, and accounts, keys, limits and usage stay as they are.

> Menu names are those of the admin console of Keycloak 19 and later; wording differs a little between versions. These steps were not run against your Keycloak, so run the preflight (step 7) after each part and let it say whether it is right.

## The whole of it

Two **clients** in Keycloak, for two purposes. Don't share one:

| Client | For | Who holds its secret | Permissions |
|---|---|---|---|
| `llm_gateway` | people signing in | oauth2-proxy (`deploy/.env`) | its client roles: `read`, `admin` (or the names you list, step 3) |
| `llm-gateway-directory` | reading the realm's users: who is disabled, who moved, and the preflight | the gateway (`.env`) | read-only: `view-users`, `view-clients`, `view-realm` |

**Suggested order**: set Keycloak up in one go (steps 1 to 6), get the preflight clean, then go live in two moves.

1. The leaver check first (step 8). It does not touch sign-in, nobody notices it, and it proves the connection and the usernames with real data.
2. Then sign-in (step 9). On a site that signed in elsewhere before (step 10), everyone signs in once more.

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

These are the names the gateway reads unless told otherwise. Other names, more than one name for a permission, or a role of its own for a subsidiary's people: see *Other role names* below.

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

If your Keycloak enforces a naming rule for roles (a prefix, say), name yours in the gateway's settings instead of bending to it: next section.

### Other role names, a subsidiary's people, and renaming a role

Which roles of `llm_gateway` let whom in is three lists in the gateway's `.env`, each a comma-separated list of role names as Keycloak spells them (capitals count):

| Setting | Default | A person holding one of them |
|---|---|---|
| `KEYCLOAK_ADMIN_ROLES` | `admin` | may open the admin pages |
| `KEYCLOAK_USER_ROLES` | `read` | may use the gateway: a person of the **parent company** |
| `KEYCLOAK_SUBSIDIARY_ROLES` | (none) | may use the gateway: a person of a **subsidiary** |

Both kinds of user get the same access today. Which of the two a person is, is written on their gateway account when they sign in, and admins see it (a *Subsidiary* badge in the Users table, and the filters *Parent company* / *Subsidiary* / *not known yet*). So a subsidiary's people can be given their own role now, before anything treats them differently.

```bash
KEYCLOAK_ADMIN_ROLES=admin
KEYCLOAK_USER_ROLES=read,user-parent
KEYCLOAK_SUBSIDIARY_ROLES=user-subsidiary
```

Rules worth knowing:

- **Any role of a list counts.** A list left empty is its default, never "nobody".
- A person with a role of each list of users counts as a **subsidiary's**. That is what makes the rename below work: the subsidiary's people still hold the old `read` while they are given `user-subsidiary`.
- A role named in the admin list **and** in a list of users is **not** an admin's (a typo must not make every user an admin). The gateway says so in its log at startup, and the preflight marks it `FAIL`.
- An admin needs no user role as well. A person with an admin role only is shown as *not known yet*.
- The settings are read at startup: **restart** after changing one.

**Renaming a role without locking anyone out** (here `read` → `user-parent`, with a new `user-subsidiary`):

1. In Keycloak, create the new client roles under *Clients* → `llm_gateway` → *Roles*. Leave the old ones.
2. In `.env`, list the old and the new names (as in the example above) and restart. From now on either name works. Run the preflight: `client roles` says which listed roles exist, and `who has <role>` who holds each.
3. In Keycloak, put the new roles on the groups (or the default roles): the subsidiary's groups get `user-subsidiary`, everyone else `user-parent`. Nobody loses access meanwhile, because the old role still counts.
4. When the preflight shows nobody is let in by the old role alone, take the old role off the groups, then out of `.env` (restart), then delete it in Keycloak. In that order: a name removed from `.env` while people still hold only that role locks them out (403).

A token already issued carries the roles the person had when it was issued; it is replaced within the realm's *Access Token Lifespan* (5 minutes by default).

Renaming a role **in place** in Keycloak (editing the role's name) also works, and then every holder changes at once: list both names in `.env` and restart **before** you rename, so the gateway accepts the new name the moment tokens start carrying it.

### Putting a role on a group

*Groups* → *Create group* → `llm-gateway-admins` → open it → *Role mapping* → *Assign role* → change the filter to *Filter by clients* → search `llm_gateway` → tick `admin` → *Assign*. Then add the administrators under *Members*.

`read` can be given two ways; pick one:

| To whom | How |
|---|---|
| **Those who ask** | A group `llm-gateway-users` with `read`; add people to it |
| **Everyone** | *Realm settings* → *User registration* → *Default roles* → *Assign role* → *Filter by clients* → `read` of `llm_gateway`. Everyone in the realm then has it |

With everyone, anybody's first sign-in creates their gateway account (with the default daily limit). Make sure that is what you want.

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
| General settings | Client ID | `llm-gateway-directory` |
| | Description | `LLM Gateway, read-only: who left, who changed department, and the preflight` |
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

**A client made under the earlier name `llm-gateway-offboarding`** can simply be renamed: *Clients* → open it → *Settings* → change *Client ID* to `llm-gateway-directory` and update its *Description* → *Save*. Its secret and its roles stay as they are. Then set `OFFBOARDING_KEYCLOAK_CLIENT_ID=llm-gateway-directory` in the gateway's `.env` and restart; between the two steps the hourly check fails once at most (it says so on the admin page) and changes nothing. The settings keep their `OFFBOARDING_KEYCLOAK_*` names.

3. **Keycloak 26.8 and later:** *Client scopes* (the client's tab) → *Add client scope* → tick `kc-admin-api` → *Add* → **Default**. From that version the Admin API takes only a token issued for it, and an upgrade gives this scope to Keycloak's own clients (`admin-cli`, `security-admin-console`), not to one you made. Without it the client signs in and the user list is then refused with **HTTP 401**, whatever roles it holds (a missing role is a 403). Seen on 26.8.2; an older Keycloak has no such scope and needs nothing here.

## 7. Settings, and the preflight

In the gateway's `.env`:

```bash
# Sign-in (the gateway does not start without the realm URL)
KEYCLOAK_ISSUER_URL=https://<keycloak>/realms/<realm>
KEYCLOAK_CLIENT_ID=llm_gateway

# The leaver and department check
OFFBOARDING_KEYCLOAK_URL=https://<keycloak>/realms/<realm>
OFFBOARDING_KEYCLOAK_CLIENT_ID=llm-gateway-directory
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

No. Every realm publishes its public signing keys at `<realm URL>/protocol/openid-connect/certs`; the gateway reads them itself and follows a key rotation by itself. There is no key file to copy.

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

Nothing to add: `KEYCLOAK_ISSUER_URL` and `KEYCLOAK_CLIENT_ID` of step 7 are the gateway's half, and they name the same realm and the same client as (1). A site that signed in through AuthCenter before has lines to delete here: step 10.

**(3) Apply both** (the pages answer 401 for the seconds in between)

```bash
docker compose -f deploy/docker-compose.yml up -d    # container hosts: bash deploy/migration/compose.sh up -d
bash deploy/rolling-restart.sh
```

**(4) Check**

- [ ] the dashboard opens under your own account, with the same API key
- [ ] `/admin` opens for an account with `admin` and answers 403 for one without
- [ ] wait longer than the Access Token Lifespan and reload: still signed in
- [ ] *Logout*, then open the dashboard again: Keycloak asks for the password
- [ ] an API request works as before
- [ ] `scripts/keycloak_preflight.py` once more: no `FAIL`, and the oauth2-proxy part is all `ok`
- [ ] Admin → *Status* → *Keycloak connections*: the *Sign-in* row says `OK` with the signing keys it read, and nothing about Keycloak is under *Needs attention*

That card is where to look afterwards too: it shows every connection the gateway has to Keycloak (sign-in, the checking client, the API tokens of step 11, the MCP gateway; the lookup of step 12 asks the AD detector's API and has its row beside that, on the *Outside services and files* card), whether each is on, why one cannot work, and what was last seen of it. It asks Keycloak nothing when it opens, so a connection nothing has used yet says so; the scripts stay the proof.

Errors and what they mean are at the end of [deploy/README.md](../deploy/README.md#sign-in-at-keycloak).

Afterwards `view-clients` and `view-realm` can be taken off the checking client (step 6).

## 10. Coming from a version that signed in through AuthCenter

AuthCenter's token check is no longer in the gateway, and no setting brings it back. On a site that still runs such a version, steps 1 to 8 can all be done there, before anything changes for anybody. Then, on the day of the switch:

1. Update the gateway's code to this version (`alembic upgrade head` as for any update).
2. In `.env`, delete `SSO_PROVIDER`, `AUTH_BASE_URL`, `AUTH_CENTER_APP_ID` and `AUTH_CENTER_PUBLIC_KEY_PATH`. A `SSO_PROVIDER` that still names another provider stops the gateway from starting and is a `FAIL` in the preflight (unset or `keycloak` is fine); the three `AUTH_*` are no longer read (a warning line at startup), and neither is `keys/public.pem`.
3. Step 9: `deploy/.env` for oauth2-proxy, then apply both.

The switch changes no account, key or usage: an account is found again by its username. The leaver check is not affected and stays on.

## 11. API tokens (optional)

Not part of the switch, and nothing above depends on it. It lets a program send a **short-lived Keycloak access token where the API key goes**, on the model API (`/v1/*`, `/azure/v1/*`, `/aws/v1/*`). API keys keep working beside it. It needs sign-in on Keycloak already (step 9).

**Nothing new is made in Keycloak.** The token is the gateway's own: an access token of `llm_gateway`, the sign-in client of step 2, of a person with the `read` role of step 3. The gateway checks it exactly as it checks a web sign-in. There is no second client, no audience to configure and no client scope.

The request is the person's own account's, exactly as with their key: the same daily limit, cloud access, IP allowlist and bill. What changes is the credential: it expires by itself in minutes, and the program renews it at Keycloak.

1. **Switch it on**, in `.env`, and restart the gateway. It is the only setting:

   ```bash
   API_KEYCLOAK_TOKEN_ENABLED=true
   ```

   The log says `API tokens: accepted on the model API | client=llm_gateway` at startup, or why none is accepted. nginx needs no change: the token arrives where the key does.
2. **Try it** with a really signed access token of a test user (the JSON that *Evaluate* shows in step 7 is not one: it has no signature):

   ```bash
   curl https://<the gateway>/v1/models -H "Authorization: Bearer $ACCESS_TOKEN"
   ```

   `200` with the person's models. `401`: expired, not an access token, or not issued for `llm_gateway`. `403`: the message says which: no `read` role, a disabled account, an address the IP allowlist refuses, or a write that another site's page sent.

**How a program gets the token.** The gateway takes what its sign-in takes: an access token (not the ID token) issued to `llm_gateway` (its `azp`) or naming `llm_gateway` in `aud`, with `resource_access.llm_gateway.roles` holding `read`. A program that trades a token at `POST /auth/api-key` today already has one, and can send it to the model API as it is. Who can get one depends on the client as step 2 left it:

| Who | How |
|---|---|
| A page served from the gateway's own origin | nothing to do: the person is signed in, and the proxy turns the session cookie into the token (`location /dashboard/v1/` in the nginx example) |
| A server-side program that can keep the client secret | signs the person in with `llm_gateway` itself: add its callback to *Valid redirect URIs*, or tick *OAuth 2.0 Device Authorization Grant* on the client |
| A tool installed on people's machines | cannot keep a secret, and `llm_gateway` has client authentication on. It needs whatever it uses for `POST /auth/api-key`; a token of another client is taken only when it names `llm_gateway` in `aud` and carries its roles. The gateway's public client for such tools (`llm_gateway_tools`: no secret, PKCE; how to make it is in [mcp-gateway/keycloak.md](mcp-gateway/keycloak.md#逐步設定與驗證), steps 2, 3 and 5: the client scope `llm-gateway-access` and this client; for API tokens alone, token exchange stays off and the scope needs no other application's roles) is set up exactly so, and is the one an MCP client such as Claude Code signs a person in with: the MCP gateway has no client of its own, and its token is this one |

Things to know:

- A browser's session is such a token. With this on and the `location /dashboard/v1/` block enabled, a page of the gateway's own origin can call a model for the signed-in person, on their budget. A write that another site's page sent is refused (403); a request by API key is never asked.
- On the model API the token is judged as the key is: the IP allowlist applies, and a disabled account is refused whatever roles the token carries. On the account endpoints (`/v1/me` ...) the same token was a sign-in before and still is, with the dashboard's rules; nothing changes there.
- How long a token lasts is the realm's *Access Token Lifespan* (5 minutes by default; the client's *Advanced* tab can set its own). The gateway verifies a token against the realm's signing keys without asking Keycloak, so one already issued works until it expires after a person is disabled at Keycloak. An account disabled at the gateway is refused at once.
- A request already streaming is not cut when its token expires: the token is checked when the request starts.
- It is for people. A client-credentials token names no person and opens nothing; programs keep their service account's API key.
- To switch it off, remove `API_KEYCLOAK_TOKEN_ENABLED` and restart. Keys are unaffected either way.

## 12. Users an application names (optional)

For a service account that sends requests for its users (`X-On-Behalf-Of`, see [architecture.md](architecture.md#acting-for-a-user-x-on-behalf-of)). Such an application names the person each request is for, and the gateway refuses a name it has no account for. An account is made by a person's first sign-in, so people who never opened the dashboard get a 403 through the application.

With this on, the gateway asks the directory's change detector (the AD detector module's API, see [architecture.md](architecture.md#ad-detector-appservicesad_detectorpy)) about a name it has no account for, and makes the account when the detector lists **exactly one** person of that name who is

- **enabled**,
- inside what the detector shows the gateway's client (`in_scope`),
- holding a role of `llm_gateway` that lets a person in: one of the three lists of step 3, among the roles the detector lists for the person.

That is what a first sign-in would have required, and the test the AD detector's resync and role check make an account by. Anyone else is refused as before. The account is made under the **lower-case** name, which is what Keycloak signs the person in as: a name sent with capitals is refused.

**It depends on the AD detector module** (it read Keycloak with the checking client of step 6 before; the owner's decision, 2026-12-21). It works only while the module is served (`AD_DETECTOR_ENABLED` with its secret) and the detector's API is set (`AD_DETECTOR_API_URL` and the module's own client, `AD_DETECTOR_KEYCLOAK_URL` / `_CLIENT_ID` / `_CLIENT_SECRET`). Check that first: `uv run python scripts/ad_detector_preflight.py` has a settings line `ON_BEHALF_LOOKUP_ENABLED`, and its token and API checks are the lookup's two calls.

**In Keycloak:** nothing for this step. The module's client does the asking, and the checking client of step 6 is not used: it needs no `view-clients` for this, and none of the `OFFBOARDING_KEYCLOAK_*` settings are read.

**Try one name first.** It reads only, and works while the switch is still off:

```bash
uv run python scripts/ad_detector_preflight.py --lookup <username>
```

It prints what the detector's API said and whether an account would be made. Try a person who never opened the dashboard, a person without the role, and a name spelt with a capital.

**Switch it on**, in `.env`, and restart the gateway:

```bash
ON_BEHALF_LOOKUP_ENABLED=true
```

The log says `On-behalf lookup: a named user without an account is looked up at the AD detector's API` at startup, or why nobody is looked up (the AD detector module not served, or a setting of its API missing: an error line, never a failed start). Admin → *Status* → *Outside services and files* has its row, *On-behalf lookup*, right after the AD detector's API. `OFFBOARDING_MODE` has nothing to do with it.

Things to know:

- **What the application gets.** `200` once the account is made. `403` for a name the directory does not list, a name spelt with capitals, a person who is disabled, outside what the detector shows the client, or without a role: one message for all of them ("the company's directory does not list that name"), so an application's key cannot be used to find out who is disabled; which it was is in the gateway's log. `503` with `Retry-After` when the detector cannot be asked (not reached, refusing the client, an answer without the person's roles or `enabled` field, two people of one name): nobody is given an account on a failed read.
- **The account** is what a first sign-in makes: the default daily limit, no cloud access, the person's name, and the department the detector reports (never an org code of `AD_DETECTOR_LEAVER_ORG_CODES`: the leavers' unit is nobody's department). Each one is in the audit log under the service account that caused it. The person later signs in to that same account.
- **The detector is asked once per person**, at their first request through an application (two calls: the module's client signs in at Keycloak, then the API). People who already have an account are never looked up, and are served as ever while the detector is down. A "no" is remembered for 5 minutes, so a person just given the role may wait that long.
- **What it does not prove.** The directory confirms the name is one of the company's people; it cannot confirm that person is the one using the application. With this on, whoever holds a service account's key can spend the daily limit of **anyone** who may use the gateway, not only of the people who already signed in. Give the application's server an IP allowlist rule.
- **The role is checked when the account is made, not again.** A person whose role is removed later keeps their account until an admin disables it, or until the AD detector's role check, where that is on (`AD_DETECTOR_ROLE_CHECK_ENABLED`), sees the role gone and acts by its mode. A person whose sign-in is disabled is caught by the leaver check (step 8).
- To switch it off, remove `ON_BEHALF_LOOKUP_ENABLED` and restart. Accounts already made stay.
