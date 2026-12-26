# Kervax API

[Русская версия](api.ru.md) · [README](../README.md) · [Security model](security.en.md)

Everything the panel shows and does goes through its REST API under `/api/`. A person signs in
with a password and 2FA and gets a session for 12 hours. Scripts, CI jobs and AI agents use an
**API token** instead: a long-lived key bound to one panel account.

---

## API tokens

A token acts with the rights of the account it belongs to: the same role, sections and server or
site groups, and the same "can read logs" setting. On top of that it has its own permission:

| Permission | What it allows |
|---|---|
| `read` | Reading only. Any `POST`, `PUT`, `PATCH` or `DELETE` gets `403`, including log reading commands. |
| `write` | Whatever the account's role allows. A view-only account's token still only reads. |

### Creating a token

Only an administrator, signed in to the panel, creates and revokes tokens:
**Users → API tokens**. Pick the account, a name (for example `ai-bot`), the permission and the
lifetime in days: 1 to 365, 90 by default. There are no tokens without expiry. Issuing is confirmed
with the administrator's current password and, if they have 2FA on, a 2FA code. A token for
another administrator's account can only be issued by that administrator: for yourself or for a
non-admin account it is fine.

The token looks like `kvx_...` and is shown **once**, right after it is created. The panel keeps
only its hash: if the token is lost, revoke it and issue a new one. The list shows the start of
each token, who it belongs to, when and from which address it was last used (updated at most once
a minute), and its status.

### Using a token

Send it in the `Authorization` header:

```bash
export KERVAX=https://panel.example.com
export KERVAX_TOKEN=kvx_...   # keep it in a secret store, not in the script
curl -s -H "Authorization: Bearer $KERVAX_TOKEN" "$KERVAX/api/servers"
```

Who am I and which token is this - `GET /api/auth/me`: the account, role, sections and groups,
and in the `api_token` block the token name, permission and expiry.

```bash
curl -s -H "Authorization: Bearer $KERVAX_TOKEN" "$KERVAX/api/auth/me"
```

### What a token can never do

These routes answer `403 Недоступно по API-токену` for any token, even an administrator's with
`write`. Use the panel itself for them. The check uses the route the panel matched, so another
spelling of an id (`+12`, `%2012`, `1_2`) does not get around it.

- sign-in and the own account: all of `/api/auth/...` (password, 2FA, Telegram of the account,
  sign-out, sign-in history) except `GET /api/auth/me`;
- accounts, their roles and passwords, signing in as another account: `/api/users/...`;
- API tokens themselves: `/api/api-tokens/...` (a token cannot issue new tokens or extend itself);
- the backup vault `/api/vault/...` and backup restore credentials
  `POST /api/servers/{id}/backup/credentials`;
- backup setup for a server `POST /api/servers/{id}/backup/setup` (with a fake backup server it
  would give a copy of the node's data);
- backup access: repository mirrors (`backup/repo-mirror`, `repo-mirrors`, `mirror-role`,
  `mirror-sync`, `mirror-pull`), backup server deployment, storage and TLS (`backup-server/deploy`,
  `storage`, `enable-tls`, `to-https`) and moving a client to https (`backup/to-https`), all under
  `/api/servers/{id}/`;
- machine tokens: the ansible token `/api/settings/ansible` (the node list
  `/api/settings/ansible/nodes` is open), agent token rotation `POST /api/servers/{id}/rotate`;
- export and restore of the panel configuration: `/api/backup/export`, `/api/backup/file/...`,
  `/api/backup/restore` (the file holds bot tokens and monitor passwords);
- login protection `/api/login-guard/...` (allowlist and unblocking).

Other panel settings are open to an administrator's `write` token: alerts, autoban, silences,
maintenance windows, data retention, the configuration backup schedule and run, branding,
locations. But a token cannot change the addresses the panel sends its secrets to
(`403 Недоступно по API-токену`): the Telegram API address in alert settings (bot tokens go
there) and a location's proxy address (monitor requests with passwords go through it); it cannot
create a location either. A location's name, enabling and deletion are allowed.

### Secrets in responses

With a token the panel does not return object secrets, even to an administrator:

- for monitors the password (`auth_pass`), headers (`http_headers`) and login come as `***`, the
  push monitor address comes empty (except in the answer to creating a push monitor and to
  `POST .../push-token`), and in the address the login:password and values of secret parameters
  are masked (`token=***`). This applies to every response, including answers to changes;
- for locations the proxy login:password in the address;
- in alert settings the bot token and webhook come as `***`. Sending `***` back in
  `PUT /api/alerts` keeps the stored value, so you can read the settings, change what you need and
  send them back whole. A field you do not send keeps its value too, and
  `PUT /api/alerts/server-rules` and `PUT /api/alerts/site-rules` keep the kinds you do not send;
- the agent install command through a relay or through a location with a proxy password answers
  `403` (it contains the proxy password).

Prefer `PATCH` with only the fields you change. If a script reads an object and sends it back
whole, the value `***` means "keep as is": for a monitor's `auth_user`, `auth_pass` and
`http_headers`, its address as the mask returned it, the bot token and webhook in
`PUT /api/alerts`, and a masked location address. An empty value still clears the field.

`routes` and `escalation` in `PUT /api/alerts` replace the stored value. To keep what someone else
has changed since you read the settings, send the values you read as `routes_was` and
`escalation_was`: only your changes are then applied to what is stored now.

When a token changes a monitor's address, inside-the-server check, parent server or locations, or
turns off certificate checks (`ignore_tls`), the monitor's password and headers are cleared unless
the same request sets them: otherwise they could be led to an address of the token holder's choice.

### Lifetime and revocation

- A token stops working when it expires, when it is revoked (**Users → API tokens → Revoke**), or
  when its account is deleted. Revoked tokens stay in the list for the record.
- When an administrator resets an account's password, all its tokens and all tokens it issued are
  revoked. The same happens on the emergency reset of the admin password and 2FA
  (`KERVAX_ADMIN_PASSWORD_RESET`). Changing your own password does not revoke tokens. The account
  card shows how many active tokens it has.
- When an account is promoted to administrator, its tokens issued by someone else are revoked: a
  token for an administrator is issued only by that administrator.
- Changing the account's role, sections or groups applies to its tokens at once.
- Every change made with a token is written to the audit log under the account's name with the
  mark "via API token «name#id»". Issuing (who, for whom, permission, expiry), revoking and a wrong
  password when issuing are audit entries too.
- A refusal on a closed route or a write with a `read` token is an `api_token_denied` entry with
  the method, route and token, at most once per 10 minutes per token and route.

### For AI agents

Give an agent its own account rather than a personal one: a role and groups that cover only what
it needs, and a `read` token if it does not have to change anything. The audit log then shows
exactly what the agent did, and revoking its token does not touch anyone else.

---

## API schema

The full list of routes with parameters and response models is the OpenAPI schema:

```bash
curl -s -H "Authorization: Bearer $KERVAX_TOKEN" "$KERVAX/api/openapi.json" -o kervax-openapi.json
```

It needs a sign-in (any role, session or token); without one the answer is `401`. Swagger UI is
not served in production. Load the file into any OpenAPI viewer or client generator.

---

## Examples

`$KERVAX` and `$KERVAX_TOKEN` are as above; `H` is a shortcut for the header.

```bash
H="Authorization: Bearer $KERVAX_TOKEN"
```

### Servers

```bash
# all servers the account can see: name, group, online, agent version, problems...
curl -s -H "$H" "$KERVAX/api/servers"

# one server card
curl -s -H "$H" "$KERVAX/api/servers/12"
```

A server outside the account's groups answers `404`, the same as a server that does not exist.

### What is broken now

Every server in `GET /api/servers` has `online` and `problems`: what is wrong right now, each with
`kind`, `level` (1-3) and `text`. Monitors are in `GET /api/checks` with `last_status` (`up`,
`degraded`, `down`, `unknown`) and `last_message`.
The alerts that were actually sent:

```bash
# alerts that fired during the last day (no recoveries)
curl -s -H "$H" "$KERVAX/api/alert-history?days=1&only=fires&limit=100"
```

### Silencing alerts of a server

```bash
# all alerts of server 12 for 4 hours (0 lifts the silence), up to 720 hours
curl -s -H "$H" -H "Content-Type: application/json" \
  -d '{"hours": 4}' "$KERVAX/api/servers/12/snooze"

# only one kind, for example disk, for 24 hours
curl -s -H "$H" -H "Content-Type: application/json" \
  -d '{"kind": "disk", "hours": 24}' "$KERVAX/api/servers/12/snooze-alert"
```

Needs a `write` token of an editor or administrator account.

### Unbanning an address blocked by autoban

```bash
curl -s -H "$H" -H "Content-Type: application/json" \
  -d '{"op": "unban", "ip": "203.0.113.7"}' "$KERVAX/api/servers/12/autoban"
```

Administrator accounts only. Current bans and history: `GET /api/servers/12/autoban`.

### Running a backup or a container command

Commands are queued: the agent picks them up within seconds, the answer has an `id` to poll.

```bash
# back up server 12 now
curl -s -H "$H" -H "Content-Type: application/json" \
  -d '{"action": "run_now"}' "$KERVAX/api/servers/12/backup/command"
curl -s -H "$H" "$KERVAX/api/servers/12/backup/command/345"   # status: pending, running, done, error

# restart the container web on server 12
curl -s -H "$H" -H "Content-Type: application/json" \
  -d '{"container": "web", "action": "restart"}' "$KERVAX/api/servers/12/docker/command"
curl -s -H "$H" "$KERVAX/api/servers/12/docker/command/678"
```

Docker actions are `restart`, `stop`, `start` and `logs`. Logs are a `POST` too, so a `read` token
cannot read them; a view-only account reads logs only with "can read logs" and a `write` token.

### Audit log

```bash
curl -s -H "$H" "$KERVAX/api/audit?limit=100"
```

Administrator accounts only. Entries made with a token have `via_api` set to the token name and
id (`ai-bot#3`).

---

## Errors and limits

Error answers are JSON `{"detail": ...}`; the text is in Russian, rely on the status code.

| Code | Meaning |
|---|---|
| `401` | No token, unknown, revoked or expired token, or the account is gone. The answer is the same in every case. |
| `403` | The token is `read` and the request changes something; the route or a response with a secret is closed to tokens; the account's role, sections or admin rights do not allow it. |
| `404` | No such object, or it is outside the account's groups. |
| `409` | Conflict: the name is taken, the state changed since it was read. |
| `422` | The request body or parameters did not pass validation (`detail` lists the fields). |
| `429` | Too frequent for this action (checks, rechecks, delivery retries); wait and retry, `Retry-After` says how long when present. |

There is no overall per-token request quota. Keep polling to a few seconds per command and do not
loop on errors: 50 or more refusals (`401`, `403`, `404`, `422`, `429`) from one address in
10 minutes raise the "bogus requests to the panel" alert for the administrator.
