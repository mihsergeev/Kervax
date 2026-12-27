# Installing Kervax

[Русская версия](install.ru.md) · [README](../README.md) · [Why](why.md)

Ten minutes on a fresh server gets you a panel on https with a real certificate —
no domain of your own required, and not one line of nginx config.

---

## What you need

- A Linux server on **amd64 (x86_64)** with Docker support: the released images are built
  for that architecture only. Agents run on arm64 servers too. **2 GB of RAM is enough** — verified on
  Ubuntu 26.04 with 2 GB: the panel builds from source and runs.
- Docker Compose **2.23.1 or newer**: the panel's secrets go into the containers as
  Compose secrets (see [Secrets](#secrets)).
- **Ports 80 and 443 free.** Caddy takes them and obtains a Let's Encrypt
  certificate on its own. Already running nginx? See
  [«I already have a proxy»](#i-already-have-a-proxy).
- root (or sudo).
- A domain is **optional**: `<server-ip>.sslip.io` is used by default.

> **What sslip.io is.** A public DNS service that answers with the address
> written in the name itself: `203.0.113.20.sslip.io` resolves to
> `203.0.113.20`. Nothing to register, nothing to configure, and Let's Encrypt
> issues an ordinary certificate for such a name. For a permanent installation
> use your own domain — but to see the panel, this is enough.

---

## The short way: one command

```bash
curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart.sh | sudo sh
```

It prints the panel's address and the admin password. Nothing else to type.

With your own domain (point an A record at the server first):

```bash
curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart.sh | sudo sh -s -- --domain kervax.example.com
```

With the address allow-list from the start — recommended if the panel faces the
internet:

```bash
curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart.sh | sudo sh -s -- --allow-ips "203.0.113.10 198.51.100.23"
```

### What the script does

No magic — every step can be done by hand (see the next section):

1. installs Docker if it is missing;
2. checks that ports 80 and 443 are free — otherwise the certificate will not be
   issued, and it is better to learn that now;
3. starts `caddy-docker-proxy`, which terminates TLS and routes by container
   labels;
4. clones the latest release (its tag, not `main`) into `/opt/kervax` and pins the
   images to it with `KERVAX_VERSION` in `.env` (`--version vX.Y.Z` picks another release);
5. writes an `.env` with a random admin password, JWT secret and database
   password;
6. starts the panel from prebuilt images (`--build` builds from source instead);
7. waits for `https://<domain>/api/health` and prints the credentials.


### In a local network: `--local-ca`

A lab VM or a server in a home or office LAN is out of Let's Encrypt's reach: it
cannot connect back to a private address, so no certificate is issued. The default
name does not help either. `192.168.1.10.sslip.io` resolves to a private address,
and a home router with DNS rebinding protection (OpenWrt and anything else on
dnsmasq, many ISP routers) drops exactly such answers: the name does not resolve
at all. The panel comes up, https does not, and agents cannot be installed.

```bash
curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart.sh | sudo sh -s -- --local-ca
```

What changes:

- the panel is addressed by the server's LAN IP: `https://192.168.1.10`. No DNS
  name means nothing to resolve, nothing for the router to block and no
  `/etc/hosts` to edit;
- the certificate comes from caddy's own internal CA. It is set for the panel's
  site only (the `compose.localca.yml` overlay puts `tls internal` on the panel's
  container), so other sites on a shared caddy keep Let's Encrypt;
- the CA root is copied to `/opt/kervax/data/panel-ca.crt`, and the script prints
  its SHA-256 fingerprint;
- **agents need no manual step.** The install command in the panel carries the
  root and passes it with `--ca-file`; `install.sh` adds it to the node's system
  trust store, and the agent, the helpers and `curl` verify the panel with it.
  Certificate checks are never switched off. `install.sh --uninstall` removes the
  root again;
- a repeated run (an upgrade) keeps the mode, `--local-ca` is not needed again.

Your browser does not know this CA yet. Either accept the warning once, or import
the root as a trusted authority: it is served at `https://<panel>/api/agent/ca.crt`
(compare the fingerprint with the one quickstart printed). Any other Linux machine
that should talk to the panel:

```bash
sudo cp panel-ca.crt /usr/local/share/ca-certificates/kervax-panel.crt && sudo update-ca-certificates
```

On RHEL and Fedora the place is `/etc/pki/ca-trust/source/anchors/` and the command
`update-ca-trust`.

**A name instead of an IP.** `--local-ca --domain kervax.lan` works as well, but
then the name must resolve to the panel on every agent machine and on your
computer: a record in your local DNS, or a line in `/etc/hosts` on each of them:

```
192.168.1.10  kervax.lan
```

A `<private-IP>.sslip.io` name only works where the router lets such answers
through. With OpenWrt that is the "Rebind protection" switch or a
`rebind_domain` exception for `sslip.io`; usually the IP is simpler.

**Your own CA.** If the panel's certificate is signed by a corporate CA, put its
root (PEM) into `data/panel-ca.crt`: the install command in the panel picks it up
the same way.

---

## By hand

The same thing step by step, if you want to see every one of them.

### 1. Docker

```bash
curl -fsSL https://get.docker.com | sudo sh
```

### 2. Caddy for TLS

The panel does not deal with certificates — a reverse proxy sits in front of it.
`caddy-docker-proxy` reads container labels and obtains certificates itself.

```bash
# --ipv6 matters: in an IPv4-only network docker forwards IPv6 connections through
# its userland proxy and caddy sees the bridge gateway instead of the client, so an
# IP allow-list lets every IPv6 client in. If your docker cannot do --ipv6, publish
# caddy's ports as "0.0.0.0:80:80" and "0.0.0.0:443:443" instead.
sudo docker network create --ipv6 caddy
sudo mkdir -p /srv/caddy && cd /srv/caddy
```

Put a `compose.yml` there. The socket is root on the host, so caddy, which faces the internet, does not get it: it reads
containers and networks through a read-only proxy. This is the file quickstart writes, and a
later quickstart run keeps it up to date. In `user:` put the group of the docker socket instead
of 988 (`stat -c %g /var/run/docker.sock`):

```yaml
services:
  caddy:
    image: local/kervax-caddy-docker-proxy:2.11.9
    pull_policy: build
    build:
      context: .
      args:
        DEPS_EPOCH: ${KERVAX_DEPS_EPOCH:-}
      labels:
        kervax.deps-epoch: ${KERVAX_DEPS_EPOCH:-}
      dockerfile_inline: |
        FROM caddy:2.11.9-builder-alpine@sha256:9b3b78b3c3217d80a9c3b1ed0bef225f88a08b13b6ab49d2acb9c25236ce2d8b AS xcaddy
        FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS build
        COPY --from=xcaddy /usr/bin/xcaddy /usr/bin/xcaddy
        RUN GOTOOLCHAIN=local xcaddy build v2.11.9 --output /out/caddy \
              --with github.com/lucaslorentz/caddy-docker-proxy/v2@v2.13.1 \
              --replace golang.org/x/net=golang.org/x/net@v0.65.0 \
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.21.0 && \
              go clean -cache -modcache
        FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
        ARG DEPS_EPOCH
        RUN apk upgrade --no-cache
        COPY --from=build /out/caddy /usr/bin/caddy
        CMD ["caddy", "docker-proxy"]
    restart: unless-stopped
    logging: {driver: json-file, options: {max-size: 10m, max-file: "3"}}
    ports: ["80:80", "443:443"]
    environment:
      CADDY_INGRESS_NETWORKS: caddy
      DOCKER_HOST: tcp://docker-api:2375
    volumes:
      - ./data:/data
    networks: [caddy, docker-api]
    depends_on: [docker-api]
  docker-api:
    image: wollomatic/socket-proxy:1.14.0@sha256:fead157c4de4092461267092be49c993c2e6dd296a54c89ed04b8c870016b045
    restart: unless-stopped
    logging: {driver: json-file, options: {max-size: 10m, max-file: "3"}}
    user: "65534:988"
    read_only: true
    mem_limit: 64M
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks: [docker-api]
    command:
      - -loglevel=warn
      - -listenip=0.0.0.0
      - -allowfrom=caddy
      - -shutdowngracetime=5
      - -watchdoginterval=600
      - -stoponwatchdog
      - -allowHEAD=/_ping
      - -allowGET=/(v[0-9]+\.[0-9]+/)?(_ping|version|info|events|containers/json|networks(/[a-zA-Z0-9][a-zA-Z0-9_.-]*)?)
networks:
  caddy:
    external: true
  docker-api:
    internal: true
```

```bash
# the week number makes the image take fresh Alpine packages: repeat the command now and then
sudo env KERVAX_DEPS_EPOCH=$(date -u +%G-%V) docker compose up -d --build
```

### 3. Repository and settings

Take a release, not `main`: the files and the images have to be of the same one.

```bash
V=X.Y.Z    # the newest one: https://github.com/mihsergeev/Kervax/releases/latest
sudo git clone --branch "v$V" https://github.com/mihsergeev/Kervax.git /opt/kervax
cd /opt/kervax && sudo install -m 600 .env.example .env    # secrets go in here: root only
echo "KERVAX_VERSION=$V" | sudo tee -a .env >/dev/null      # the images of the same release
```

Fill in five lines of `.env`:

```ini
KERVAX_ADMIN_PASSWORD=<at least 12 characters>
KERVAX_JWT_SECRET=<openssl rand -hex 32>
KERVAX_DB_PASSWORD=<any long random string>
KERVAX_DOMAIN=203.0.113.20.sslip.io
KERVAX_PANEL_URL=https://203.0.113.20.sslip.io
```

The panel checks the first three at startup and **refuses to run** on empty or
default values. `KERVAX_PANEL_URL` is the same domain with a scheme: the agent
install command and the deep links in alerts are built from it.

<a id="secrets"></a>**Secrets.** `KERVAX_JWT_SECRET`, `KERVAX_ADMIN_PASSWORD`,
`KERVAX_DB_PASSWORD` and `KERVAX_BACKUP_KEY` reach the containers as Compose
secrets: files in `/run/secrets`, not environment variables. The environment of a
container is visible to anyone who can run `docker inspect`, the Kervax agent on
the panel host included. Compose reads the values from `.env` itself, nothing else
is stored on disk. Each of the four lines must be in `.env` (`KERVAX_BACKUP_KEY=` may
stay empty): Compose refuses to start the panel when one is missing, and quickstart and
`ops/deploy.sh` add an empty `KERVAX_BACKUP_KEY=` to an older `.env` themselves. After you
change `KERVAX_JWT_SECRET`, `KERVAX_ADMIN_PASSWORD` or `KERVAX_BACKUP_KEY` in `.env`, recreate
the containers, a plain `up -d` keeps the old file:

```bash
sudo docker compose up -d --force-recreate backend    # in scale mode: backend scheduler
```

A new `KERVAX_JWT_SECRET` ends every session, and with an empty `KERVAX_BACKUP_KEY` the backup
files made before need the old one.

<a id="database-password"></a>**The database password** is also stored in the database itself:
PostgreSQL takes `KERVAX_DB_PASSWORD` only when it creates an empty database. Changed in `.env`
alone, it leaves the panel without its database (`password authentication failed`, `502`). Change
it in the database first, then in `.env`:

```bash
cd /opt/kervax
NEW=$(openssl rand -hex 24)
printf "alter role kervax password '%s';\n" "$NEW" |
  sudo docker compose exec -T db psql -q -v ON_ERROR_STOP=1 -U kervax -d kervax &&
printf 's|^KERVAX_DB_PASSWORD=.*|KERVAX_DB_PASSWORD=%s|\n' "$NEW" | sudo sed -i -f /dev/stdin .env &&
sudo docker compose up -d --force-recreate backend    # in scale mode: backend scheduler
```

If the password in `.env` is already the new one and the panel is down, the `alter role` line with
that password brings it back.

Running the backend image without Compose (Kubernetes, your own runner): every
`KERVAX_*` setting can come from a file named in `KERVAX_<NAME>_FILE`, for example
`KERVAX_JWT_SECRET_FILE=/run/secrets/jwt`. The file wins over the variable of the
same name (the log warns when both are set). A missing file counts as not set.
`KERVAX_DB_PASSWORD` (or `KERVAX_DB_PASSWORD_FILE`) becomes the password of
`KERVAX_DB_URL` when the URL has none of its own, so the URL itself need not carry it.
The plain variables still work.

The sixth line is who may open the panel:

```ini
KERVAX_ALLOW_IPS=203.0.113.10 198.51.100.23
```

**Leaving it empty means "everyone"** — the only thing guarding the panel is then
the password and the second factor. Agent endpoints (`/api/agent/*`) are never
part of that list: agents come from the addresses of monitored nodes and
authenticate with their own tokens.

Take the address the **server** sees you as, not the one an IP-lookup service
reports: on a machine with more than one uplink they differ, and the panel will
lock you out along with everyone else. The simplest source is the ssh session you
already have:

```bash
ssh <server> 'echo $SSH_CLIENT' | awk '{print $1}'
```

### 4. Start

From prebuilt images — fast, nothing is compiled:

```bash
sudo docker compose -f compose.yml -f compose.ghcr.yml -f compose.caddy.yml up -d
```

Or from source — slower (a few minutes: the Go agent for two architectures and
the frontend), but you know exactly what you are running:

```bash
sudo docker compose -f compose.yml -f compose.caddy.yml up -d --build
```

In scale mode (several workers and a separate scheduler) there are more files:

```bash
sudo docker compose -f compose.yml -f compose.scale.yml -f compose.ghcr.yml -f compose.ghcr-scale.yml -f compose.caddy.yml up -d
```

`compose.caddy.yml` is as mandatory here as the rest: it carries the labels Caddy
finds the panel by. Always list the **whole** set — a file left out does not mean
"keep what was there", it recreates the containers without whatever that file
described.

Now a **required step**: record your set of files in `.env` so you never have to
repeat those flags.

```ini
COMPOSE_FILE=compose.yml:compose.ghcr.yml:compose.caddy.yml
```

Without this line, `docker compose up -d` in the panel directory sees `compose.yml`
alone: it builds images from source instead of pulling the released ones and
recreates the containers without the Caddy network and its labels — the panel
silently disappears from its domain. That is exactly what an upgrade looks like,
and one line prevents it. The quick path (`quickstart.sh`) writes it for you; the
line must list the same files you started the panel with.

To leave scale mode, remove the scheduler first (`sudo docker compose rm -sf scheduler`), then take
`compose.scale.yml` and `compose.ghcr-scale.yml` out of `COMPOSE_FILE` and run
`sudo docker compose up -d && sudo docker compose up -d --force-recreate frontend`. Once out of
`COMPOSE_FILE`, the scheduler container is no longer Compose's to stop: it would stay on the old
release and keep the new one from sending alerts. The frontend is recreated because `ops/deploy.sh`
takes the set of files from its label: an old label would bring scale mode back.

### 5. Check

From your own machine:

```bash
curl https://203.0.113.20.sslip.io/api/health
```

`{"status":"ok","version":"1.0.0","db":"ok"}` means the panel, the database and
the certificate are all in place: `db` comes from a real query, so an unreachable
database makes the panel answer `503` with `"status":"degraded"` instead of `ok`.
The first certificate takes up to a minute — if nothing answers immediately, wait
and retry.

If you filled in `KERVAX_ALLOW_IPS`, this check **will not work from the server
itself** — its own address is not on the list, so Caddy drops the connection
(`curl` reports code `000`). That is intended. On the server, ask the panel from
the inside:

```bash
cd /opt/kervax && sudo docker compose exec -T backend \
  python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/api/health').read().decode())"
```

---

## First sign-in

Open the panel's address and sign in as `admin` with the password from `.env`.
Right after that:

1. **Change the password** (⚙ → "My account" → "Password") — it ends every other session.
2. **Turn on 2FA** in the same window ("App code"). The panel governs access to your
   infrastructure; one password is not enough for it.
3. If you left `KERVAX_ALLOW_IPS` empty, put your address in and apply:
   `sudo docker compose up -d frontend`. Safer on an installed panel is the quickstart command with
   `--allow-ips "..."`: it checks every address, replaces the whole list and prints the previous one
   (`--allow-ips ""` opens the panel to everyone). A typo made by hand, such as `198.51.100.0/99` or a
   comma, makes Caddy refuse its whole configuration: the panel stops opening, and after a restart
   of Caddy so do the other sites behind it.

## Your first monitored server

Press **"Add server"**, give it a name, and the panel shows a single command. Run
it as root on the machine you want to watch:

```bash
curl -fsSL https://<your-panel>/api/agent/install.sh | sh -s -- https://<your-panel> <token>
```

What happens: a static agent binary is downloaded, a systemd unit is created
under the unprivileged `kervax` user, and the helper scripts are installed
(backups, database inventory, web-server domains, clock sync). Within seconds the
machine shows up in the panel with all its metrics — no exporters to configure,
no scrape targets to declare.

The agent only connects **outwards**, over HTTPS, to the panel. It opens no port,
runs no shell, and the panel stores nothing but a SHA-256 of its token.

`install.sh` refuses a panel address over plain `http://`: the binary, the helpers that run
as root and the token would travel unencrypted. A panel whose own address is `http://` (a
closed network without TLS) puts `--insecure-http` into its command and warns about it in
the window. When the panel has a signed agent release, the downloaded binary is checked
against the SHA-256 in its manifest, the same way the agent checks its updates.

A panel installed with `--local-ca` shows a longer command: it carries the CA
root (`echo ... | base64 -d` into a temporary file) and passes it to `install.sh`
with `--ca-file`. Run it as is, see
[In a local network](#in-a-local-network---local-ca).

The command removes its own temporary files (the downloaded installer and the CA root)
when it exits, also when it is stopped by a signal (`timeout`, Ctrl-C, a dropped SSH
session), except SIGKILL (`kill -9`); a stopped install exits non-zero. `install.sh` does
the same with its own short-lived files (a check of the CA, the agent manifest, the download
directory, a setup helper): on HUP, INT, TERM or a closed pipe it removes them and exits
with 128 + the signal number. A setup helper that is running at that moment gets TERM, and
`install.sh` waits for it to stop: `timeout` kills a helper that keeps running 10 seconds
later.

If the server cannot reach the panel directly (for example, its address is blocked
somewhere on the way to the panel), choose how the agent goes there in the same window:

* **Through a relay** - another server of yours that reaches the panel. Switch on
  **"Relay for agents"** in that server's settings: the `relay-setup` helper shows up in
  "Action needed" and the `kervax_helpers.yml` playbook installs it. It is a small HTTP
  CONNECT proxy (python3, nothing to install) that lets through only to the panel, only
  from the servers that chose it here, and only with the login the panel issued. When a
  firewall (ufw or firewalld) is active, the helper opens the port for exactly those
  addresses. Choosing the relay in this window adds the server to its list right away.
  Switching the relay off removes the proxy, its firewall rules and the helper.
* **Through a location** - the proxy of one of the locations (the Locations window).
* **Own proxy** - `http://user:password@host:port` (`https://` and `socks5://` work too).
  The panel never sees it: the browser puts it into the command.

The login and password go into the command by themselves: it downloads through the proxy
and passes `--proxy` to `install.sh`, which writes `proxy=` into the agent config. Reports,
commands and updates all go through the proxy (agent 2.44+). For the agent itself,
`HTTPS_PROXY` in its environment works as well.

Behind a proxy the panel sees the proxy address, not the server's. Enter the server's
external IP in the same window: the country and the outside checks use it, and a relay
lets in only known addresses. The proxy address has to be allowed in the panel firewall,
if it has one. A server whose agent has not reported for 10 minutes after it was added
gets a hint in its card with a button that opens this window.

### GRE to the panel: when the connection is cut after ~16 KB

On some links the provider's DPI freezes a TCP connection to the panel once ~16 KB have gone
through it in either direction. Ping is fine, downloads from elsewhere are fast, compressed
reports pass, but an agent update crawls in 8 KB pieces and a big command result never
arrives. The agent (2.56+) measures this itself: every 30 minutes it fetches a small and a
100 KB piece from the panel, each in its own connection. When the big ones keep freezing and
the small ones pass, the server card and "Action needed" say so.

The cure is a bare GRE tunnel from the server to the panel host: such DPI leaves it alone, and
inside it goes the same TLS connection to the panel, only to an inner address. Switch on
**"GRE to the panel"** in the server settings:

* the panel gives the server its own /30 from `KERVAX_GRE_POOL` (`10.254.0.0/16` by default):
  the first address is the panel host's, the second the server's. It stays with the server
  when GRE is switched off, so switching it on again brings back the same addresses;
* the server takes from the panel only a /30 of the pool, and not one that holds an address of the
  server or overlaps a route of it as narrow as the pool or narrower (a wider one, such as
  `10.0.0.0/8` of a cloud network or `0.0.0.0/1` of an OpenVPN client, is no obstacle): a panel
  taken over cannot put the server's LAN or a DNS resolver into the tunnel. The pool is not taken
  from the panel's answer for the same reason, so with a `KERVAX_GRE_POOL` of your own write it on
  every GRE server into `/etc/kervax/gre-pool` (root's file, networks separated by spaces or
  lines); until then the server card says the addresses are outside the GRE pool;
* the `gre-setup` helper shows up in "Action needed", the `kervax_helpers.yml` playbook installs
  it (python3 and iproute2 are needed). Every minute it asks the panel what to hold with the
  agent token, brings up `kervax-gre` (`ip tunnel mode gre`, mtu 1476) as its own systemd unit,
  allows GRE from the panel host in ufw or firewalld when one is active, and checks that the
  panel answers through the tunnel. Only then it writes `connect=<the panel's inner address>`
  into the agent config: the agent keeps TLS and SNI on the panel's name (like
  `curl --resolve`) and goes direct again by itself when the tunnel does not answer;
* GRE does not pass NAT: a server without a public address on its interface says so in its
  card and brings nothing up;
* the ansible token with the right to add servers switches GRE on as well
  (`POST /api/ansible/servers` with `"gre": true`), but only while fewer than
  `KERVAX_ANSIBLE_GRE_MAX` servers (100 by default) have it; beyond that, in the server settings;
* reports through the tunnel come from the inner address, and the panel shows the server's
  real public address in the card instead;
* switched off (or the server deleted) - the helper removes `connect=`, the tunnel, its
  firewall rules and itself.

A new server behind such DPI cannot wait for the helper: the agent itself (~10 MB) is downloaded
before any helper, and directly it takes hours. Choose **"Through GRE"** in step 1 of the install
window instead and press **"Switch on GRE"** there (choosing the card alone changes nothing). The
window asks for the server's public IPv4 if the panel does not know it yet, shows the steps with
the time waited so far (GRE on, the panel host bringing up its side, the command ready) and gives
the command only once the panel host holds its side of the tunnel; when the host script is
missing, silent or skipped the tunnel, it says which and what to check. GRE switched on in this
window is switched off again if you pick another path or close the window before the server
fetched the installer; GRE that was on before the window opened stays on until you press
**"Switch off GRE"**.
The command first brings up `kervax-gre` on the server with the same parameters the helper uses
and allows GRE from the panel host in ufw or firewalld; then the installer and every request it
makes go to the panel's inner address (`KERVAX_CONNECT`, `curl --resolve` with the panel's name),
and the agent config gets `connect=` from the start. No `/etc/hosts` editing. The `gre-setup`
helper is installed by the same run and takes the tunnel over within a minute, recreating the
interface with the same addresses. If the server sends to the panel host from another address
(NAT, a second address), the command stops right away and says so.

The panel host needs its side too: `ops/gre-sync.sh` runs outside docker, reads
`<data>/gre_tunnels` written by the panel, brings up a `kvxg<N>` interface per server and opens
GRE from the server's address and 80/443 coming in on that interface (ufw, including
`route allow` for ufw-docker, or firewalld). It touches only its own interfaces and rules and
reports back to `<data>/gre_tunnels.applied`, where the panel takes the host address the
servers send GRE to (`KERVAX_GRE_HOST_IP` sets it by hand). Install it once:

```bash
install -D -m755 ops/gre-sync.sh /lib65/kervax/gre-sync.sh
install -m644 ops/kervax-gre-host.service ops/kervax-gre-host.path /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now kervax-gre-host.path kervax-gre-host.service
```

(the units assume `/app/kervax/data` - edit them if yours differs). The list is written by the
panel's container, so the host brings up the same /30s only (see above) and reports any other one
as an error. With a `KERVAX_GRE_POOL` of your own, set it in `kervax-gre-host.service` too (the
`Environment=KERVAX_GRE_POOL=` line there) and run `systemctl daemon-reload`. The web server in front of
the panel has to listen on 443 on every address of the host: a port docker publishes as
`443:443` does, one published on a single address does not reach the inner one.

## Your first site

**"Add monitor"**: type an address (`example.com`,
`https://example.com/health`, or `db.example.com:5432` for a port) and press
"Check". Before anything is saved, the panel opens the address from the panel
itself, from inside the server where the domain was found, and from the
locations, shows how each of them went and picks the one that works. The scheme
is detected automatically, the TLS certificate and the domain registration are
tracked on their own, and history and uptime begin with the very first check.

A check through a location goes through its proxy, and the proxy resolves the site name
itself: the panel cannot see where it actually connects. Make the proxy refuse connections
to private networks, loopback, link-local and cloud metadata addresses, see
[Checking through a location](security.en.md#3c-checking-through-a-location-the-proxy-resolves-the-name).

---

## Next

**Your own domain instead of sslip.io.** Point an A record at the server, update
`KERVAX_DOMAIN` and `KERVAX_PANEL_URL` in `.env`, then
`sudo docker compose up -d frontend backend`. Caddy fetches the new certificate
itself.

**I already have a proxy.** Skip the `compose.caddy.yml` overlay — the panel is
then published on the host (`127.0.0.1:8080` by default, `KERVAX_BIND` changes
it) and you proxy it with your own nginx/traefik. Inside the container the
frontend listens on **8080** — it runs without root. The client address (login
lockout and allow-list, audit log) is read from `X-Forwarded-For` only behind trusted
proxies: a proxy on the host itself in front of `127.0.0.1:8080` is trusted by
default. A proxy in another container or on another machine reaches the panel from
its own address — add it to `KERVAX_TRUSTED_PROXIES` (words and networks add up:
`gateway 172.18.0.0/16`; for a container give its docker subnet, its IP changes on
recreation). With nothing in front (`KERVAX_BIND=0.0.0.0:8080`) set
`KERVAX_TRUSTED_PROXIES=none`. Check the result under Users → Sign-in protection:
"Your address now" must be your own address, not the proxy's: otherwise everyone signs
in with the proxy's address and shares its lockout. Your proxy must append
the address it saw to `X-Forwarded-For`, never pass the client's header through; for
nginx: `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`. See `.env.example`.

**Alerts.** ⚙ → "Alerts": a Telegram bot or a webhook. The text of each alert
type, the thresholds and the scope (all nodes / a group / a selection) are
editable in the panel.

**Upgrading.**

A panel installed with `quickstart.sh` sits on a release tag with `KERVAX_VERSION` in
`.env`: run the same quickstart command again, it moves the files and the images to the
newest release together (`git pull` does not work on a tag). It never goes back to an older
release by itself: the database may already have a newer schema (`--allow-downgrade` overrides
that, restore a matching backup then). The same command upgrades a panel set up by hand behind
caddy-docker-proxy. The commands below do it by hand.

A repeated run keeps what the first one chose: `--local-ca`, the domain and building from
source (no need to repeat `--build`, `--no-build` moves the panel to the released images).
Before the new release starts it dumps the database into
`pre-upgrade/pre-upgrade-<release>.dump` in the install directory (root only, the last two
stay) and prints the commands to go back with it; `--no-dump` skips the dump. A stopped
database is started alone for the dump; if it does not start, the upgrade goes on with a
warning. Too little free space for the dump, or a dump that fails, stops the upgrade before the
restart. The caddy-docker-proxy in `/srv/caddy` that quickstart installed is updated by the same
run: rebuilt when its file changes, and once a week for the fresh packages of Alpine. A caddy of
your own, or a file with your changes, is left alone with a warning, and the panel joins the
docker network that caddy looks for sites in (`KERVAX_CADDY_NETWORK`).

`COMPOSE_FILE` is kept too: scale mode and overlay files of your own stay in place. A panel without
`compose.caddy.yml` in it (behind your own proxy) is not touched: upgrade it by hand, below. The domain
cannot be changed by a repeated run, see "Your own domain" above.

A panel in another directory of the same name (`/srv/kervax` next to `/opt/kervax`) is one and the
same project for Compose, and quickstart stops before touching anything. To move the panel, stop
it (`docker compose down`), move the directory and run quickstart with `--dir <new path>`.
Without `down` the containers of the old name would go on using the moved database, and quickstart
stops then as well. A second panel on the same server needs a directory of another name and a
domain of its own: `--dir /opt/kervax2 --domain <name>`. Only one panel of a server can use
`--local-ca`, quickstart does not install a second one.

Dump the database first (see [Moving the panel](#moving-the-panel)): there is no way back to the old
release without it. Then move the files and the images to the same release. New files with old
images, or the other way round, may not start at all.

```bash
V=X.Y.Z    # the newest one: https://github.com/mihsergeev/Kervax/releases/latest
cd /opt/kervax && sudo git fetch origin tag "v$V" && sudo git checkout "v$V" &&
sudo sed -i '/^KERVAX_VERSION=/d' .env && echo "KERVAX_VERSION=$V" | sudo tee -a .env >/dev/null &&
sudo docker compose pull && sudo docker compose up -d
```

A panel built from source needs `sudo docker compose up -d --build` instead of the last line.

A panel that you deploy over ssh from your own clone with `ops/deploy.sh <host>` goes back with
`ops/deploy.sh <host> --rollback`: to the version that ran before the last deploy that changed it. A
deploy that fails on the new version goes back by itself. `--rollback` changes nothing then and tells
which version runs now; `--rollback-further` goes one version lower. The panel keeps the images of one
version back only: when those of the wanted version are gone, both flags change nothing and say so. Deploy
that version as usual then, `ops/deploy.sh <host> vX.Y.Z`, as long as the database schema is still the same.
When the deploy changed the schema, nothing goes back by itself: the script prints the command to run on the server.

The `docker compose pull` is not optional without `KERVAX_VERSION`: `up -d` on its own starts the
`latest` image already on disk, and the panel stays on the old version without saying a word.

Both commands rely on the `COMPOSE_FILE` line in `.env` (see "Start"). If it is
missing, add it — otherwise the upgrade rebuilds the panel from source and brings
it up without Caddy, that is, without its domain. To confirm the file set is
visible:

```bash
cd /opt/kervax && sudo docker compose config --services
```

It must list `db`, `backend`, `frontend` (plus `scheduler` in scale mode), and
after the upgrade the version must be the new one:

```bash
sudo docker compose exec -T backend \
  python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/api/health').read().decode())"
```

Database migrations run themselves at startup. Your data lives in `./data` and is
untouched by upgrades.

**Backups.** ⚙ → "Backup" exports the configuration (monitors, servers, locations,
settings) and schedules automatic copies. Metric history, users and everything else live in the
database: dump it with `ops/panel-pgdump.sh` (nightly from cron, checks the dump and keeps `.env`
next to it) and try the dump with `ops/panel-restore-test.sh`. How to install them is at the top
of each script. A copy of the files in `data/postgres` made while the panel runs is not a backup:
PostgreSQL may not start on it.

Accounts are **not** part of a backup: there is no reason to keep passwords and
second-factor secrets in a downloadable file. Keep that in mind when restoring onto a
new server — monitors and settings come back, but users, their roles and permissions
have to be created again.

<a id="moving-the-panel"></a>**Moving the panel to another server.** Everything moves: history, users,
agent tokens. The agents keep the panel's address, so it has to stay the same: your own domain
(point the A record at the new server) or, with `--local-ca`, the same IP. A
`<server-ip>.sslip.io` name belongs to the old server, and with a new name every agent has to be
installed again.

On the old server stop everything but the database and pack the panel:

```bash
cd /opt/kervax && sudo grep ^KERVAX_VERSION= .env
sudo docker compose stop $(sudo docker compose config --services | grep -vx db)
sudo sh -c 'umask 077 && docker compose exec -T db pg_dump -U kervax -d kervax -Fc > kervax.dump &&
  tar czpf /root/kervax-move.tgz --exclude=data/postgres .env data kervax.dump -C /srv/caddy data/caddy --transform="s,^data/caddy,caddy-data/caddy,"'
```

If `COMPOSE_FILE` in `.env` names compose files of your own, add them after `.env` in the list.

Copy `/root/kervax-move.tgz` to the new server. It holds every secret of the panel: `scp` it and
delete it afterwards. On the new server:

```bash
curl -fsSL https://get.docker.com | sudo sh
V=X.Y.Z    # the release of the old panel, printed above
sudo git clone --branch "v$V" https://github.com/mihsergeev/Kervax.git /opt/kervax
cd /opt/kervax && sudo tar xzpf /root/kervax-move.tgz --numeric-owner
sudo mkdir -p /srv/caddy/data && sudo cp -a caddy-data/caddy /srv/caddy/data/ && sudo rm -rf caddy-data
# the first start of PostgreSQL restarts it once: only the final server listens on 127.0.0.1
sudo docker compose up -d --wait db &&
sudo docker compose exec -T db sh -c 'until pg_isready -q -h 127.0.0.1; do sleep 1; done' &&
sudo sh -c 'docker compose exec -T db pg_restore -U kervax -d kervax --no-owner --exit-on-error < kervax.dump' &&
curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart.sh | sudo sh -s -- --version "v$V"
```

Check the servers and the history, delete the copies and then upgrade as usual:

```bash
sudo rm /opt/kervax/kervax.dump /root/kervax-move.tgz
```

Keep the old panel stopped: two running
copies send every alert twice. To go back, `sudo docker compose start` on the old server and the
old A record.

**Removing it.**

```bash
cd /opt/kervax && sudo docker compose down -v && cd / && sudo rm -rf /opt/kervax
```

**Removing the agent from a monitored node.** Deleting a server in the panel
revokes its token, but the agent itself stays on the machine and keeps knocking.
To take it away with everything that was installed (service, helper units, binary,
configs, sudoers, the `kervax` user, the docker proxy):

```bash
curl -fsSL https://<your-panel>/api/agent/install.sh | sudo sh -s -- --uninstall
```

If the node ran several agents (a second one reporting to another panel), remove
a single instance by name: `--uninstall panel2` — the shared binary and the other
instances stay untouched.

If you plan to install the panel again on the **same domain**, leave
`/srv/caddy/data` in place: it holds the issued certificates. Let's Encrypt
allows five issuances for the same name per 168 hours, and every reinstall that
deletes this directory spends one. Once the limit is gone, the domain simply
stops opening — with `rateLimited` in the Caddy log and the time the limit
lifts.

---

## When something goes wrong

| Symptom | Cause | What to do |
| --- | --- | --- |
| `https://…` does not answer, ACME errors in Caddy's log | port 80 or 443 is taken, or the domain does not resolve to this server | `sudo ss -lntp \| grep -E ':80\|:443'`, `getent hosts <domain>` |
| No certificate for your own domain | the A record has not propagated | wait for DNS, check `dig +short <domain>` |
| The domain will not open, Caddy logs say `rateLimited` | Let's Encrypt limit spent: 5 issuances per name per 168 hours (usually after several reinstalls) | use another name or wait for the time in the message; stop deleting `/srv/caddy/data` |
| Connection drops: empty reply, `curl` reports code `000` | your address is not in `KERVAX_ALLOW_IPS` — Caddy drops the connection silently, without revealing that a panel is here | add your IP, or clear the list |
| The panel and agents get `000` right after an edit of `.env`, `docker logs <caddy>` says `Failed to send configuration` | Caddy refused its whole configuration over a wrong address or domain, the reason is at the end of that line. After a restart of Caddy its other sites do not open either | run quickstart with `--allow-ips "the right list"`, or fix `.env` and run `sudo docker compose up -d frontend` |
| The `backend` container keeps restarting | a weak or empty secret in `.env` | `docker compose logs backend \| tail -20` says which one |
| After an upgrade that was cut off `docker ps` shows a container as `c154e07c4639_kervax-backend-1`, and `ops/deploy.sh` or a dump does not find `kervax-backend-1` | the upgrade stopped while compose was replacing that container | `cd /opt/kervax && sudo docker compose up -d --force-recreate backend` (the service of that container) gives the name back |
| The build dies without a clear error | out of memory | use the prebuilt images (`compose.ghcr.yml`) |
| The agent installed but the node is missing | the node cannot reach the panel | on the node: `systemctl status kervax-agent`, `journalctl -u kervax-agent -n 30` |
| The install command reads `https://ПАНЕЛЬ` | `KERVAX_PANEL_URL` is not set | set it in `.env`, then `docker compose up -d backend` |
| Panel in a LAN: Caddy logs `no valid A records found for 192.168.1.10.sslip.io` or `Timeout during connect` | Let's Encrypt cannot reach a private address; a router with DNS rebinding protection does not resolve `<private-IP>.sslip.io` | reinstall with `--local-ca`, see [In a local network](#in-a-local-network---local-ca) |
| `curl: (60) SSL certificate problem` on a node, or the agent log says `x509: certificate signed by unknown authority` | the panel's certificate comes from its internal CA, and the node does not trust it | run the install command from the panel again (it carries the root), or add `data/panel-ca.crt` to the node's trust store |
| `https://192.168.1.10` fails with `tlsv1 alert internal error` | a panel opened by IP sends no SNI, and Caddy has no certificate for it | the `compose.localca.yml` overlay must be in `COMPOSE_FILE` (it sets `default_sni`) |

Full logs:

```bash
cd /opt/kervax && sudo docker compose logs --tail=100 backend scheduler frontend
```
